"""Observe released service and UI generations during a device storage handoff.

This inventory never stops a process. A PID file is a search hint, not authority
or an exhaustive list: a reload publishes the child before the parent exits.
The caller freezes UI admission and service entry before relying on the result.
"""
from __future__ import annotations

import ast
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
        # Absolute symlinks in a foreign root would be followed in *our* root.
        # Don't make a positive or negative identification across that boundary.
        if not (base.joinpath('ns/mnt').samefile('/proc/self/ns/mnt') and base.joinpath('root').samefile('/proc/self/root')):
            raise CoverageUnknown
        if not target.is_absolute():
            cwd = proc.cwd()
            if not cwd or not Path(cwd).is_absolute() or not base.joinpath('cwd').samefile(cwd):
                raise CoverageUnknown
            return Path(cwd) / target
    if target.is_absolute():
        return target
    cwd = proc.cwd()
    if not cwd or not Path(cwd).is_absolute():
        raise CoverageUnknown
    return Path(cwd) / target


def _path_at_birth(path: Path, born: float) -> Path:
    """Resolve every link that contributes to the lookup, including indirect targets.

    A changed link vetoes an identification. A missing component or an
    unverifiable lookup is not evidence that the original path led elsewhere.
    """
    resolved = Path(path.anchor)
    parts = list(reversed(path.parts[1:]))
    links = 0
    while parts:
        part = parts.pop()
        if part == '..':
            resolved = resolved.parent
            continue
        candidate = resolved / part
        info = candidate.lstat()
        if not stat.S_ISLNK(info.st_mode):
            resolved = candidate
            continue
        links += 1
        if links > 40 or info.st_ctime > born:
            raise CoverageUnknown
        target = candidate.readlink()
        after = candidate.lstat()
        if not os.path.samestat(after, info) or after.st_ctime_ns != info.st_ctime_ns:
            raise CoverageUnknown
        if target.is_absolute():
            resolved = Path(target.anchor)
        parts.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    if not resolved.samefile(path):
        raise CoverageUnknown
    return resolved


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
    all_resolved = True
    born = proc.create_time()
    for name in candidates:
        try:
            resolved = _path_at_birth(_target_path(proc, name), born)
            info = resolved.stat()
        except FileNotFoundError:
            all_resolved = False
            continue
        except _READ_ERRORS:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        if os.path.samestat(info, home):
            return True
        if info.st_ctime > born:
            all_resolved = False  # A new directory cannot disprove a former binding.
        # A long-lived process may have selected the legacy directory before
        # the modern default was created. Consider both physical identities.
    # A long-lived process can chdir after expanding a relative AVIBE_HOME.
    # Its current directory proves no negative about the originally selected home.
    return False if all_resolved and all(Path(name).is_absolute() for name in candidates) else None


def _python_entry(args):
    """Parse only interpreter switches. Arguments after the entry belong to the application."""
    i = 0
    ambiguous = False
    switches = set()
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            return 'script', args[i] if i < len(args) else '', ambiguous, switches
        if arg == '--check-hash-based-pycs':
            i += 1
            continue
        if not arg.startswith('-') or arg == '-':
            if ambiguous and arg != 'main.py' and Path(arg).name not in ('main.py', 'service_main.py'):
                # Could be an operand of an unknown switch. If a recognizable
                # entry follows, make no affirmative role/stop selection.
                continue
            return 'script', arg, ambiguous, switches
        flags = arg[1:]
        for n, flag in enumerate(flags):
            if flag in 'mcWX':
                operand = flags[n+1:]
                if not operand:
                    operand = args[i] if i < len(args) else ''
                    i += 1
                if flag in 'mc':
                    return flag, operand, ambiguous, switches
                break
            switches.add(flag)
            if flag not in 'bBdEhiIOPqRsSuvVx':
                ambiguous = True
                break
    return None, '', ambiguous, switches


def _product_entry(file: Path, leaf: str) -> bool:
    """A physical entry in this build or in an independently recognizable older tree."""
    current = runtime.get_project_root()
    roots = [current, file.parent, file.parent.parent]
    for root in roots:
        if not (root / 'vibe/runtime.py').is_file() or not (root / 'core/controller.py').is_file():
            continue
        candidate = root / leaf
        try:
            if file.samefile(candidate):
                return True
        except FileNotFoundError:
            continue
    return False


def _entry_file(proc, path):
    # A newly published file or retargeted link is not evidence of what a
    # still-live interpreter ran. Timestamps can veto a match, never prove one.
    born = proc.create_time()
    file = _path_at_birth(path, born)
    info = file.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_ctime > born:
        raise CoverageUnknown
    return file


def _import_role(proc, argv, switches, leaf, role):
    """Inspect ordinary launch roots only. Never load a module, .pth file or entry code."""
    env = proc.environ()
    ignore_env = bool({'I', 'E'} & switches)
    roots = [] if ({'I', 'P'} & switches or (not ignore_env and env.get('PYTHONSAFEPATH'))) else ['.']
    if not ignore_env and env.get('PYTHONPATH'):
        roots.extend(value or '.' for value in env['PYTHONPATH'].split(os.pathsep))
    # The supported installed launcher uses the absolute venv interpreter. Do
    # not infer its import root from our sys.path or the base Python symlink.
    python = Path(argv[0])
    if python.is_absolute() and 'S' not in switches:
        prefix = _target_path(proc, str(python.parent.parent))
        if (prefix/'pyvenv.cfg').is_file() and _target_path(proc, str(python)).samefile(proc.exe()):
            sites = [prefix/'Lib/site-packages'] if os.name == 'nt' else list(prefix.glob('lib/python*/site-packages'))
            if len(sites) == 1:
                # Already in the process's filesystem context.
                roots.append(str(sites[0].resolve(strict=True)))
    parts = Path(leaf).parts
    for root in roots:
        location = _target_path(proc, root)
        # A zip or a shadowing module/package is not proof of our import.
        if location.is_file() or (len(parts) > 1 and (location/(parts[0]+'.py')).is_file()):
            return 'unknown'
        if len(parts) > 1 and not (location/parts[0]/'__init__.py').is_file():
            continue
        path = location/leaf
        if len(parts) == 1 and not path.exists():
            continue
        file = _entry_file(proc, path)
        return role if _product_entry(file, leaf) else 'unknown'
    return 'unknown'


def _role(proc: psutil.Process, argv: list[str]) -> Role | Literal['unknown'] | None:
    if not argv:
        return 'unknown'
    if runtime._systemd_scope_target_argv(argv):
        image = _read(proc.exe)
        return None if image and Path(image).name == 'systemd-run' else 'unknown'
    executable = Path(argv[0]).name.lower()
    if executable in ('service_main.py', 'main.py'):
        kind, entry, uncertain, switches = 'script', argv[0], False, set()
    else:
        kind, entry, uncertain, switches = _python_entry(argv[1:])
        if not executable.startswith(('python', 'pypy')):
            # A wrapper's arguments do not identify a service. A disguised
            # interpreter or an unavailable OS image is not a negative either.
            image = _read(proc.exe)
            if not image or Path(image).name.lower().startswith(('python', 'pypy')):
                return 'unknown'
            return None
    if uncertain:
        return 'unknown'
    if kind == 'c':
        if not _UI_ENTRY.match(entry):
            return None
        if len(entry) > 8192:
            return 'unknown'
        try:
            called = any(isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                         and isinstance(node.value.func, ast.Name) and node.value.func.id == 'run_ui_server'
                         for node in ast.parse(entry).body)
        except (SyntaxError, ValueError, RecursionError):
            called = False
        return _import_role(proc, argv, switches, 'vibe/ui_server.py', 'ui') if called else 'unknown'
    if kind == 'm':
        leaf = {'main': 'main.py', 'vibe.service_main': 'vibe/service_main.py'}.get(entry)
        if leaf is None:
            return None
        return _import_role(proc, argv, switches, leaf, 'service')
    if kind != 'script' or entry in ('', '-'):
        return None
    plausible = Path(entry).name.lower() in ('service_main.py', 'main.py')
    # Includes .zip and .pyz: Python can execute a hard-linked service script
    # under either suffix. A suffix never overrides an inode or link count.
    file = _entry_file(proc, _target_path(proc, entry))
    if any(_product_entry(file, leaf) for leaf in ('main.py', 'vibe/service_main.py')):
        return 'service'
    # A moved install or changed cwd can leave a different accessible main.py.
    # Lack of a layout match is not sufficient to dismiss that execution.
    if (plausible or file.name in ('main.py', 'service_main.py') or file.stat().st_nlink != 1
            or not Path(entry).is_absolute()):
        # A different file at a relative name after chdir cannot rule out the
        # original entry, even if the new file itself predates this process.
        return 'unknown'
    return None


def _observe(pid: int, recorded: set[int], home: os.stat_result, user: str, *, retry: bool = True) -> Generation | None:
    try:
        proc = psutil.Process(pid)
        owner = _read(proc.username)
        if owner is not None and os.path.normcase(owner) != user:
            return None
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        start = runtime.process_start_token(pid)
        argv = _read(proc.cmdline)
        if argv:
            try:
                role = _role(proc, argv)
            except (psutil.AccessDenied, OSError, RuntimeError):
                role = 'unknown'
        else:
            # Unavailable argv is not a negative by itself. Only an unrecorded
            # non-interpreter with a corroborating OS image is out of scope.
            role = 'unknown'
            name = _read(proc.name) or ''
            if name and pid not in recorded and not name.lower().startswith(('python', 'pypy')):
                image = _read(proc.exe)
                if image and not Path(image).name.lower().startswith(('python', 'pypy')):
                    role = None
        matches = None if role is None else _same_home(proc, home)
        if not start:
            raise CoverageUnknown
        if runtime.process_start_token(pid) != start:
            # Never combine fields read from different occupants. Reclassify
            # once; recurring churn is not evidence of an empty slot.
            if retry:
                return _observe(pid, recorded, home, user, retry=False)
            raise CoverageUnknown
        if role is None or matches is False:
            return None
        if not matches or owner is None or role == 'unknown':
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
        # A witnessed birth is not reclassified by its later argv or files.
        # Stop selection intentionally does a separate *fresh* observation.
        witnessed = {g.pid for g in live}
        for pid in (pids | recorded | {g.pid for g in retained}) - witnessed - {os.getpid()}:
            generation = _observe(pid, recorded, home, user)
            if generation is not None:
                live.add(generation)
        return live
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc
