"""Observe released service and UI generations during a device storage handoff.

This inventory never stops a process. A PID file is a search hint, not authority
or an exhaustive list: a reload publishes the child before the parent exits.
The caller freezes UI admission and service entry before relying on the result.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
import re
import stat
import sys
from typing import Literal

import psutil

from config import paths
from vibe import runtime

Role = Literal['service', 'ui']


class CoverageUnknown(RuntimeError):
    """A plausible predecessor could not be identified or ruled out."""


@dataclass(frozen=True)
class Generation:
    pid: int
    start: str
    role: Role

    def exited(self) -> bool:
        try:
            proc = psutil.Process(self.pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return True
            token = runtime.process_start_token(self.pid)
            if token is None:
                if not proc.is_running():
                    return True
                raise CoverageUnknown
            return token != self.start
        except psutil.NoSuchProcess:
            return True
        except (psutil.Error, OSError) as exc:
            raise CoverageUnknown from exc


_READ_ERRORS = (psutil.AccessDenied, OSError)
_UI_ENTRY = re.compile(r'^\s*from\s+vibe\.ui_server\s+import\s+run_ui_server\s*[;\n]')


def _read(fn):
    try:
        return fn()
    except _READ_ERRORS:
        return None


def _target_path(proc: psutil.Process, value: str) -> Path:
    # A container can share the PID namespace but see different mount paths.
    # Relative AVIBE_HOME is resolved by the observed process, not our cwd.
    target = Path(value)
    if sys.platform.startswith('linux'):
        base = Path('/proc') / str(proc.pid)
        return base / ('root' if target.is_absolute() else 'cwd') / target.relative_to(target.anchor)
    return target if target.is_absolute() else Path(proc.cwd()) / target


def _same_home(proc: psutil.Process, home: os.stat_result) -> bool | None:
    env = _read(proc.environ)
    if not env:
        return None
    user_home = env.get('USERPROFILE') if os.name == 'nt' else env.get('HOME')
    value = env.get(paths.AVIBE_HOME_ENV)
    if value and (value == '~' or value.startswith('~/')):
        if not user_home:
            return None
        value = str(Path(user_home) / value[2:])
    if value and value.startswith('~'):
        return None
    if value:
        candidates = [value]
    elif user_home:
        candidates = [str(Path(user_home) / name) for name in (paths.AVIBE_HOME_DIRNAME, paths.LEGACY_HOME_DIRNAME)]
    else:
        return None
    known_other = False
    for name in candidates:
        try:
            info = _target_path(proc, name).stat()
        except FileNotFoundError:
            continue
        except _READ_ERRORS:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        if os.path.samestat(info, home):
            return True
        known_other = True
        # A long-lived process may have selected the legacy directory before
        # the modern default was created. Consider both physical identities.
    return False if known_other else None


def _python_entry(args):
    """Parse only interpreter switches. Arguments after the entry belong to the application."""
    i = 0
    ambiguous = False
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            return 'script', args[i] if i < len(args) else '', ambiguous
        if arg == '--check-hash-based-pycs':
            i += 1
            continue
        if not arg.startswith('-') or arg == '-':
            if ambiguous and arg != 'main.py' and Path(arg).name not in ('main.py', 'service_main.py'):
                # Could be an operand of an unknown switch. If a recognizable
                # entry follows, make no affirmative role/stop selection.
                continue
            return 'script', arg, ambiguous
        flags = arg[1:]
        for n, flag in enumerate(flags):
            if flag in 'mcWX':
                operand = flags[n+1:]
                if not operand:
                    operand = args[i] if i < len(args) else ''
                    i += 1
                if flag in 'mc':
                    return flag, operand, ambiguous
                break
            if flag not in 'bBdEhiIOPqRsSuvVx':
                ambiguous = True
                break
    return None, '', ambiguous


def _role(proc: psutil.Process, argv: list[str]) -> Role | Literal['unknown'] | None:
    if not argv or runtime._systemd_scope_target_argv(argv):
        return None  # Only the independently enumerated child opens the stores.
    executable = Path(argv[0]).name.lower()
    if executable in ('service_main.py', 'main.py'):
        kind, entry, uncertain = 'script', argv[0], False
    else:
        kind, entry, uncertain = _python_entry(argv[1:])
        uncertain |= not executable.startswith(('python', 'pypy'))
    if kind == 'c':
        return ('unknown' if uncertain else 'ui') if _UI_ENTRY.match(entry) else None
    if kind == 'm':
        if entry == 'vibe.service_main':
            return 'unknown' if uncertain else 'service'
        if entry != 'main':
            return None
        entry = 'main.py'
    elif kind != 'script':
        return None
    path = Path(entry)
    if path.name == 'service_main.py':
        if path.parent.name == 'vibe':
            return 'unknown' if uncertain else 'service'  # Installed generations can move after launch.
        # A bare entry can name the installed script when launched from inside
        # its package. Use the observed process's directory, never our own.
        if path.parent == Path('.'):
            cwd = proc.cwd()
            if not cwd:
                return 'unknown'
            if Path(cwd).name == 'vibe':
                return 'unknown' if uncertain else 'service'
            _target_path(proc, entry).stat()  # missing/moved entry is inconclusive
    if path.name == 'main.py':
        root = _target_path(proc, entry).parent
        try:
            root.stat()
            for marker in ('vibe/runtime.py', 'core/controller.py'):
                (root / marker).stat()
        except FileNotFoundError:
            # Only a still-identifiable unrelated main.py is negative evidence.
            _target_path(proc, entry).stat()
            return None
        return 'unknown' if uncertain else 'service'
    return None


def _observe(pid: int, recorded: set[int], home: os.stat_result, user: str, *, retry: bool = True) -> Generation | None:
    try:
        proc = psutil.Process(pid)
        owner = _read(proc.username)
        if owner is not None and os.path.normcase(owner) != user:
            return None
        start = runtime.process_start_token(pid)
        argv = _read(proc.cmdline)
        if argv:
            try:
                role = _role(proc, argv)
            except _READ_ERRORS:
                role = 'unknown'
            if role is None:
                return None
        else:
            # Many OS entries deny argv. Only a known record or an interpreter
            # that could run a supported entry is positive evidence here.
            name = _read(proc.name) or ''
            if pid not in recorded and not name.lower().startswith(('python', 'pypy')):
                return None
            role = 'unknown'
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        matches = _same_home(proc, home)
        if matches is False:
            return None
        if not matches or owner is None or role == 'unknown' or not start:
            raise CoverageUnknown
        if runtime.process_start_token(pid) != start:
            # Never combine fields read from different occupants. Reclassify
            # once; recurring churn is not evidence of an empty slot.
            if retry:
                return _observe(pid, recorded, home, user, retry=False)
            raise CoverageUnknown
        return Generation(pid, start, role)
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc


def has_listener(generation: Generation) -> bool:
    """A serving UI can motivate abandonment; a closed port never grants admission."""
    try:
        if generation.exited():
            return False
        proc = psutil.Process(generation.pid)
        return any(c.status == psutil.CONN_LISTEN for c in proc.net_connections(kind='inet'))
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc


def has_container_ui_supervisor(generation: Generation) -> bool:
    """Recognize the full-mode entrypoint of a *published* UI after stop.

    This only explains a refusal. An absent/dead parent never proves that the
    UI exited, and a container environment alone is not evidence of respawn.
    """
    if not sys.platform.startswith('linux') or generation.role != 'ui' or generation.exited():
        return False
    try:
        parent = psutil.Process(generation.pid).parent()
        if parent is None:
            return False
        args = parent.cmdline()
        return (args[-2:] == ['/docker-entrypoint.sh', 'full'] and len(args) in (2, 3)
                and (len(args) == 2 or Path(args[0]).name == 'bash') and not generation.exited())
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc


def recorded_pids() -> set[int]:
    status = runtime.read_status()
    values = [status.get(key) for key in ('ui_pid', 'service_pid')]
    values.extend(runtime._read_pid_file(path) for path in (paths.get_runtime_ui_pid_path(), paths.get_runtime_pid_path()))
    values.append((runtime.read_service_instance_lock_record() or {}).get('pid'))
    return {pid for pid in values if type(pid) is int and pid > 0 and pid != os.getpid()}


def discover(*, retained: set[Generation], recorded: set[int]) -> set[Generation]:
    """A missing record or scan entry never releases a retained generation."""
    try:
        home = paths.get_vibe_remote_dir().stat()
        user = os.path.normcase(psutil.Process().username())
        live = {generation for generation in retained if not generation.exited()}
        pids = set(psutil.pids())
        if os.getpid() not in pids:
            raise CoverageUnknown
        for pid in (pids | recorded | {g.pid for g in retained}) - {os.getpid()}:
            generation = _observe(pid, recorded, home, user)
            if generation is not None:
                live.add(generation)
        return live
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc
