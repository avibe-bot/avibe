"""Connection-scoped local origin for the UI listener."""
from __future__ import annotations

import asyncio
from collections import Counter
from enum import Enum, auto
import errno
import ipaddress
import json
import logging
import os
import socket
import sys
import threading
import time

import psutil

from config import paths
from config.v2_config import V2Config
from core.daemon_pool import DaemonPool
from core.folder_health import read_folder_sync

logger = logging.getLogger(__name__)
_KEY = 'avibe_local_origin'
_RESULT = 'avibe_request_origin'
_WORKER_COUNT = 2
_WORKERS = DaemonPool(_WORKER_COUNT, thread_name_prefix='local-origin')
_LOOKUP_TIMEOUT = 2.0
_PATH_TIMEOUT = 0.04


class _Origin(Enum):
    CONNECTOR = auto()
    LOCAL = auto()
    UNAVAILABLE = auto()
    RETRY = auto()

    @property
    def local(self) -> bool:
        return self in (_Origin.LOCAL, _Origin.UNAVAILABLE)

    @property
    def settled(self) -> bool:
        return self in (_Origin.LOCAL, _Origin.CONNECTOR)


def _failure(exc: Exception) -> _Origin:
    """Permission and unsupported facilities retain the existing local decision."""
    if isinstance(exc, (psutil.AccessDenied, PermissionError, NotImplementedError)):
        return _Origin.UNAVAILABLE
    if isinstance(exc, OSError) and (
        exc.errno in {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOPROTOOPT, errno.EOPNOTSUPP, errno.ENOTTY}
        or getattr(exc, 'winerror', None) in {5, 50, 10013, 10042, 10045}
    ):
        return _Origin.UNAVAILABLE
    return _Origin.RETRY


def _endpoint(pair):
    ip = ipaddress.ip_address(pair[0])
    return getattr(ip, 'ipv4_mapped', None) or ip, pair[1]


def _connected(sock) -> bool:
    if sock.fileno() < 0:
        return False
    if sys.platform == 'darwin':
        option = getattr(socket, 'TCP_CONNECTION_INFO', 262)
        return sock.getsockopt(socket.IPPROTO_TCP, option, 256)[0] == 4
    if sys.platform == 'linux' and hasattr(socket, 'TCP_INFO'):
        return sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 256)[0] == 1
    if sys.platform == 'win32':
        import ctypes

        # mstcpip.h: SIO_TCP_INFO, version zero; TCP_INFO_v0 starts with TCPSTATE.
        version, size = ctypes.c_ulong(), ctypes.c_ulong()
        data = ctypes.create_string_buffer(256)
        result = ctypes.windll.ws2_32.WSAIoctl(
            ctypes.c_size_t(sock.fileno()), ctypes.c_ulong(0xD8000027), ctypes.byref(version), 4,
            data, len(data), ctypes.byref(size), None, None,
        )
        if result:
            raise ctypes.WinError(ctypes.windll.ws2_32.WSAGetLastError())
        if size.value < 4:
            raise OSError('short TCP state')
        return int.from_bytes(data[:4], 'little') == 4
    raise NotImplementedError('TCP state unavailable')


def _unread(sock) -> int:
    if sys.platform == 'win32':
        import ctypes

        count = ctypes.c_ulong()
        # winsock2.h: FIONREAD returns an unsigned long.
        if ctypes.windll.ws2_32.ioctlsocket(ctypes.c_size_t(sock.fileno()), ctypes.c_long(0x4004667F),
                                           ctypes.byref(count)):
            raise ctypes.WinError(ctypes.windll.ws2_32.WSAGetLastError())
        return count.value
    import fcntl
    import termios

    if not hasattr(termios, 'FIONREAD'):
        raise NotImplementedError('unread byte count unavailable')
    return int.from_bytes(fcntl.ioctl(sock.fileno(), termios.FIONREAD, bytes(4)), sys.byteorder)


def _generation():
    from vibe import remote_access

    try:
        state = json.loads(remote_access._state_path().read_bytes())
        if not isinstance(state, dict):
            raise ValueError
    except FileNotFoundError:
        state = {}

    # PID files can be published separately from the three timestamped slots.
    hints = {}
    for path in (remote_access._pid_path(), remote_access._candidate_pid_path()):
        try:
            with path.open('rb') as stream:
                pid = int(stream.read())
                hints[pid] = (None, os.fstat(stream.fileno()).st_mtime_ns)
        except FileNotFoundError:
            pass
    for record in (state, state.get('active'), state.get('candidate'), state.get('draining')):
        if not isinstance(record, dict):
            continue
        pid = record.get('pid')
        if type(pid) is int and pid > 0:
            _, stamp = hints.get(pid, (None, None))
            hints[pid] = (record.get('started_at'), stamp)
    try:
        configured = V2Config.read_network(recover=False).remote_access.vibe_cloud.cloudflared_path
    except FileNotFoundError:
        configured = None
    return hints, (state.get('binary_path'), configured)


def _canonical(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


class _Binaries:
    def __init__(self, files, failed):
        from vibe import remote_access

        self.runtime = ''
        self.files = set()
        runtime = paths.get_runtime_dir() / 'cloudflared'
        for path in (runtime, remote_access._legacy_cloudflared_path(), *files):
            if not path:
                continue
            try:
                resolved = read_folder_sync(path, lambda p=path: _canonical(p), timeout=_PATH_TIMEOUT)
                if path == runtime:
                    self.runtime = resolved + os.sep
                else:
                    self.files.add(resolved)
            except Exception as exc:
                failed(exc)

    def matches(self, process) -> bool:
        # Only the OS path. Process.exe() also guesses from the command line.
        path = os.path.normcase(process._proc.exe())
        return path in self.files or bool(self.runtime and path.startswith(self.runtime))


class _Connectors:
    """One UI listener's set of (pid, OS creation time) identities."""

    def __init__(self):
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._counts = Counter()
        self._reported = {}
        self._generation = None
        self._known = set()
        self._scanning = False
        self._scan_result = None
        self.slots = asyncio.Semaphore(_WORKER_COUNT)

    def unavailable(self, reason):
        now = time.monotonic()
        with self._log_lock:
            self._counts[reason] += 1
            if reason in self._reported and now - self._reported[reason] < 60:
                return
            self._reported[reason] = now
            count = self._counts[reason]
        logger.warning('Local origin inspection unavailable reason=%s count=%d', reason, count)

    def failed(self, exc: Exception) -> _Origin:
        reason = type(exc).__name__
        if isinstance(exc, OSError) and exc.errno is not None:
            reason = errno.errorcode.get(exc.errno, reason)
        self.unavailable(reason)
        return _failure(exc)

    def _scan(self):
        while True:
            with self._lock:
                generation = self._generation
                binaries = self._binaries
            found = set()
            result = _Origin.LOCAL
            try:
                for pid in psutil.pids():
                    if pid <= 0:
                        continue
                    try:
                        process = psutil.Process(pid)
                        if binaries.matches(process):
                            found.add((pid, process.create_time()))
                    except psutil.NoSuchProcess:
                        continue
                    except (psutil.AccessDenied, PermissionError) as exc:
                        if pid in generation[0]:
                            result = self.failed(exc)
            except Exception as exc:
                result = self.failed(exc)
            with self._lock:
                self._known.update(found)
                if generation is self._generation:
                    self._scan_result = result
                    self._scanning = False
                    return

    def _publish(self, generation):
        hints, files = generation
        previous, old_files = self._generation or ({}, ())
        errors = []
        binaries = _Binaries(files, errors.append)
        for pid, hint in hints.items():
            if previous.get(pid) == hint and old_files == files:
                continue
            started, _ = hint
            try:
                process = psutil.Process(pid)
                created = process.create_time()
                # The record is timestamped just after launch.
                recorded = isinstance(started, (float, int)) and abs(created - started) <= 2
                if recorded or binaries.matches(process):
                    self._known.add((pid, created))
            except psutil.NoSuchProcess:
                continue
            except Exception as exc:
                errors.append(exc)
        if errors:
            outcomes = [self.failed(exc) for exc in errors]
            return _Origin.RETRY if _Origin.RETRY in outcomes else _Origin.UNAVAILABLE
        self._scan_result = None
        self._binaries = binaries
        self._generation = generation
        return None

    def _refresh(self):
        with self._lock:
            generation = _generation()
            if generation != self._generation:
                if failure := self._publish(generation):
                    return tuple(self._known), failure
            if not self._scanning and self._scan_result in (None, _Origin.RETRY):
                threading.Thread(target=self._scan, daemon=True).start()
                self._scanning = True
            return tuple(self._known), self._scan_result

    def start(self):
        def initial():
            try:
                self._refresh()
            except Exception as exc:
                self.failed(exc)

        try:
            threading.Thread(target=initial, daemon=True).start()
        except Exception as exc:
            self.failed(exc)

    def local(self, sock, client, server) -> _Origin:
        candidates, result = self._refresh()
        raw_client, raw_server = client, server
        client, server = _endpoint(client), _endpoint(server)
        for pid, created in candidates:
            try:
                process = psutil.Process(pid)
                if process.create_time() == created:
                    rows = process.net_connections(kind='tcp')
                    if any(row.raddr and _endpoint(row.laddr) == client and _endpoint(row.raddr) == server
                           for row in rows) and process.is_running():
                        return _Origin.CONNECTOR
                    continue
            except psutil.NoSuchProcess:
                pass
            except Exception as exc:
                problem = self.failed(exc)
                if result is not _Origin.RETRY:
                    result = problem
                continue
            with self._lock:
                self._known.discard((pid, created))
        if result is None:
            self.unavailable('incomplete_scan')
            result = _Origin.UNAVAILABLE
        try:
            if not _connected(sock):
                return _Origin.RETRY
            # Established alone identifies a live peer only with an empty receive queue.
            if not _unread(sock):
                return result
            from vibe.local_caller import CallerGone, _at_the_other_end

            try:
                pid = _at_the_other_end(raw_client, raw_server)
                if pid is None:
                    self.unavailable('unidentified_peer')
                    return _Origin.RETRY if result is _Origin.RETRY else _Origin.UNAVAILABLE
                if (pid, psutil.Process(pid).create_time()) in candidates:
                    return _Origin.CONNECTOR
                return result
            except (CallerGone, psutil.NoSuchProcess):
                return _Origin.RETRY
        except Exception as exc:
            problem = self.failed(exc)
            if result is _Origin.RETRY or (sock is not None and sock.fileno() < 0):
                return _Origin.RETRY
            return problem


class _Connection:
    def __init__(self, table, sock):
        self.table = table
        self.sock = sock
        self.lookup = None

    async def _run(self, client, server):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LOOKUP_TIMEOUT
        slot = asyncio.create_task(self.table.slots.acquire())
        try:
            await asyncio.wait({slot}, timeout=_LOOKUP_TIMEOUT)
            if not slot.done():
                raise asyncio.TimeoutError
            slot.result()
        except BaseException:
            if not slot.cancel() and not slot.cancelled() and slot.exception() is None:
                self.table.slots.release()
            raise
        try:
            if loop.time() >= deadline:
                raise asyncio.TimeoutError
            job = _WORKERS.submit(lambda: self.table.local(self.sock, client, server))
        except BaseException:
            self.table.slots.release()
            raise

        # Hold the slot until actual completion. Check the worker's own result
        # even if its notification is still waiting on the loop.
        def release(future):
            self.table.slots.release()
            if not future.cancelled():
                future.exception()

        notification = asyncio.wrap_future(job)
        notification.add_done_callback(release)
        try:
            await asyncio.wait({notification}, timeout=max(0, deadline - loop.time()))
            if job.done():
                return job.result()
            raise asyncio.TimeoutError
        finally:
            job.cancel()

    async def inspect(self, client, server):
        try:
            result = await self._run(client, server)
        except asyncio.TimeoutError:
            self.table.unavailable('lookup_timeout')
            result = _Origin.RETRY
        except Exception as exc:
            result = self.table.failed(exc)
        if not result.settled:
            self.lookup = None
        return result


def install(config) -> None:
    """Attach to Uvicorn's per-transport state, shared through HTTP reuse and upgrades."""
    table = _Connectors()

    class UIProtocol(config.http_protocol_class):
        def connection_made(self, transport):
            super().connection_made(transport)
            self.app_state = {**self.app_state, _KEY: _Connection(table, transport.get_extra_info('socket'))}

    config.http_protocol_class = UIProtocol
    table.start()


def _probe(scope) -> bool:
    path = scope.get('path')
    return (scope.get('type') == 'http' and scope.get('method') == 'GET' and path in ('/health', '/ready')
            and scope.get('raw_path', path.encode()) == path.encode())


async def _inspect(scope) -> _Origin:
    state = scope.get('state', {})
    connection = state.get(_KEY)
    if connection is None:
        return _Origin.UNAVAILABLE
    if _RESULT not in state:
        if connection.lookup is None:
            connection.lookup = asyncio.create_task(connection.inspect(scope.get('client'), scope.get('server')))
        state[_RESULT] = await asyncio.shield(connection.lookup)
    return state[_RESULT]


async def check(scope) -> bool:
    return _probe(scope) or (await _inspect(scope)).local


async def confirmed(scope) -> bool:
    return (await _inspect(scope)) is _Origin.LOCAL


def allowed(scope) -> bool:
    state = scope.get('state', {})
    connection = state.get(_KEY)
    if connection is None or _probe(scope):
        return True
    if _RESULT not in state:
        connection.table.unavailable('unprepared')
        return True
    return state[_RESULT].local
