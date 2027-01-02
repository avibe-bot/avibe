"""Bind each network policy result to the managed connector that received it."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform as os_platform
import re
import selectors
import sys
from sys import platform
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import psutil

from config import paths
from config.atomic_io import write_atomic
from core.process_isolation import PROCESS_HOME_ENV
from vibe import runtime


ENABLED = True  # Release-wide decision, never a per-home setting.
VERSION = 1
_HANDOVER_SECONDS = 15.0


class HandoverFailed(RuntimeError):
    """An admitted launch failed before its caller could take ownership."""

    def __init__(self, *, failure: str | None = None, unavailable: bool = False) -> None:
        super().__init__('connector_handover_failed')
        self.failure = failure
        self.unavailable = unavailable


# A missing or broken launcher cannot be its own fallback. Keep the same two
# pipes and publication barrier, with no interpolation of paths or arguments.
_ORDINARY_GATE = '''import os, sys
reply, gate = map(int, sys.argv[1:3])
os.set_inheritable(reply, False)
os.set_inheritable(gate, False)
os.chdir('/')
if os.write(reply, b'U') != 1 or os.read(gate, 2) != b'G':
    os._exit(4)
os.execv(sys.argv[4], sys.argv[4:])
'''


def _history() -> Path | None:
    if not ENABLED or platform != 'darwin':
        return None
    try:
        release = os_platform.mac_ver()[0]
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,2}', release):
            return paths.get_state_dir() / f'connector-macos-{release}.json'
    except (TypeError, ValueError, OSError):
        pass
    return None


# If storage failed, retry the write on the next observation, but do not
# forget a confirmed public round trip in this process in the meantime.
_unwritten: set[Path] = set()
# A UI process lives on one OS release. Only a history read on a worker or
# a confirmed return updates this hint. Never use it to grant an exception.
_delivered_home: tuple | None = None


def delivery_known() -> bool:
    """No filesystem or platform queries on the ASGI loop."""
    return _delivered_home == (paths._home_key(), paths.pinned_service_home())


def first_use() -> bool:
    """Only positive absence permits the first-use exception. Never expire it by pin."""
    return first_use_status() is True


def first_use_status() -> bool | None:
    global _delivered_home
    path = _history()
    if path is None:
        return None
    if path in _unwritten:
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        _delivered_home = None
        return True
    except OSError:
        return None
    _delivered_home = paths._home_key(), paths.pinned_service_home()
    return False


REASONS = ('launcher', 'early_exit', 'registration', 'delivery', 'tried_unreachable')


def comparison_group(binary: str) -> dict:
    history = _history()
    root = (paths.get_runtime_dir() / 'cloudflared' / 'versions').resolve()
    version = Path(binary).relative_to(root).parts[0]
    return {'system': history.name if history else None, 'binary_version': version, 'policy_version': VERSION}


def tried_unreachable(binary: str) -> bool:
    """An exception expires at the next start after 30 days, never on a running line."""
    from vibe import connector_comparison

    return connector_comparison.prefers_ordinary(binary)


def request_key(binary: str) -> dict | None:
    from vibe import connector_comparison, remote_access as remote

    if not first_use():
        return None
    try:
        request = remote._connector_requested_path().stat()
        return {**comparison_group(binary), 'boot': connector_comparison._boot(),
                'request': [request.st_dev, request.st_ino, request.st_mtime_ns]}
    except (OSError, ValueError, IndexError):
        return None


def take_early_exits(key: dict | None) -> int:
    """Each primary consumes the streak. Only a reaped early exit can extend it."""
    path = paths.get_runtime_dir() / 'connector-early-exits.json'
    try:
        data = runtime.read_json(path)
        path.unlink(missing_ok=True)
    except (OSError, ValueError, RecursionError):
        return 0
    if key and isinstance(data, dict) and data.get('key') == key:
        count = data.get('count')
        if type(count) is int and 1 <= count <= 2:
            return count
    return 0


def early_exit(key: dict, previous: int) -> bool:
    if previous == 2:
        return True  # One ordinary comparison, not yet a durable exception.
    runtime.write_json(paths.get_runtime_dir() / 'connector-early-exits.json',
                       {'key': key, 'count': previous + 1})
    return False


def managed_binary(binary: str) -> bool:
    # The runtime manager returns a canonical path under its version directory.
    # An explicit executable or a legacy copy elsewhere is not a managed pin.
    path = Path(binary)
    return (path.is_absolute() and path.name == 'cloudflared' and '..' not in path.parts
            and path.is_relative_to((paths.get_runtime_dir() / 'cloudflared' / 'versions').resolve()))


def managed_macos(config, binary: str) -> bool:
    from vibe import remote_access

    return ENABLED and platform == 'darwin' and managed_binary(binary) and not remote_access._explicit_cloudflared(config)


def target(port: int) -> dict[str, str]:
    return {'network_policy_target': f'macos:{VERSION}:{port}'}


def running_target(state: dict, pid: int) -> dict[str, str]:
    # Turning off future launches does not turn off a running policy. Even
    # a previous build's receipt on a spare requires a clean replacement.
    if not ENABLED and any(isinstance(state.get(k), dict) and 'network_policy' in state[k]
                           for k in ('active', 'candidate', 'draining')):
        return {'network_policy_target': 'previous'}
    # Reuse compares launch inputs, not health. A local failure is still an
    # attempt for this listener; a failed metrics read must not cause a restart.
    active = state.get('active')
    if not isinstance(active, dict) or active.get('pid') != pid:
        return {}
    receipt = active.get('network_policy')
    if (not isinstance(receipt, dict) or type(receipt.get('version')) is not int
            or receipt['version'] != VERSION or receipt.get('binary') != state.get('binary_path')
            or receipt.get('state') not in ('applied', 'unprotected')
            or type(receipt.get('ui_port')) is not int or not 1 <= receipt['ui_port'] <= 65535):
        return {}
    return target(receipt['ui_port'])


def _matches(process: psutil.Process, command: list[str]) -> bool | None:
    # Process.exe() may guess from argv[0] when the kernel won't identify the image.
    image = process._proc.exe()
    if not image or image != command[0]:
        return False if image else None
    argv = process.cmdline()
    if not argv or argv != command:
        return False if argv else None
    home = process.environ().get(PROCESS_HOME_ENV)
    return home == str(paths.physical_home(paths.get_vibe_remote_dir())) if home else None


def _receive(fd: int, deadline: float) -> bytes:
    # The UI may already have more file descriptors open than select() can handle.
    with selectors.DefaultSelector() as ready:
        ready.register(fd, selectors.EVENT_READ)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not ready.select(remaining):
            raise TimeoutError
        return os.read(fd, 2)


def _exec_observed(pid: int, start: str, command: list[str], info: os.stat_result, pid_path: Path) -> bool:
    """Retry an incomplete read across exec, never a proven change of identity."""
    def same_lifetime():
        token = runtime.process_start_token(pid)
        if token is not None and token != start:
            raise RuntimeError
        return token is not None

    try:
        if not same_lifetime() or not _matches(psutil.Process(pid), command):
            return False
        if not os.path.samestat(info, os.stat(command[0])):
            raise RuntimeError
        marker = runtime._read_pid_file(pid_path)
        if marker is not None and marker != pid:
            raise RuntimeError
        return marker == pid and same_lifetime()
    except (psutil.Error, OSError):
        return False


def spawn_macos(
    command: list[str], pid_path: Path, stdout: str, stderr: str, env: dict[str, str], *,
    ui_port: int, require_policy: bool, publish: Callable[[int, dict[str, Any]], None],
    withdraw: Callable[[int], None], fallback: str | None = None, watch_start: bool = False,
    comparison_owner: list | None = None, on_permitted: Callable[[], None] | None = None,
    ordinary_check: Callable[[], bool] | None = None,
) -> int:
    """Hold the child at the exec boundary until the parent has admitted this launch."""
    failure = None
    reaped = unavailable = False

    def ordinary_allowed():
        # A U from the policy launcher is never itself permission to exec.
        if not fallback:
            return False
        if fallback in ('local_reconnect', 'tried_unreachable'):
            return not comparison_owner and ordinary_check is not None and ordinary_check()
        return bool(comparison_owner) and first_use()

    def discarded(pid):
        nonlocal reaped
        withdraw(pid)
        reaped = True

    try:
        binary = command[0]
        info = os.stat(binary)
        if not info.st_ino or not os.path.isabs(sys.executable):
            raise RuntimeError
        with ExitStack() as parent, ExitStack() as child:
            result, reply = os.pipe()
            parent.callback(os.close, result)
            child.callback(os.close, reply)
            gate, permit = os.pipe()
            child.callback(os.close, gate)
            parent.callback(os.close, permit)
            launcher = ['-c', _ORDINARY_GATE] if fallback else [str(Path(__file__).with_name('connector_macos.py'))]
            args = [sys.executable, '-I', '-S', '-B', *launcher, str(reply), str(gate), str(ui_port), *command]
            deadline = time.monotonic() + _HANDOVER_SECONDS

            def hand_over(process):
                nonlocal failure, unavailable
                child.close()
                try:
                    answer = _receive(result, deadline)
                except TimeoutError:
                    failure = 'launcher'
                    raise
                if answer != b'A' and (require_policy or answer != b'U'):
                    failure = 'launcher'
                    # A timeout, broken pipe or unrecognised reply is not the
                    # launcher's positive report of local unavailability.
                    unavailable = require_policy and answer == b'U'
                    raise RuntimeError
                if (fallback and answer != b'U') or (answer == b'U' and not ordinary_allowed()):
                    raise RuntimeError
                pid = process.pid
                start = runtime.process_start_token(pid)
                if not start or process.poll() is not None or not os.path.samestat(info, os.stat(binary)):
                    raise RuntimeError
                # A reader can scan this PID while it is still Python. Publish its
                # lifetime as well as the marker *before* it can open a connection.
                write_atomic(pid_path, str(pid))
                publish(pid, {
                    'version': VERSION, 'state': 'applied' if answer == b'A' else 'unprotected',
                    'ui_port': ui_port, 'start': start, 'binary': binary,
                    'device': info.st_dev, 'inode': info.st_ino, 'launched_at': time.monotonic(),
                    **({'reason': fallback} if answer == b'U' else {}),
                    **({'comparing': comparison_owner} if comparison_owner else {}),
                })
                if ((answer == b'U' and not ordinary_allowed())
                        or runtime._read_pid_file(pid_path) != pid or process.poll() is not None
                        or runtime.process_start_token(pid) != start or not os.path.samestat(info, os.stat(binary))
                        or time.monotonic() >= deadline
                        or os.write(permit, b'G') != 1):
                    raise RuntimeError
                if on_permitted:
                    on_permitted()
                # CLOEXEC closes the result pipe. A failed exec or early death
                # can also close it: only the final image proves handover.
                if _receive(result, deadline) != b'':
                    raise RuntimeError
                parent.close()
                while process.poll() is None and time.monotonic() < deadline:
                    if _exec_observed(pid, start, command, info, pid_path):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            break
                        if watch_start:
                            # Observe only the start of this child, never infer
                            # an early death later from a missing status record.
                            port = int(command[3].rsplit(':', 1)[1])
                            while time.monotonic() < deadline:
                                if process.poll() is not None:
                                    failure = 'early_exit'
                                    raise RuntimeError
                                try:
                                    if _listening(psutil.Process(pid).net_connections(kind='tcp'), port):
                                        break
                                except psutil.NoSuchProcess:
                                    # The child may have exited since poll(). Only the
                                    # parent's next poll can establish that it did.
                                    pass
                                except (psutil.Error, OSError):
                                    break  # An inspection error is not a failure.
                                time.sleep(.05)
                        return
                    time.sleep(min(0.02, max(0., deadline - time.monotonic())))
                if process.poll() is not None:
                    failure = 'early_exit'
                raise RuntimeError

            return runtime._spawn_owned_process(
                args, stdout, stderr, env, bind_process_home=True, pass_fds=(reply, gate), hand_over=hand_over,
                withdraw=discarded,
            ).pid
    except Exception:
        # A permitted ordinary child can exit before its image is observed.
        # Its exit settles this comparison, not the protected startup streak.
        if reaped and comparison_owner and failure == 'early_exit':
            raise HandoverFailed(failure='comparison_exit') from None
        # Publication and identity errors never count, nor does a failed reap.
        raise HandoverFailed(failure=failure if reaped and not fallback else None,
                             unavailable=unavailable and reaped and not fallback) from None


def _listening(rows, port: int) -> bool:
    return any(row.status == psutil.CONN_LISTEN and row.laddr == ('127.0.0.1', port) for row in rows)


def _verified(record: dict, ui_port: int, *, scope=None) -> bool | None:
    """None is incomplete evidence, False a contradiction. Only True proves ownership."""
    from vibe import remote_access

    try:
        receipt = record['network_policy']
        pid, url = record['pid'], record['metrics_url']
        if (type(pid) is not int or pid <= 0 or type(receipt['version']) is not int
                or receipt['version'] != VERSION or receipt['ui_port'] != ui_port
                or receipt['state'] not in ('applied', 'unprotected')):
            return False
        start, binary = receipt['start'], receipt['binary']
        port = urlsplit(url).port
        if (not port or url != f'http://127.0.0.1:{port}' or not managed_binary(binary)
                or not isinstance(start, str) or not start):
            return False
        birth = runtime.process_start_token(pid)
        if birth != start:
            return False if birth is not None else None
        process = psutil.Process(pid)
        matches = _matches(process, remote_access._connector_command(binary, url))
        if not matches:
            return matches
        rows = process.net_connections(kind='tcp')
        if not _listening(rows, port):
            return None
        if scope is not None:
            from vibe import local_origin
            if not local_origin.accepted_peer(scope, rows, ui_port):
                return False
        info = os.stat(binary)
        if not info.st_ino or (info.st_dev, info.st_ino) != (receipt['device'], receipt['inode']):
            return False
        birth = runtime.process_start_token(pid)
        return birth == start if birth is not None else None
    except psutil.NoSuchProcess:
        return False
    except (KeyError, TypeError, ValueError, OSError, psutil.Error, AttributeError):
        return None


def _observe(record: dict, ui_port: int) -> str:
    return record['network_policy']['state'] if _verified(record, ui_port) else 'unknown'


def _pair(record: dict) -> dict:
    receipt = record['network_policy']
    root = (paths.get_runtime_dir() / 'cloudflared' / 'versions').resolve()
    version = Path(receipt['binary']).relative_to(root).parts[0]
    return {'binary_version': version, 'policy_version': receipt['version']}


def needs_delivery(record: dict) -> bool:
    """No more challenges after this stock version and policy have worked here."""
    path = _history()
    if path is None:
        return False
    try:
        return path in _unwritten or runtime.read_json(path) != _pair(record)
    except (KeyError, IndexError, TypeError, ValueError, OSError, RecursionError):
        return True


def active_evidence(record: dict, *, scope=None, comparing: bool = False, recovering: bool = False) -> bool | None:
    from vibe import connector_comparison, connector_recovery, remote_access as remote

    receipt = record.get('network_policy')
    expected = 'unprotected' if comparing or recovering else 'applied'
    if (not isinstance(receipt, dict) or receipt.get('state') != expected
            or (recovering and not connector_recovery.rescued(record))
            or (comparing and not connector_comparison.pending(record))):
        return False
    marker, active = remote._read_pid(), remote._state_connector('active')
    if (marker is not None and marker != record.get('pid')) or (active is not None and active != record):
        return False
    if marker is None or active is None:
        return None
    return _verified(record, receipt.get('ui_port'), scope=scope)


def owns_active(record: dict, *, scope=None, comparing: bool = False, recovering: bool = False) -> bool:
    return active_evidence(record, scope=scope, comparing=comparing, recovering=recovering) is True


def registration(record: dict) -> bool | None:
    """Only the transport decision uses /ready. Registration never proves delivery."""
    from vibe import remote_access as remote

    try:
        if not owns_active(record):
            return None
        serving = remote.tunnel_renewal._serving(record)
        return serving if owns_active(record) else None
    except Exception:
        return None


def remember_delivery(record: dict) -> None:
    global _delivered_home
    path = _history()
    if path is None:
        return
    _delivered_home = paths._home_key(), paths.pinned_service_home()
    try:
        if needs_delivery(record):
            write_atomic(path, json.dumps(_pair(record)))
        _unwritten.discard(path)
    except OSError:
        _unwritten.add(path)


def _ordinary_line(record: dict, binary: str, ui_port: int) -> bool:
    receipt = record.get('network_policy')
    return (isinstance(receipt, dict) and receipt.get('binary') == binary
            and receipt.get('reason') == 'tried_unreachable' and 'comparing' not in receipt
            and _observe(record, ui_port) == 'unprotected')


def ordinary_spare_allowed(state: dict | None, pid: int | None, binary: str, ui_port: int) -> bool:
    """A spare can already serve. It cannot borrow a personal or expired exception."""
    if not state or not pid or state.get('pid') != pid or state.get('binary_path') != binary:
        return False
    active = state.get('active')
    return (isinstance(active, dict) and active.get('pid') == pid and _ordinary_line(active, binary, ui_port)
            and tried_unreachable(binary))


def rollback_allowed(state: dict, pid: int | None, draining: dict, ui_port: int, binary: str) -> bool:
    """Restoring an old drain cannot bypass the replacement admission rule."""
    return (_observe(draining, ui_port) == 'applied'
            or (_ordinary_line(draining, binary, ui_port) and ordinary_spare_allowed(state, pid, binary, ui_port)))


def _candidate_pid() -> int | None:
    from vibe import remote_access

    # A corrupt or unreadable PID file is not evidence that there is no second launch.
    try:
        return int(remote_access._candidate_pid_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None


def retiring_processes() -> dict[int, psutil.Process] | None:
    """Identify every incumbent before replacing it on a build without the policy.

    Authorization requires the current profile. Retirement only requires the
    original process: its pin may already be pruned and its port superseded.
    Called under lifecycle exclusion. None means leave the slots alone.
    """
    from vibe import remote_access as remote

    try:
        state = remote._launch_state() or {}
        processes = {}
        for key, marker in (('active', remote._pid_path()), ('candidate', remote._candidate_pid_path()),
                            ('draining', None)):
            record = state.get(key)
            if record is not None and not isinstance(record, dict):
                return None
            pid = record['pid'] if record is not None else state.get('pid') if key == 'active' else None
            if key == 'active' and state.get('pid', pid) != pid:
                return None
            marked = None
            if marker is not None:
                try:
                    marked = int(marker.read_text(encoding='utf-8'))
                except FileNotFoundError:
                    pass  # status() may have collected a dead primary.
                if marked is not None and (marked <= 0 or marked != pid):
                    return None
            if pid is None and record is None:
                continue
            if type(pid) is not int or pid <= 0:
                return None
            live = remote._cloudflared_pid_state(pid)
            if live in ('dead', 'other'):
                continue
            if live != 'cloudflared' or (marker is not None and marked != pid):
                return None
            if not record or 'network_policy' not in record:
                continue  # An ordinary slot has only the original command and home checks.
            receipt = record['network_policy']
            binary, birth = receipt['binary'], receipt['start']
            if not managed_binary(binary) or not birth or runtime.process_start_token(pid) != birth:
                return None
            process = psutil.Process(pid)
            if (not _matches(process, remote._connector_command(binary, record['metrics_url']))
                    or runtime.process_start_token(pid) != birth):
                return None
            processes[pid] = process
        return processes
    except (OSError, KeyError, TypeError, ValueError, AttributeError, psutil.Error, HandoverFailed):
        return None


def limited(status: dict) -> bool | None:
    """Summarize the live snapshot, never the setting or the last attempt."""
    report = status.get('network_policy')
    if (not ENABLED or platform != 'darwin' or status.get('running') is not True
            or not isinstance(report, dict) or report.get('schema_version') != 1):
        return None
    # Explicit launches have no managed receipt. A single known ordinary
    # participant rules out a limit, but every participant must prove it.
    states = [report.get('state'), *(report[k] for k in ('candidate', 'draining') if k in report)]
    if 'unprotected' in states:
        return False
    return True if all(value == 'applied' for value in states) else None


def snapshot(pid: int | None, ui_port: int, *, running: bool) -> dict[str, Any]:
    """Report only fixed values. A second process can be carrying traffic already."""
    from vibe import remote_access as remote

    unknown = {'schema_version': 1, 'state': 'unknown'}
    state = remote._read_state() or {}
    active = state.get('active')
    if running and (not isinstance(active, dict) or active.get('pid') != pid or state.get('pid') != pid):
        return unknown
    candidate = state.get('candidate')
    second_pid = candidate.get('pid') if isinstance(candidate, dict) else None
    if _candidate_pid() != second_pid:
        return unknown
    # A surviving spare is not a replacement for the active launch in this sample.
    report = {'schema_version': 1, 'state': _observe(active, ui_port) if running else 'unknown'}
    if report['state'] == 'unprotected':
        reason = active['network_policy'].get('reason')
        if reason in REASONS:
            report['reason'] = reason
    for slot in ('candidate', 'draining'):
        other = state.get(slot)
        if other is not None:
            report[slot] = _observe(other, ui_port) if isinstance(other, dict) else 'unknown'
    if (remote._read_pid() != pid or _candidate_pid() != second_pid
            or remote._read_state() != state):
        return unknown
    return report
