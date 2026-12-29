"""Connection-scoped local origin for the UI listener."""
from __future__ import annotations

import asyncio
from collections import Counter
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

logger = logging.getLogger(__name__)
_KEY = 'avibe_local_origin'


def _endpoint(pair):
    ip = ipaddress.ip_address(pair[0])
    return getattr(ip, 'ipv4_mapped', None) or ip, pair[1]


def _connected(sock) -> bool:
    if sock.fileno() < 0:
        return False
    if sys.platform == 'darwin':
        option = getattr(socket, 'TCP_CONNECTION_INFO', 262)
        return sock.getsockopt(socket.IPPROTO_TCP, option, 256)[0] == 4
    if sys.platform == 'linux':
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
        if result == 0 and size.value >= 4:
            return int.from_bytes(data[:4], 'little') == 4
    raise OSError('TCP state unavailable')


def _generation(unavailable):
    from vibe import remote_access

    try:
        state = json.loads(remote_access._state_path().read_bytes())
        if not isinstance(state, dict):
            raise ValueError
    except FileNotFoundError:
        state = {}
    except Exception as exc:
        unavailable(type(exc).__name__)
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
        except Exception as exc:
            unavailable(type(exc).__name__)
    for record in (state, state.get('active'), state.get('candidate'), state.get('draining')):
        if not isinstance(record, dict):
            continue
        pid = record.get('pid')
        if type(pid) is int and pid > 0:
            _, stamp = hints.get(pid, (None, None))
            hints[pid] = (record.get('started_at'), stamp)
    try:
        configured = V2Config.read_network(recover=False).remote_access.vibe_cloud.cloudflared_path
    except Exception as exc:
        unavailable(type(exc).__name__)
        configured = None
    return hints, (state.get('binary_path'), configured)


def _canonical(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


class _Binaries:
    def __init__(self, files, unavailable):
        from vibe import remote_access

        self.runtime = _canonical(paths.get_runtime_dir() / 'cloudflared') + os.sep
        self.files = {_canonical(remote_access._legacy_cloudflared_path())}
        for path in files:
            if path:
                try:
                    self.files.add(_canonical(path))
                except Exception as exc:
                    unavailable(type(exc).__name__)

    def matches(self, process) -> bool:
        # Only the OS path. Process.exe() also guesses from the command line.
        path = os.path.normcase(process._proc.exe())
        return path in self.files or path.startswith(self.runtime)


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
        self._ready = False

    def unavailable(self, reason):
        now = time.monotonic()
        with self._log_lock:
            self._counts[reason] += 1
            if reason in self._reported and now - self._reported[reason] < 60:
                return
            self._reported[reason] = now
            count = self._counts[reason]
        logger.warning('Local origin inspection unavailable reason=%s count=%d', reason, count)

    def _scan(self):
        while True:
            with self._lock:
                generation = self._generation
                binaries = self._binaries
            found = set()
            complete = True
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
                        complete = False
                        self.unavailable(type(exc).__name__)
            except Exception as exc:
                complete = False
                self.unavailable(type(exc).__name__)
            with self._lock:
                self._known.update(found)
                if generation is self._generation:
                    self._ready = complete
                    self._scanning = False
                    return

    def _publish(self, generation):
        hints, files = generation
        previous, old_files = self._generation or ({}, ())
        binaries = _Binaries(files, self.unavailable)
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
                self.unavailable(type(exc).__name__)
        self._ready = False
        self._binaries = binaries
        self._generation = generation
        if not self._scanning:
            threading.Thread(target=self._scan, daemon=True).start()
            self._scanning = True

    def _refresh(self):
        with self._lock:
            try:
                generation = _generation(self.unavailable)
                if generation != self._generation:
                    self._publish(generation)
            except Exception as exc:
                self.unavailable(type(exc).__name__)
            return tuple(self._known), self._ready

    def start(self):
        try:
            threading.Thread(target=self._refresh, daemon=True).start()
        except Exception as exc:
            self.unavailable(type(exc).__name__)

    def local(self, sock, client, server) -> bool:
        candidates, ready = self._refresh()
        try:
            client, server = _endpoint(client), _endpoint(server)
        except Exception as exc:
            self.unavailable(type(exc).__name__)
            return True
        for pid, created in candidates:
            try:
                process = psutil.Process(pid)
                if process.create_time() == created:
                    rows = process.net_connections(kind='tcp')
                    if any(row.raddr and _endpoint(row.laddr) == client and _endpoint(row.raddr) == server
                           for row in rows) and process.is_running():
                        return False
                    continue
            except psutil.NoSuchProcess:
                pass
            except Exception as exc:
                self.unavailable(type(exc).__name__)
                continue
            with self._lock:
                self._known.discard((pid, created))
        if not ready:
            self.unavailable('incomplete_scan')
        try:
            return _connected(sock)
        except Exception as exc:
            if sock is not None and sock.fileno() < 0:
                return False
            self.unavailable('socket_' + type(exc).__name__)
            return True


class _Connection:
    def __init__(self, table, sock):
        self.table = table
        self.sock = sock
        self.lookup = None
        self.local = True

    async def inspect(self, client, server):
        try:
            self.local = await asyncio.to_thread(self.table.local, self.sock, client, server)
        except Exception as exc:
            self.table.unavailable(type(exc).__name__)
        return self.local


def install(config) -> None:
    """Attach to Uvicorn's per-transport state, shared through HTTP reuse and upgrades."""
    table = _Connectors()

    class UIProtocol(config.http_protocol_class):
        def connection_made(self, transport):
            super().connection_made(transport)
            self.app_state = {**self.app_state, _KEY: _Connection(table, transport.get_extra_info('socket'))}

    config.http_protocol_class = UIProtocol
    table.start()


async def check(scope) -> bool:
    connection = scope.get('state', {}).get(_KEY)
    if connection is None:
        return True
    if connection.lookup is None:
        connection.lookup = asyncio.create_task(connection.inspect(scope.get('client'), scope.get('server')))
    return await asyncio.shield(connection.lookup)


def allowed(scope) -> bool:
    connection = scope.get('state', {}).get(_KEY)
    return connection is None or connection.local
