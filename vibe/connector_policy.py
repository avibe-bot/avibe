"""Bind each network policy result to the managed connector that received it."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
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
_HANDOVER_SECONDS = 5.0


class HandoverFailed(RuntimeError):
    """An admitted launch failed before its caller could take ownership."""

    def __init__(self):
        super().__init__('connector_handover_failed')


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
    withdraw: Callable[[int], None],
) -> int:
    """Hold the child at the exec boundary until the parent has admitted this launch."""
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
            args = [sys.executable, '-I', '-S', '-B', str(Path(__file__).with_name('connector_macos.py')),
                    str(reply), str(gate), str(ui_port), *command]

            def hand_over(process):
                child.close()
                deadline = time.monotonic() + _HANDOVER_SECONDS
                answer = _receive(result, deadline)
                if answer != b'A' and (require_policy or answer != b'U'):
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
                })
                if (runtime._read_pid_file(pid_path) != pid or process.poll() is not None
                        or runtime.process_start_token(pid) != start or not os.path.samestat(info, os.stat(binary))
                        or time.monotonic() >= deadline or os.write(permit, b'G') != 1):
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
                raise RuntimeError

            return runtime._spawn_owned_process(
                args, stdout, stderr, env, bind_process_home=True, pass_fds=(reply, gate), hand_over=hand_over,
                withdraw=withdraw,
            ).pid
    except Exception:
        # Startup errors reach callers and logs. Never forward child data.
        raise HandoverFailed() from None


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
    for slot in ('candidate', 'draining'):
        other = state.get(slot)
        if other is not None:
            report[slot] = _observe(other, ui_port) if isinstance(other, dict) else 'unknown'
    if (remote._read_pid() != pid or _candidate_pid() != second_pid
            or remote._read_state() != state):
        return unknown
    return report
