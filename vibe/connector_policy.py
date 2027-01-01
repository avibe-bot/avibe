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


VERSION = 1
_HANDOVER_SECONDS = 15.0


class HandoverFailed(RuntimeError):
    """An admitted launch failed before its caller could take ownership."""

    def __init__(self, *, failure: str | None = None) -> None:
        super().__init__('connector_handover_failed')
        self.failure = failure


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
    if platform != 'darwin':
        return None
    try:
        release = os_platform.mac_ver()[0]
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,2}', release):
            return paths.get_state_dir() / f'connector-macos-{release}.json'
    except (TypeError, ValueError, OSError):
        pass
    return None


# If storage failed, retry the write on the next observation, but do not
# forget a confirmed registration in this process in the meantime.
_unwritten: set[Path] = set()


def first_use() -> bool:
    """Only positive absence permits the first-use exception. Never expire it by pin."""
    path = _history()
    if path is None or path in _unwritten:
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _attempts() -> tuple[Path, list] | None:
    from vibe import remote_access as remote

    history = _history()
    if not history or not first_use():
        return None
    try:
        request = remote._connector_requested_path().stat()
    except OSError:
        return None
    return (paths.get_runtime_dir() / 'connector-first-start.json',
            [history.name, request.st_dev, request.st_ino, request.st_mtime_ns])


def failures(reason: str | None = None) -> str | None:
    """Under the lifecycle lock: charge one finished primary, never a sample or spare."""
    from vibe import remote_access as remote

    attempt = _attempts()
    if not attempt:
        return None
    path, key = attempt
    try:
        data = runtime.read_json(path) or {}
    except (OSError, ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict) or data.get('request') != key:
        data = {}
    count = data.get('count')
    if type(count) is not int or not 0 <= count <= 3:
        count = 0
    # An exit during boot can precede network configuration. Only use local
    # interface facts here, never a DNS lookup or a dial under the lock.
    if (reason or data.get('reason')) == 'registration' and not remote.network_interfaces(require_up=True)['interfaces']:
        return None
    if reason:
        count = min(count + 1, 3)
        runtime.write_json(path, {'request': key, 'count': count, 'reason': reason})
    else:
        reason = data.get('reason')
    return reason if count == 3 and reason in ('launcher', 'registration') else None


def consume_fallback(reason: str) -> None:
    attempt = _attempts()
    if not attempt or failures() != reason:
        raise HandoverFailed()
    attempt[0].unlink()


def managed_binary(binary: str) -> bool:
    # The runtime manager returns a canonical path under its version directory.
    # An explicit executable or a legacy copy elsewhere is not a managed pin.
    path = Path(binary)
    return (path.is_absolute() and path.name == 'cloudflared' and '..' not in path.parts
            and path.is_relative_to((paths.get_runtime_dir() / 'cloudflared' / 'versions').resolve()))


def managed_macos(config, binary: str) -> bool:
    from vibe import remote_access

    return platform == 'darwin' and managed_binary(binary) and not remote_access._explicit_cloudflared(config)


def target(port: int) -> dict[str, str]:
    return {'network_policy_target': f'macos:{VERSION}:{port}'}


def running_target(state: dict, pid: int) -> dict[str, str]:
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


def _matches(process: psutil.Process, command: list[str]) -> bool:
    # Process.exe() may guess from argv[0] when the kernel won't identify the image.
    return (process._proc.exe() == command[0] and process.cmdline() == command
            and process.environ().get(PROCESS_HOME_ENV) == str(paths.physical_home(paths.get_vibe_remote_dir())))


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
    withdraw: Callable[[int], None], fallback: str | None = None,
) -> int:
    """Hold the child at the exec boundary until the parent has admitted this launch."""
    failure = None
    reaped = False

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
                nonlocal failure
                child.close()
                try:
                    answer = _receive(result, deadline)
                except TimeoutError:
                    failure = 'launcher'
                    raise
                if answer != b'A' and (require_policy or answer != b'U'):
                    failure = 'launcher'
                    raise RuntimeError
                if answer == b'U' and not first_use():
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
                    'device': info.st_dev, 'inode': info.st_ino,
                    **({'reason': fallback or 'launcher'} if answer == b'U' else {}),
                })
                if (runtime._read_pid_file(pid_path) != pid or process.poll() is not None
                        or runtime.process_start_token(pid) != start or not os.path.samestat(info, os.stat(binary))
                        or time.monotonic() >= deadline or (answer == b'U' and not first_use())
                        or os.write(permit, b'G') != 1):
                    raise RuntimeError
                # CLOEXEC closes the result pipe. A failed exec or early death
                # can also close it: only the final image proves handover.
                if _receive(result, deadline) != b'':
                    raise RuntimeError
                parent.close()
                while process.poll() is None and time.monotonic() < deadline:
                    if _exec_observed(pid, start, command, info, pid_path):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            break
                        return
                    time.sleep(min(0.02, max(0., deadline - time.monotonic())))
                # After G, stock can already have exited during discovery.
                # An unverifiable live process is never a failed registration.
                if process.poll() is not None:
                    failure = 'registration'
                raise RuntimeError

            return runtime._spawn_owned_process(
                args, stdout, stderr, env, bind_process_home=True, pass_fds=(reply, gate), hand_over=hand_over,
                withdraw=discarded,
            ).pid
    except Exception:
        # Publication and identity errors never count, nor does a failed reap.
        raise HandoverFailed(failure=failure if reaped and not fallback else None) from None


def _observe(record: dict, ui_port: int) -> str:
    from vibe import remote_access

    try:
        receipt = record['network_policy']
        pid, url = record['pid'], record['metrics_url']
        if (type(pid) is not int or pid <= 0 or type(receipt['version']) is not int
                or receipt['version'] != VERSION or receipt['ui_port'] != ui_port
                or receipt['state'] not in ('applied', 'unprotected')):
            return 'unknown'
        start, binary = receipt['start'], receipt['binary']
        port = urlsplit(url).port
        if (not port or url != f'http://127.0.0.1:{port}' or not managed_binary(binary)
                or not isinstance(start, str) or not start or runtime.process_start_token(pid) != start):
            return 'unknown'
        process = psutil.Process(pid)
        if not _matches(process, remote_access._connector_command(binary, url)):
            return 'unknown'
        if not any(row.status == psutil.CONN_LISTEN and row.laddr == ('127.0.0.1', port)
                   for row in process.net_connections(kind='tcp')):
            return 'unknown'
        info = os.stat(binary)
        if ((info.st_dev, info.st_ino) == (receipt['device'], receipt['inode'])
                and info.st_ino and runtime.process_start_token(pid) == start):
            return receipt['state']
    except (KeyError, TypeError, ValueError, OSError, psutil.Error, AttributeError):
        pass
    return 'unknown'


def _pair(record: dict) -> dict:
    receipt = record['network_policy']
    root = (paths.get_runtime_dir() / 'cloudflared' / 'versions').resolve()
    version = Path(receipt['binary']).relative_to(root).parts[0]
    return {'binary_version': version, 'policy_version': receipt['version']}


def needs_registration(record: dict) -> bool:
    """After first proof, the normal monitor need not scrape this pair twice."""
    path = _history()
    if path is None:
        return False
    try:
        return path in _unwritten or runtime.read_json(path) != _pair(record)
    except (KeyError, IndexError, TypeError, ValueError, OSError, RecursionError):
        return True


def registration(record: dict, *, slot: str = 'active') -> bool | None:
    """Remember any proven success, but return only current /ready availability."""
    from vibe import remote_access as remote

    receipt = record.get('network_policy')
    if not isinstance(receipt, dict) or receipt.get('state') != 'applied':
        return None
    path = _history()
    if path is None:
        return None

    def owns_listener():
        pid = record['pid']
        marker = _candidate_pid() if slot == 'candidate' else remote._read_pid()
        return (marker == pid and remote._state_connector(slot) == record
                and _observe(record, receipt['ui_port']) == 'applied')

    try:
        if not owns_listener():
            return None
        serving = remote.tunnel_renewal._serving(record)
        ever_registered = serving
        if not serving:
            # The first registration can come and go between two /ready
            # samples. Stock increments this counter after a successful RPC.
            metrics = remote.tunnel_renewal._metrics(record, '/metrics')
            success = re.search(rb'^cloudflared_tunnel_tunnel_register_success(?:_total)?'
                                rb'\{rpcName="registerConnection"\} ([0-9.eE+]+)$', metrics, re.M)
            ever_registered = bool(success and float(success[1]) >= 1)
        if not owns_listener():
            return None
        if not ever_registered:
            return False
        pair = _pair(record)
    except Exception:
        return None
    try:
        if needs_registration(record):
            write_atomic(path, json.dumps(pair))
        _unwritten.discard(path)
    except OSError:
        _unwritten.add(path)
    return serving


def candidate_requires_policy(state: dict | None, pid: int | None, ui_port: int) -> bool:
    """Even before promotion a second process can serve requests."""
    if not state or not pid or state.get('pid') != pid:
        return True
    active = state.get('active')
    if not isinstance(active, dict) or active.get('pid') != pid:
        return True
    if 'network_policy' not in active:
        # Before policy-aware launches neither the request nor the slot had it.
        return 'network_policy_target' in state
    return _observe(active, ui_port) != 'unprotected'


def rollback_allowed(state: dict, pid: int | None, draining: dict, ui_port: int) -> bool:
    """Restoring an old drain cannot bypass the replacement admission rule."""
    return not candidate_requires_policy(state, pid, ui_port) or _observe(draining, ui_port) == 'applied'


def _candidate_pid() -> int | None:
    from vibe import remote_access

    # A corrupt or unreadable PID file is not evidence that there is no second launch.
    try:
        return int(remote_access._candidate_pid_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None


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
        if reason in ('launcher', 'registration'):
            report['reason'] = reason
    for slot in ('candidate', 'draining'):
        other = state.get(slot)
        if other is not None:
            report[slot] = _observe(other, ui_port) if isinstance(other, dict) else 'unknown'
    if (remote._read_pid() != pid or _candidate_pid() != second_pid
            or remote._read_state() != state):
        return unknown
    return report
