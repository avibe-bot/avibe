"""Observe released service and UI generations during a device storage handoff.

This inventory never stops a process. A PID file is a search hint, not authority
or an exhaustive list: a reload publishes the child before the parent exits.
The caller freezes UI admission and service entry before relying on the result.
"""
from __future__ import annotations

import ast
import ipaddress
import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
import socket
import stat
import sys
from typing import Literal

import psutil

from config import paths
from vibe import runtime

Role = Literal['service', 'ui']


_SCRIPTS = ('main.py', 'service_main.py')
_MODULES = {'main': 'main.py', 'vibe.service_main': 'vibe/service_main.py'}
_ENTRIES = (*_SCRIPTS, 'module main', 'module vibe.service_main', 'page server', 'command unreadable')
_LABELS = frozenset(f'{exe} {entry}' for exe in ('python', 'process') for entry in _ENTRIES)
_REASONS = frozenset(('argv_unavailable', 'entry_unresolved', 'origin_unresolved', 'home_unplaced',
                      'record_conflict', 'identity_unverified', 'awaiting_exit', 'respawning_ui'))
_BIRTH = re.compile(r'(?:[0-9]{1,18}(?:\.[0-9]{1,12})?|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[0-9]{1,20})\Z')


def valid_birth(value):
    return isinstance(value, str) and len(value) <= 60 and _BIRTH.fullmatch(value) is not None


@dataclass(frozen=True)
class Blocker:
    """Last observed only; never a stop target. Unknown birth is explicitly null."""
    pid: int
    start: str | None
    label: str
    reason: str

    def __post_init__(self):
        if (type(self.pid) is not int or not 0 < self.pid <= 2**32-1
                or self.start is not None and not valid_birth(self.start)
                or self.label not in _LABELS or self.reason not in _REASONS):
            raise ValueError('Invalid blocker')

    @classmethod
    def from_status(cls, data):
        if isinstance(data, dict):
            try:
                return cls(**{key: data[key] for key in ('pid', 'start', 'label', 'reason')})
            except (KeyError, ValueError, TypeError):
                pass
        return None

    def fields(self):
        return asdict(self)


class CoverageUnknown(RuntimeError):
    """A plausible predecessor could not be identified or ruled out."""
    def __init__(self, blocker: Blocker | None = None, *, read_race=False):
        super().__init__('Process coverage unknown')
        self.blocker = blocker
        self.read_race = read_race or (blocker is not None and blocker.reason in ('argv_unavailable', 'identity_unverified'))


def _birth_state(pid: int, start: str | None) -> Literal['gone', 'replaced', 'live'] | None:
    """A replacement proves exit of the old birth, not absence of a new occupant."""
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return 'gone'
        token = runtime.process_start_token(pid)
        if token is None:
            return 'gone' if not proc.is_running() else None
        return 'replaced' if start is not None and token != start else 'live'
    except psutil.NoSuchProcess:
        return 'gone'
    except (psutil.Error, OSError):
        return None


@dataclass(frozen=True)
class Generation:
    pid: int
    start: str
    role: Role
    label: str = field(default='process command unreadable', compare=False)

    def blocker(self, reason):
        return Blocker(self.pid, self.start if valid_birth(self.start) else None, self.label, reason)

    def exited(self) -> bool:
        state = _birth_state(self.pid, self.start)
        if state is None:
            raise CoverageUnknown(self.blocker('identity_unverified'))
        return state != 'live'


_READ_ERRORS = (psutil.AccessDenied, OSError)
_UI_ENTRY = re.compile(r'^\s*from\s+vibe\.ui_server\s+import\s+run_ui_server\s*[;\n]')


def _read(fn):
    try:
        return fn()
    except _READ_ERRORS:
        return None


class _ProcessReadFailed(CoverageUnknown):
    """Distinguish missing process attributes from uncertain on-disk launch evidence."""


def _process_value(fn, *, allow_empty=False):
    try:
        value = fn()
    except psutil.NoSuchProcess:
        raise
    except (psutil.Error, OSError):
        raise _ProcessReadFailed from None
    if value is None or (not allow_empty and not value):
        raise _ProcessReadFailed
    return value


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
            cwd = _process_value(proc.cwd)
            if not cwd or not Path(cwd).is_absolute() or not base.joinpath('cwd').samefile(cwd):
                raise CoverageUnknown
            return Path(cwd) / target
    if target.is_absolute():
        return target
    cwd = _process_value(proc.cwd)
    if not cwd or not Path(cwd).is_absolute():
        raise CoverageUnknown
    return Path(cwd) / target


# Whole-second boot time plus a process clock tick on Linux; allow coarse
# local filesystem timestamps as well. Use the same conservative window on
# macOS and Windows rather than treating a nanosecond stat field as accuracy.
_PATH_BIRTH_MARGIN = 4.0  # seconds


def _predates_birth(info: os.stat_result, born: float) -> bool:
    """Only a change strictly outside the uncertainty window can predate launch."""
    return math.isfinite(born) and 0 < info.st_ctime < born - _PATH_BIRTH_MARGIN


def _observed_path(path: Path, born: float) -> Path:
    """Resolve the current path, rejecting links observed to change after birth.

    This detects changed links, not historical directory moves. Path negatives
    assume no external swap of an ancestor while this generation is live.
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
        # readlink follows a path, not a pinned handle. Windows lstat's creation
        # clock cannot prove the reparse point was unchanged since launch.
        if links > 40 or os.name == 'nt' or not _predates_birth(info, born):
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


def _home_creation_time(directory: Path, info: os.stat_result) -> float | None:
    """Creation time of this physical directory only, never evidence of path/link stability."""
    if os.name == 'nt':
        # Here (and only here) the question is the directory's creation time.
        return getattr(info, 'st_birthtime', info.st_ctime)
    if sys.platform == 'darwin':
        return getattr(info, 'st_birthtime', None)
    if not sys.platform.startswith('linux'):
        return None
    import ctypes
    import struct

    statx = getattr(ctypes.CDLL(None), 'statx', None)
    if statx is None:
        return None
    # linux/stat.h: the 256-byte UAPI has stx_mask at 0, stx_btime at 0x50.
    # AT_EMPTY_PATH queries the pinned directory, not a second path resolution.
    fd = os.open(directory, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), info):
            raise CoverageUnknown
        result = ctypes.create_string_buffer(256)
        if statx(fd, b'', 0x1000, 0x800, ctypes.byref(result)) or not struct.unpack_from('=I', result)[0] & 0x800:
            return None
        sec, ns = struct.unpack_from('=qI', result, 0x50)
        return sec + ns / 1e9 if ns < 1_000_000_000 else None
    finally:
        os.close(fd)


def _home_predates_birth(directory, info, born):
    created = _home_creation_time(directory, info)
    if created is None:
        return _predates_birth(info, born)
    return math.isfinite(born) and 0 < created < born - _PATH_BIRTH_MARGIN


def _same_home(proc: psutil.Process, home: os.stat_result) -> bool | None:
    env = _process_value(proc.environ)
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
    modern_predates = False
    born = _process_value(proc.create_time)
    for index, name in enumerate(candidates):
        try:
            target = _target_path(proc, name)
            resolved = _observed_path(target, born)
            info = resolved.stat()
        except FileNotFoundError:
            # The released default prefers .avibe. A genuinely absent fallback
            # is irrelevant if the modern directory predates this launch. A
            # dangling link or an unverified parent is not an absent leaf.
            if index == 1 and modern_predates:
                parent = _observed_path(_target_path(proc, name).parent, born)
                try:
                    (parent / Path(name).name).lstat()
                except FileNotFoundError:
                    continue
            all_resolved = False
            continue
        except _READ_ERRORS:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        if os.path.samestat(info, home):
            return True
        if not _home_predates_birth(resolved, info, born):
            all_resolved = False  # A new directory cannot disprove a former binding.
        elif not value and index == 0:
            modern_predates = True
        # A long-lived process may have selected the legacy directory before
        # the modern default was created. Consider both physical identities.
    # A long-lived process can chdir after expanding a relative AVIBE_HOME.
    # Its current directory proves no negative about the originally selected home.
    return False if all_resolved and all(Path(name).is_absolute() for name in candidates) else None


def _tokens(argv):
    """Plausibility only: scan *all* argv without opening an entry, cwd, image or home."""
    for i, arg in enumerate(argv):
        name = os.path.normcase(os.path.basename(arg))
        if name in _SCRIPTS:
            yield name, arg
        opt = re.match(r'^-[bBdEhiIOPqRsSuvVx]*([mc])', arg)
        if opt:
            value = arg[opt.end():] or (argv[i+1] if i+1 < len(argv) else '')
            if opt[1] == 'm' and value in _MODULES:
                yield 'module ' + value, value
            elif opt[1] == 'c' and _UI_ENTRY.match(value):
                yield 'page server', value


def _label(argv, entry):
    # The executable spelling is diagnostic only; never echo it or use it for scope.
    python = argv and re.fullmatch(r'python(?:w|[23](?:\.[0-9]+)?)?(?:\.exe)?',
                                   os.path.basename(argv[0]).lower())
    return ('python ' if python else 'process ') + entry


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
                    return flag, operand, ambiguous or not operand, switches
                break
            switches.add(flag)
            if flag not in 'bBdEhiIOPqRsSuvVx':
                ambiguous = True
                break
    return None, '', ambiguous, switches


def _product_entry(file: Path, leaf: str, *, missing=False) -> bool:
    """A physical entry in this build or in an independently recognizable older tree."""
    current = runtime.get_project_root()
    roots = [current, file.parent, file.parent.parent]
    for root in roots:
        if not (root / 'vibe/runtime.py').is_file() or not (root / 'core/controller.py').is_file():
            continue
        candidate = root / leaf
        if missing:
            if file == candidate:
                return True
            continue
        try:
            if file.samefile(candidate):
                return True
        except FileNotFoundError:
            continue
    return False


class _RecentFile(CoverageUnknown):
    def __init__(self, file):
        super().__init__()
        self.file = file


class _EntryHistoryUnknown(CoverageUnknown):
    def __init__(self, role):
        super().__init__()
        self.role = role


def _entry_file(proc, path):
    # A newly published file or retargeted link is not evidence of what a
    # still-live interpreter ran. Timestamps can veto a match, never prove one.
    born = _process_value(proc.create_time)
    file = _observed_path(path, born)
    info = file.stat()
    if not stat.S_ISREG(info.st_mode):
        raise CoverageUnknown
    if os.name == 'nt':
        from core.agent_core.tools.windows_files import change_time_ns, open_attributes
        fd = open_attributes(str(file))
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise CoverageUnknown
            changed = change_time_ns(fd) / 1_000_000_000
        finally:
            os.close(fd)
        predates = math.isfinite(born) and 0 < changed < born - _PATH_BIRTH_MARGIN
    else:
        predates = _predates_birth(info, born)
    if not predates:
        raise _RecentFile(file)
    return file


def _matches_entry(proc, path, leaves, role):
    """Only a recognizable entry with inconclusive file history can use a stop witness."""
    try:
        file = _entry_file(proc, path)
    except _RecentFile as recent:
        if any(_product_entry(recent.file, leaf) for leaf in leaves):
            raise _EntryHistoryUnknown(role) from None
        raise CoverageUnknown from None
    except FileNotFoundError:
        # A missing leaf in a known layout, not an unreadable parent, a
        # dangling link, a foreign root, or some other missing import origin.
        parent = _observed_path(path.parent, _process_value(proc.create_time))
        file = parent / path.name
        try:
            file.lstat()
        except FileNotFoundError:
            if any(_product_entry(file, leaf, missing=True) for leaf in leaves):
                raise _EntryHistoryUnknown(role) from None
        raise CoverageUnknown from None
    return any(_product_entry(file, leaf) for leaf in leaves)


def _native_image(proc):
    """Return the native image object and its reported name; never infer either from argv."""
    # psutil.Process.exe() guesses argv[0] on denial or an empty native result.
    native = getattr(getattr(proc, '_proc', None), 'exe', None)
    name = _read(native) if native is not None else None
    if not name or not os.path.isabs(name):
        return None
    obj = Path('/proc') / str(proc.pid) / 'exe' if sys.platform.startswith('linux') else Path(name)
    return obj, os.path.basename(name)


_INTERPRETER = re.compile(r'(?:pythonw?|pypy)(?:[23](?:\.[0-9]+)?)?(?:\.exe)?', re.ASCII | re.IGNORECASE)


def _interpreter_image(image):
    if image is None:
        return False
    obj, name = image
    # On Linux samefile must stat the live procfs object, not the readlink pathname.
    for known in (sys.executable, getattr(sys, '_base_executable', None)):
        if known and _read(lambda: obj.samefile(known)):
            return True
    return _INTERPRETER.fullmatch(name) is not None


def _import_role(proc, argv, switches, leaf, role, image):
    """Inspect ordinary launch roots only. Never load a module, .pth file or entry code."""
    # A readable empty environment can still resolve an absolute venv entry;
    # unlike home placement, import resolution does not require HOME.
    env = _process_value(proc.environ, allow_empty=True)
    ignore_env = bool({'I', 'E'} & switches)
    roots = [] if ({'I', 'P'} & switches or (not ignore_env and env.get('PYTHONSAFEPATH'))) else ['.']
    if not ignore_env and env.get('PYTHONPATH'):
        roots.extend(value or '.' for value in env['PYTHONPATH'].split(os.pathsep))
    # The supported installed launcher uses the absolute venv interpreter. Do
    # not infer its import root from our sys.path or the base Python symlink.
    python = Path(argv[0])
    if image is not None and python.is_absolute() and 'S' not in switches:
        prefix = _target_path(proc, str(python.parent.parent))
        interpreter = _target_path(proc, str(python))
        cfg = prefix/'pyvenv.cfg'
        same_environment = cfg.is_file() and interpreter.samefile(image[0])
        if (not same_environment and cfg.is_file() and os.name == 'nt'
                and python.parent.name.casefold() == 'scripts'
                and python.name.casefold() in {'python.exe', 'pythonw.exe'} and interpreter.is_file()):
            # A Windows redirector is a separate file. Only its configured base
            # image (not any Python with the same basename) can supply this root.
            same_environment = runtime._windows_venv_base(interpreter).samefile(image[0])
        if same_environment:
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
        return role if _matches_entry(proc, path, (leaf,), role) else 'unknown'
    return 'unknown'


def _stable_missing(directory: Path, names: tuple[str, ...], born: float) -> bool:
    """Pin the directory owning the first missing name; don't follow a dangling marker."""
    for name in names:
        physical = _observed_path(directory, born)
        fd = os.open(physical, os.O_RDONLY | os.O_DIRECTORY)
        try:
            before = os.fstat(fd)
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                after = directory.stat()
                return (before.st_ino != 0 and os.path.samestat(before, after)
                        and 0 < before.st_ctime_ns == after.st_ctime_ns and _predates_birth(after, born))
        finally:
            os.close(fd)
        directory = physical / name
    return False


def _nonproduct_script(proc, value, relative_entry):
    # Shipped relative script launches do not chdir. A wrapper argument does
    # not identify its child's cwd. Windows ctime is not a directory change time.
    if os.name == 'nt' or (not os.path.isabs(value) and value != relative_entry):
        return False
    born = _process_value(proc.create_time)
    file = _entry_file(proc, _target_path(proc, value))
    before = file.stat()
    if (not before.st_ino or before.st_nlink != 1 or not before.st_ctime_ns
            or any(_product_entry(file, leaf) for leaf in _MODULES.values())):
        return False
    if not all(_stable_missing(file.parent, names, born) for names in (('vibe', 'runtime.py'), ('runtime.py',))):
        return False
    after = _entry_file(proc, _target_path(proc, value)).stat()
    return os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns and after.st_nlink == 1


def _role(proc: psutil.Process, argv: list[str], tokens=None, *, image=None) -> Role | Literal['unknown', 'different_script'] | None:
    """Identify the entry, not its executor. None excludes by grammar; a path negative needs every script token."""
    if not argv or not argv[0]:
        return 'unknown'
    tokens = list(_tokens(argv)) if tokens is None else tokens
    if not tokens:
        return None
    if os.path.normcase(os.path.basename(argv[0])) in _SCRIPTS:
        kind, entry, uncertain, switches = 'script', argv[0], False, set()
    else:
        # sys.executable may have any name. Interpret the entry shape, without
        # giving wrappers an exemption or assigning a role from their names.
        kind, entry, uncertain, switches = _python_entry(argv[1:])
    if not uncertain and kind == 'c' and _UI_ENTRY.match(entry):
        if len(entry) > 8192:
            return 'unknown'
        try:
            called = any(isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                         and isinstance(node.value.func, ast.Name) and node.value.func.id == 'run_ui_server'
                         for node in ast.parse(entry).body)
        except (SyntaxError, ValueError, RecursionError):
            called = False
        return _import_role(proc, argv, switches, 'vibe/ui_server.py', 'ui', image) if called else 'unknown'
    if not uncertain and kind == 'm' and entry in _MODULES:
        return _import_role(proc, argv, switches, _MODULES[entry], 'service', image)
    actual = entry if not uncertain and kind == 'script' and os.path.normcase(os.path.basename(entry)) in _SCRIPTS else None
    if actual:
        if _matches_entry(proc, _target_path(proc, actual), _MODULES.values(), 'service'):
            return 'service'
    if (all(label in _SCRIPTS for label, _ in tokens)
            and all(_nonproduct_script(proc, value, actual) for _, value in tokens)):
        return 'different_script'
    return 'unknown'


def _observe(pid: int, recorded: set[int], home: os.stat_result, user: str, *, retry: bool = True, stop_witness=None, current_page=None) -> Generation | None:
    label, start = 'process command unreadable', None
    def unknown(reason, *, read_race=False):
        return CoverageUnknown(Blocker(pid, start if valid_birth(start) else None, label, reason) if pid > 0 else None,
                               read_race=read_race)
    try:
        proc = psutil.Process(pid)
        if os.name == 'posix':
            ids = _read(proc.uids)
            if ids is not None and (ids.real != os.getuid() or ids.effective != os.getuid()):
                return None
        else:
            owner = _read(proc.username)
            if owner is not None and os.path.normcase(owner) != user:
                return None
        argv = _read(proc.cmdline)
        tokens = list(_tokens(argv)) if argv and argv[0] else []
        if argv and argv[0] and not tokens:
            return None  # Released grammar: no birth, entry or home lookup.
        label = _label(argv, tokens[0][0] if tokens else 'command unreadable')
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        start = runtime.process_start_token(pid)
        if not tokens:
            raise unknown('argv_unavailable')
        if not start or _read(proc.cmdline) != argv:
            raise unknown('identity_unverified')
        page_shape = any(label == 'page server' for label, _ in tokens)
        if current_page is not None and page_shape and current_page(Generation(pid, start, 'ui')):
            return None  # Live birth, build, capability and physical home, independent of import roots.
        image = _native_image(proc)
        read_failed = False
        history_role = None
        try:
            role = _role(proc, argv, tokens, image=image)
        except _EntryHistoryUnknown as exc:
            history_role, role = exc.role, 'unknown'
        except _ProcessReadFailed:
            read_failed, role = True, 'unknown'
        except (CoverageUnknown, psutil.AccessDenied, OSError):
            role = 'unknown'
        try:
            matches = _same_home(proc, home) if role != 'different_script' else None
        except _ProcessReadFailed:
            read_failed, matches = True, None
        except (CoverageUnknown, psutil.AccessDenied, OSError):
            matches = None
        # A native image is affirmative evidence only for a matching entry and home;
        # its absence cannot veto a grammar or structural exclusion.
        if (history_role and stop_witness is not None and matches and _interpreter_image(image)
                and stop_witness(history_role, proc, start, argv)):
            role = history_role
        launch = role in ('service', 'ui') and matches and _interpreter_image(image)
        if runtime.process_start_token(pid) != start:
            raise unknown('identity_unverified')
        if role == 'different_script' or matches is False:
            if pid in recorded:
                raise unknown('record_conflict')
            return None
        if role not in ('service', 'ui'):
            if current_page is not None and matches is None and not read_failed and pid not in recorded and not history_role and all(
                    key == 'page server' or key.startswith('module ') for key, _ in tokens):
                return None  # Import spelling alone neither identifies Avibe nor places it in this home.
            if current_page is not None and page_shape and matches:
                raise PagePublicationPending(Generation(pid, start, 'ui', label))
            raise unknown('entry_unresolved' if tokens[0][0] in _SCRIPTS else 'origin_unresolved', read_race=read_failed)
        if not matches:
            raise unknown('home_unplaced', read_race=read_failed)
        if os.name != 'posix' and owner is None:
            raise unknown('identity_unverified')
        if not launch:
            label = 'process ' + tokens[0][0]
            raise unknown('identity_unverified')
        return Generation(pid, start, role, 'python ' + tokens[0][0])
    except psutil.NoSuchProcess:
        return None
    except CoverageUnknown as exc:
        doubt = exc
    except (psutil.Error, OSError):
        doubt = unknown('identity_unverified')
    state = _birth_state(pid, start)
    if state == 'gone':
        return None
    if state == 'replaced' and retry:
        # The old birth cannot block. Classify the new occupant independently;
        # if it too changes or cannot be read, the census retains that doubt.
        return _observe(pid, recorded, home, user, retry=False, stop_witness=stop_witness, current_page=current_page)
    raise doubt from None


def owns_released_ui_endpoint(proc, argv) -> bool:
    """Numeric-only publisher: exact shipped command AND that process's own bound socket."""
    from vibe.desktop_runtime import normalize_desktop_port, ui_listener_hosts

    if len(argv) == 5 and argv == runtime.ui_server_argv(argv[0], argv[3], argv[4]):
        host, port = argv[3:]
    elif len(argv) == 3 and argv[1] == '-c':
        docker = re.fullmatch(r"\nfrom vibe\.ui_server import run_ui_server\nrun_ui_server\('0\.0\.0\.0', ([0-9]{1,5})\)\n", argv[2])
        if not docker:
            return False
        host, port = '0.0.0.0', docker[1]
    else:
        return False
    try:
        port = normalize_desktop_port(port)
        if sys.platform.startswith('linux') and not (Path('/proc')/str(proc.pid)/'ns/net').samefile('/proc/self/ns/net'):
            return False
        endpoints = set()
        for name in ui_listener_hosts(host):
            family = socket.AF_INET6 if ':' in name else socket.AF_INET
            addrs = socket.getaddrinfo(name, port, family, socket.SOCK_STREAM)
            ips = {ipaddress.ip_address(a[4][0]) for a in addrs}
            if len(ips) != 1 or any(a[4][3] for a in addrs if family == socket.AF_INET6):
                # The socket observation doesn't identify a DNS alternative or an IPv6 zone.
                return False
            endpoints.add((family, ips.pop(), port))
        owned = {(c.family, ipaddress.ip_address(c.laddr.ip), c.laddr.port)
                 for c in proc.net_connections(kind='tcp') if c.status == psutil.CONN_LISTEN
                 and c.type == socket.SOCK_STREAM and c.laddr}
        return bool(endpoints) and endpoints <= owned
    except (psutil.AccessDenied, OSError, ValueError, NotImplementedError):
        return False


def has_listener(generation: Generation) -> bool:
    """A serving UI can motivate abandonment; a closed port never grants admission."""
    try:
        if generation.exited():
            return False
        proc = psutil.Process(generation.pid)
        return any(c.status == psutil.CONN_LISTEN for c in proc.net_connections(kind='inet'))
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        raise CoverageUnknown(generation.blocker('identity_unverified')) from None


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
    except (psutil.Error, OSError):
        raise CoverageUnknown(generation.blocker('identity_unverified')) from None


def recorded_pids() -> set[int]:
    status = runtime.read_status()
    values = [status.get(key) for key in ('ui_pid', 'service_pid')]
    values.extend(runtime._read_pid_file(path) for path in (paths.get_runtime_ui_pid_path(), paths.get_runtime_pid_path()))
    values.append((runtime.read_service_instance_lock_record() or {}).get('pid'))
    return {pid for pid in values if type(pid) is int and pid > 0 and pid != os.getpid()}


class PagePublicationPending(CoverageUnknown):
    """A page-shaped entry in this home has not demonstrated its capability yet."""

    def __init__(self, generation):
        super().__init__(generation.blocker('origin_unresolved'))
        self.generation = generation


def discover(*, retained: set[Generation], recorded: set[int], stop_witness=None, current_page=None,
             recheck: set[int] | None = None) -> set[Generation]:
    """A missing record or scan entry never releases a retained generation."""
    try:
        home = paths.get_vibe_remote_dir().stat()
        user = os.path.normcase(psutil.Process().username()) if os.name == 'nt' else ''
        live = {generation for generation in retained if not generation.exited()}
        pids = set(psutil.pids())
        if os.getpid() not in pids:
            raise CoverageUnknown
        # A witnessed birth is not reclassified by its later argv or files.
        # Stop selection intentionally does a separate *fresh* observation.
        witnessed = {g.pid for g in live}
        for pid in (pids | recorded | (recheck or set()) | {g.pid for g in retained}) - witnessed - {os.getpid()}:
            try:
                generation = _observe(pid, recorded, home, user, stop_witness=stop_witness, current_page=current_page)
            except CoverageUnknown:
                if recheck is not None:
                    # An incomplete scan must not lose either an earlier witness
                    # or the unreadable pid, even if the next listing omits it.
                    retained.update(live)
                    recheck.add(pid)
                raise
            if generation is not None:
                live.add(generation)
        return live
    except (psutil.Error, OSError) as exc:
        raise CoverageUnknown from exc
