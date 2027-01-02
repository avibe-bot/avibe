"""Connection-scoped local origin for the UI listener."""
from __future__ import annotations

import asyncio
from collections import Counter
from enum import Enum, auto
import errno
import ipaddress
import json
import logging
import math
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
#: How far a recorded start may lie from the one the system names.
_START_SLACK = 2
_RUNNING = {}
_RUNNING_LOCK = threading.Lock()


class _Origin(Enum):
    CONNECTOR = auto()
    LOCAL = auto()
    SEPARATE = auto()
    UNAVAILABLE = auto()
    RETRY = auto()

    @property
    def permits(self) -> bool:
        # This check can only limit an independent grant, never confer one.
        return self in (_Origin.LOCAL, _Origin.SEPARATE, _Origin.UNAVAILABLE)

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
        if socket_read and _socket_closed(exc):
            return _Origin.RETRY
    return _Origin.UNAVAILABLE


def _socket_closed(exc: Exception) -> bool:
    return isinstance(exc, OSError) and (isinstance(exc, ConnectionError) or exc.errno in _SOCKET_CLOSED or getattr(
        exc, 'winerror', None) in {6, 10009, 10038, 10052, 10053, 10054, 10057, 10058, 10060})


def _address(value):
    # The socket, interface and process tables can spell the same IP differently.
    ip = ipaddress.ip_address(value)
    if getattr(ip, 'scope_id', None) is not None:
        ip = ipaddress.ip_address(ip.packed)
    return getattr(ip, 'ipv4_mapped', None) or ip


def _endpoint(pair):
    return _address(pair[0]), pair[1]


def _interface_has_address(peer) -> bool:
    for records in psutil.net_if_addrs().values():
        for record in records:
            if record.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            try:
                if _address(record.address) == peer:
                    return True
            except ValueError:
                continue
    return False


def _preparation_pressure(exc):
    # A native loader may report EMFILE as an ImportError without an errno.
    if not isinstance(exc, ImportError):
        return False
    if _failure(exc.__cause__ or exc.__context__) is _Origin.RETRY:
        return True
    detail = str(exc)
    return any(f'errno={code})' in detail or f'[Errno {code}]' in detail or detail.endswith(os.strerror(code))
               for code in _RESOURCE_ERRORS)


def _prepare():
    global remote_access
    from vibe import remote_access


def _prepare_caller():
    global local_caller
    from vibe import local_caller


def _prepare_settings():
    from storage import migrations  # noqa: F401 - read_network's bootstrap guard
    if sys.platform == 'win32':
        import msvcrt  # noqa: F401 - open_snapshot's descriptor adapter
        from core.agent_core.tools import windows_files

        windows_files._kernel32()


def _prepare_home():
    if sys.platform != 'win32':
        import pwd  # noqa: F401 - expanduser for a configured executable


def _prepare_socket():
    global fcntl, termios, ctypes, _winsock
    if sys.platform == 'win32':
        import ctypes
        _winsock = _bind_winsock(ctypes)
    else:
        import fcntl
        import termios


def _bind_winsock(ffi):
    api = ffi.WinDLL('ws2_32', use_last_error=True)
    handle, word, pointer = ffi.c_size_t, ffi.c_ulong, ffi.c_void_p
    api.WSAIoctl.argtypes = [handle, word, pointer, word, pointer, word, ffi.POINTER(word), pointer, pointer]
    api.ioctlsocket.argtypes = [handle, ffi.c_long, ffi.POINTER(word)]
    api.WSAIoctl.restype = api.ioctlsocket.restype = ffi.c_int
    return api


def _connected(sock) -> bool:
    if sock.fileno() < 0:
        return False
    if sys.platform == 'darwin':
        option = getattr(socket, 'TCP_CONNECTION_INFO', 262)
        return sock.getsockopt(socket.IPPROTO_TCP, option, 256)[0] == 4
    if sys.platform == 'linux' and hasattr(socket, 'TCP_INFO'):
        return sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 256)[0] == 1
    if sys.platform == 'win32':
        # mstcpip.h: SIO_TCP_INFO, version zero; TCP_INFO_v0 starts with TCPSTATE.
        version, size = ctypes.c_ulong(), ctypes.c_ulong()
        data = ctypes.create_string_buffer(256)
        result = _winsock.WSAIoctl(sock.fileno(), 0xD8000027, ctypes.byref(version), 4,
                                   data, len(data), ctypes.byref(size), None, None)
        if result:
            raise ctypes.WinError(ctypes.get_last_error())
        if size.value < 4:
            raise OSError('short TCP state')
        return int.from_bytes(data[:4], 'little') == 4
    raise NotImplementedError('TCP state unavailable')


def _unread(sock) -> int:
    if sys.platform == 'win32':
        count = ctypes.c_ulong()
        # winsock2.h: FIONREAD returns an unsigned long.
        if _winsock.ioctlsocket(sock.fileno(), 0x4004667F, ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        return count.value
    if not hasattr(termios, 'FIONREAD'):
        raise NotImplementedError('unread byte count unavailable')
    return int.from_bytes(fcntl.ioctl(sock.fileno(), termios.FIONREAD, bytes(4)), sys.byteorder)


def _mac_start(receipt):
    # Only a canonical Darwin process_start_token can supersede the older
    # wall-clock hint. Other platforms and damaged records keep that hint.
    if sys.platform != 'darwin' or not isinstance(receipt, dict):
        return None
    token = receipt.get('start')
    if not isinstance(token, str):
        return None
    try:
        start = float(token)
    except ValueError:
        return None
    return start if math.isfinite(start) and start > 0 and repr(start) == token else None


def _generation(errors, *, settings=True):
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
                hints[pid] = ((), os.fstat(stream.fileno()).st_mtime_ns, ())
        except FileNotFoundError:
            pass
        except Exception as exc:
            errors.append(exc)
    for record in (state, state.get('active'), state.get('candidate'), state.get('draining')):
        if not isinstance(record, dict):
            continue
        pid = record.get('pid')
        if type(pid) is int and pid > 0:
            times, stamp, tokens = hints.get(pid, ((), None, ()))
            started = record.get('started_at')
            token = _mac_start(record.get('network_policy'))
            if token is not None:
                tokens += (token,)
            elif type(started) in (int, float):
                times += (started,)
            hints[pid] = (times, stamp, tokens)
    try:
        configured = V2Config.read_network(recover=False).remote_access.vibe_cloud.cloudflared_path if settings else None
    except FileNotFoundError:
        configured = None
    except Exception as exc:
        errors.append(exc)
        configured = None
    return hints, (state.get('binary_path'), configured)


def _canonical(path) -> str:
    path = os.path.expanduser(path)
    try:
        return os.path.normcase(os.path.realpath(path, strict=True))
    except FileNotFoundError:
        return os.path.normcase(os.path.abspath(path))


def _file_id(path):
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino) if info.st_ino else None


def _target(path):
    resolved = _canonical(path)
    return resolved, _file_id(resolved)


_EXITED = {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}


def _process(pid):
    process = psutil.Process(pid)
    # Exited but unreaped processes can still have a valid creation time and PID.
    if sys.platform != 'win32' and process.status() in _EXITED:
        raise psutil.NoSuchProcess(pid)
    # psutil can construct a PID-only object on AccessDenied. Never retain one.
    if process._ident[1] is None:
        raise psutil.AccessDenied(pid)
    return process


class _Binaries:
    def __init__(self, files, failed, *, expand_home=True):
        self.runtime = self.directory = None
        self.files = set()
        self.identities = set()
        self.names = {'cloudflared', 'cloudflared.exe'}
        for index, source in enumerate((lambda: paths.get_runtime_dir() / 'cloudflared',
                                        remote_access._legacy_cloudflared_path, *files)):
            try:
                path = source() if callable(source) else source
                if not path or (not expand_home and str(path).startswith('~')):
                    continue
                resolved, identity = read_folder_sync(path, lambda p=path: _target(p), timeout=_PATH_TIMEOUT)
                if index == 0:
                    self.runtime = resolved + os.sep
                    self.directory = identity
                else:
                    self.files.add(resolved)
                    self.names.add(os.path.basename(resolved).casefold())
                    if identity is not None:
                        self.identities.add(identity)
            except Exception as exc:
                failed(exc)

    def matches(self, path) -> bool:
        # Exact OS paths, including any version under the managed tree, need no disk read.
        if path in self.files or (self.runtime and path.startswith(self.runtime)):
            return True
        if os.path.basename(path).casefold() not in self.names:
            return False
        # Charge an alternate spelling's deadline only to the path being examined.
        return read_folder_sync(path, lambda: self._same_file(path), timeout=_PATH_TIMEOUT)

    def _same_file(self, path):
        if self.identities and _file_id(path) in self.identities:
            return True
        if self.directory is not None:
            parent = os.path.dirname(path)
            while parent and parent != path:
                if _file_id(parent) == self.directory:
                    return True
                path, parent = parent, os.path.dirname(parent)
        return False


class _Connectors:
    """One UI listener's set of psutil process identities, retained across clock steps."""

    def __init__(self):
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._counts = Counter()
        self._reported = {}
        self._generation = None
        self._retry_at = None
        self._known = set()
        self._retired = set()
        self._scanning = False
        self._scan_result = None
        self.slots = asyncio.Semaphore(_WORKER_COUNT)
        self._missing = set()
        self._pending = {'records': _prepare, 'caller': _prepare_caller, 'settings': _prepare_settings,
                         'home': _prepare_home, 'socket': _prepare_socket}
        self._prepare_parts()

    def _prepare_parts(self):
        # Before listen, then under the table lock only for resource failures.
        for name, prepare in tuple(self._pending.items()):
            try:
                prepare()
            except Exception as exc:
                if self.failed(exc) is _Origin.RETRY or _preparation_pressure(exc):
                    continue
                self._missing.add(name)
                if name == 'records':
                    logger.warning('Local origin inspection off until next start: %s', type(exc).__name__)
            del self._pending[name]

    @property
    def _ready(self):
        return not self._pending and 'records' not in self._missing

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
            found, by_path, errors = set(), {}, []
            result = _Origin.LOCAL
            try:
                for pid in psutil.pids():
                    if pid <= 0:
                        continue
                    try:
                        process = _process(pid)
                        path = os.path.normcase(process._proc.exe())
                        if path:
                            by_path.setdefault(path, []).append(process)
                    except psutil.NoSuchProcess:
                        continue
                    except Exception as exc:
                        if isinstance(exc, (psutil.AccessDenied, PermissionError)) and pid not in generation[0]:
                            continue
                        result = self.failed(exc)
                        if result is _Origin.RETRY:
                            break
                for path, processes in by_path.items():
                    try:
                        if binaries.matches(path):
                            found.update(processes)
                    except PermissionError:
                        continue
                    except Exception as exc:
                        errors.append(exc)
                if (problem := self._problems(errors)) and result is not _Origin.RETRY:
                    result = problem
            except Exception as exc:
                result = self.failed(exc)
            with self._lock:
                if generation is self._generation:
                    self._known.update(found - self._retired)
                    # Keep at most the retired lifetimes still presented by this generation.
                    if self._retired and result is _Origin.LOCAL:
                        self._retired = {p for p in self._retired if p in found or p.pid in generation[0]}
                    if result is _Origin.UNAVAILABLE and errors:
                        self._retry_at = time.monotonic() + _PATH_RETRY
                    self._scan_result = result
                    self._scanning = False
                    return

    def _publish(self, generation):
        hints, files = generation
        previous, old_files = self._generation or ({}, ())
        errors = []
        binaries = _Binaries(files, errors.append, expand_home='home' not in self._missing)
        if generation != self._generation:
            self._retired.clear()
        for pid, hint in hints.items():
            if self._retry_at is None and previous.get(pid) == hint and old_files == files:
                continue
            starts, _, tokens = hint
            try:
                process = _process(pid)
                if process in self._retired:
                    continue
                # On macOS _process already checked the same raw birth time
                # as process_start_token. Don't reopen the PID across exec.
                recorded = (bool(tokens) and process._ident[1] in tokens) or any(
                    abs(process.create_time() - started) <= _START_SLACK for started in starts
                )
                if recorded or binaries.matches(os.path.normcase(process._proc.exe())):
                    self._known.add(process)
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

    def _refresh(self, lost=()):
        with self._lock:
            if self._pending:
                self._prepare_parts()
                if self._pending:
                    return (), _Origin.RETRY
            if 'records' in self._missing:
                self.unavailable('prepare_failed')
                return (), _Origin.UNAVAILABLE
            if lost and (newly_lost := self._known.intersection(lost)):
                # Both workers can observe the same exit. Reconsider this lifetime only once.
                self._retired.update(newly_lost)
                self._known.difference_update(newly_lost)
                self._retry_at = 0.
            errors = []
            generation = _generation(errors, settings='settings' not in self._missing)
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
            if result is not _Origin.RETRY and (problem or self._retry_at is not None or self._missing):
                result = _Origin.UNAVAILABLE
            return tuple(self._known), result

    def start(self):
        if not self._ready:
            return

        def initial():
            try:
                self._refresh()
            except Exception as exc:
                self.failed(exc)

        try:
            threading.Thread(target=initial, daemon=True).start()
        except Exception as exc:
            self.failed(exc)

    def _inspect_candidates(self, candidates, client, server, result):
        lost = set()
        for process in candidates:
            try:
                if _process(process.pid) == process:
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
                            return _Origin.CONNECTOR, lost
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
            lost.add(process)
        return result, lost

    def local(self, sock, client, server) -> _Origin:
        candidates, result = self._refresh()
        if not candidates and result is _Origin.RETRY:
            return result
        if 'records' in self._missing:
            return _Origin.UNAVAILABLE
        raw_client, raw_server = client, server
        client, server = _endpoint(client), _endpoint(server)
        result, lost = self._inspect_candidates(candidates, client, server, result)
        if lost:
            refreshed, scan = self._refresh(lost)
            if result is _Origin.CONNECTOR:
                return result
            if result is _Origin.RETRY or scan is _Origin.RETRY:
                return _Origin.RETRY
            # Check newly published replacements now, without looping on repeated turnover.
            replacements = set(refreshed).difference(candidates)
            result, lost = self._inspect_candidates(replacements, client, server, None)
            if lost:
                _, scan = self._refresh(lost)
                if scan is _Origin.RETRY and result is not _Origin.CONNECTOR:
                    return _Origin.RETRY
            candidates = refreshed
        if result is _Origin.CONNECTOR:
            return result
        if result is None:
            self.unavailable('incomplete_scan')
            result = _Origin.UNAVAILABLE
        try:
            if sys.platform == 'win32' and 'socket' in self._missing:
                return result
            if not _connected(sock):
                return _Origin.RETRY
            # Established alone identifies a live peer only with an empty receive queue.
            if 'socket' in self._missing or not _unread(sock):
                return result
        except Exception as exc:
            problem = self.failed(exc, socket_read=True)
            if result is _Origin.RETRY or (sock is not None and sock.fileno() < 0):
                return _Origin.RETRY
            return problem
        if 'caller' in self._missing:
            return result
        try:
            pid = local_caller._at_the_other_end(raw_client, raw_server)
            if pid is None:
                self.unavailable('unidentified_peer')
                return _Origin.RETRY if result is _Origin.RETRY else _Origin.UNAVAILABLE
            if _process(pid) in candidates:
                return _Origin.CONNECTOR
            return result
        except (local_caller.CallerGone, psutil.NoSuchProcess):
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
            # Only the transport endpoints and this computer's interfaces count.
            # A different LAN client needs no slot in the origin worker pool.
            peer = _address(client[0])
            same_machine = peer.is_loopback or peer == _address(server[0])
            if not same_machine:
                same_machine = await asyncio.wait_for(asyncio.to_thread(_interface_has_address, peer), _LOOKUP_TIMEOUT)
            result = await self._run(client, server) if same_machine else _Origin.SEPARATE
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


def accepted_peer(scope, rows, port: int) -> bool:
    """Strict evidence for one specific process, not the local admission decision."""
    sock = scope['state'][_KEY].sock
    peer, listener = _endpoint(sock.getpeername()), _endpoint(sock.getsockname())
    return (listener[1] == port and scope.get('type') in ('http', 'websocket')
            and any(row.status == psutil.CONN_ESTABLISHED and row.raddr
                    and _endpoint(row.laddr) == peer and _endpoint(row.raddr) == listener for row in rows)
            and _connected(sock))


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


async def check(scope, *, challenge=False) -> bool:
    if not challenge and _probe(scope):
        return True
    return (await _inspect(scope)).permits


def hung_up(scope) -> bool:
    """Whether the other end of this connection has left, as our own side of it shows. What cannot be read is no."""
    sock = getattr(scope.get('state', {}).get(_KEY), 'sock', None)
    if sock is None:
        return False
    try:
        return not _connected(sock)
    except Exception as exc:
        return _socket_closed(exc)


def confirmed_local(scope) -> bool:
    """A positive observation for an optional local action, not a change to admission."""
    state = scope.get('state', {})
    connection = state.get(_KEY)
    return bool(connection and state.get(_RESULT) is _Origin.LOCAL and _connected(connection.sock))


def allowed(scope) -> bool:
    state = scope.get('state', {})
    connection = state.get(_KEY)
    if connection is None or _probe(scope):
        return True
    if _RESULT not in state:
        connection.table.unavailable('unprepared')
        return True
    return state[_RESULT].permits
