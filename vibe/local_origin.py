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
_PATH_RETRY = 30.0
_STALLED_AFTER = 60.0
_RUNNING = {}
_RUNNING_LOCK = threading.Lock()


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


_RESOURCE_ERRORS = {errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ENOBUFS, errno.EAGAIN, errno.EWOULDBLOCK}
_SOCKET_CLOSED = {errno.ECONNRESET, errno.ECONNABORTED, errno.ENETRESET, errno.ENOTCONN,
                  getattr(errno, 'ESHUTDOWN', -1), errno.EPIPE, errno.EBADF, errno.ENOTSOCK, errno.ETIMEDOUT}


def _failure(exc: Exception, *, socket_read=False) -> _Origin:
    """Resource limits and closed transports apply just to this request."""
    if isinstance(exc, MemoryError) or (isinstance(exc, RuntimeError) and exc.args == ("can't start new thread",)):
        return _Origin.RETRY
    if isinstance(exc, OSError):
        code = getattr(exc, 'winerror', None)
        if exc.errno in _RESOURCE_ERRORS or code in {4, 8, 14, 1450, 1455, 10024, 10035, 10055}:
            return _Origin.RETRY
        if socket_read and (isinstance(exc, ConnectionError) or exc.errno in _SOCKET_CLOSED
                            or code in {6, 10009, 10038, 10052, 10053, 10054, 10057, 10058, 10060}):
            return _Origin.RETRY
    return _Origin.UNAVAILABLE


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


def _generation(errors):
    from vibe import remote_access

    try:
        state = json.loads(remote_access._state_path().read_bytes())
        if not isinstance(state, dict):
            raise ValueError
    except FileNotFoundError:
        state = {}
    except Exception as exc:
        errors.append(exc)
        state = {}

    # PID files can be published separately from the three timestamped slots.
    hints = {}
    for path in (remote_access._pid_path, remote_access._candidate_pid_path):
        try:
            with path().open('rb') as stream:
                pid = int(stream.read())
                if pid <= 0:
                    raise ValueError
                hints[pid] = (None, os.fstat(stream.fileno()).st_mtime_ns)
        except FileNotFoundError:
            pass
        except Exception as exc:
            errors.append(exc)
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
    except Exception as exc:
        errors.append(exc)
        configured = None
    return hints, (state.get('binary_path'), configured)


def _canonical(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


class _Binaries:
    def __init__(self, files, failed):
        from vibe import remote_access

        self.runtime = ''
        self.files = set()
        for index, source in enumerate((lambda: paths.get_runtime_dir() / 'cloudflared',
                                        remote_access._legacy_cloudflared_path, *files)):
            try:
                path = source() if callable(source) else source
                if not path:
                    continue
                resolved = read_folder_sync(path, lambda p=path: _canonical(p), timeout=_PATH_TIMEOUT)
                if index == 0:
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
        self._retry_at = None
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

    def failed(self, exc: Exception, *, socket_read=False) -> _Origin:
        reason = type(exc).__name__
        if isinstance(exc, OSError) and exc.errno is not None:
            reason = errno.errorcode.get(exc.errno, reason)
        self.unavailable(reason)
        return _failure(exc, socket_read=socket_read)

    def _problems(self, errors):
        outcomes = [self.failed(exc) for exc in errors]
        if outcomes:
            return _Origin.RETRY if _Origin.RETRY in outcomes else _Origin.UNAVAILABLE
        return None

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
                    except Exception as exc:
                        if isinstance(exc, (psutil.AccessDenied, PermissionError)) and pid not in generation[0]:
                            continue
                        result = self.failed(exc)
                        if result is _Origin.RETRY:
                            break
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
            if self._retry_at is None and previous.get(pid) == hint and old_files == files:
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
        if self._problems(errors) is _Origin.RETRY:
            return _Origin.RETRY
        # Publish the usable identities even if one path could not be read.
        self._retry_at = time.monotonic() + _PATH_RETRY if errors else None
        self._scan_result = None
        self._binaries = binaries
        self._generation = generation
        return None

    def _refresh(self):
        with self._lock:
            errors = []
            generation = _generation(errors)
            problem = self._problems(errors)
            if problem is _Origin.RETRY:
                return (), problem
            if generation != self._generation or (self._retry_at is not None and time.monotonic() >= self._retry_at):
                if failure := self._publish(generation):
                    return tuple(self._known), failure
            if not self._scanning and self._scan_result in (None, _Origin.RETRY):
                threading.Thread(target=self._scan, daemon=True).start()
                self._scanning = True
            result = self._scan_result
            if result is not _Origin.RETRY and (problem or self._retry_at is not None):
                result = _Origin.UNAVAILABLE
            return tuple(self._known), result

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
                    for row in rows:
                        try:
                            if (not row.raddr or row.laddr[1] != client[1] or row.raddr[1] != server[1]
                                    or _endpoint(row.laddr) != client or _endpoint(row.raddr) != server):
                                continue
                        except (IndexError, TypeError, ValueError, AttributeError) as exc:
                            if result is not _Origin.RETRY:
                                result = self.failed(exc)
                            continue
                        if process.is_running():
                            return _Origin.CONNECTOR
                        result = _Origin.RETRY
                        break
                    else:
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
        except Exception as exc:
            problem = self.failed(exc, socket_read=True)
            if result is _Origin.RETRY or (sock is not None and sock.fileno() < 0):
                return _Origin.RETRY
            return problem
        try:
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

    def _work(self, client, server):
        worker = threading.get_ident()
        with _RUNNING_LOCK:
            _RUNNING[worker] = time.monotonic()
        try:
            return self.table.local(self.sock, client, server)
        finally:
            with _RUNNING_LOCK:
                del _RUNNING[worker]

    async def _run(self, client, server):
        # Only time inside the current worker calls counts, not time waiting for a slot.
        with _RUNNING_LOCK:
            stalled = len(_RUNNING) == _WORKER_COUNT and time.monotonic() - max(_RUNNING.values()) > _STALLED_AFTER
        if stalled:
            self.table.unavailable('workers_stalled')
            return _Origin.UNAVAILABLE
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
            job = _WORKERS.submit(lambda: self._work(client, server))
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
