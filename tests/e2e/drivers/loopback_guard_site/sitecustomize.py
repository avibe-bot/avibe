"""Runtime loopback-only egress guard for isolated browser main-flow smoke processes.

Loaded automatically via PYTHONPATH when ``AVIBE_LOOPBACK_GUARD_LOG`` is set.
Every AF_INET/AF_INET6 outbound connection to a non-loopback address is
recorded to the audit log and rejected immediately with ``PermissionError``.
AF_UNIX sockets (such as ``dispatch.sock``) are unaffected.

This module runs before Avibe imports, so it uses Python stdlib only.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import time


_LOG_ENV = "AVIBE_LOOPBACK_GUARD_LOG"
_TAG_ENV = "AVIBE_LOOPBACK_GUARD_TAG"
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain"})


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return True
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    if cleaned in _LOOPBACK_NAMES or cleaned.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _record_violation(log_path: str, *, host: str, port: int | None, family: int, api: str) -> None:
    entry = {
        "ts": round(time.time(), 3),
        "pid": os.getpid(),
        "tag": os.environ.get(_TAG_ENV, ""),
        "api": api,
        "family": family,
        "host": host,
        "port": port,
    }
    payload = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
    except OSError:
        pass


def _check_address(log_path: str, family: int, address: object, api: str) -> None:
    if family not in (socket.AF_INET, socket.AF_INET6):
        return
    if not isinstance(address, tuple) or not address:
        return
    raw_host = address[0]
    port = address[1] if len(address) > 1 and isinstance(address[1], int) else None
    if _is_loopback_host(raw_host):
        return
    host_str = str(raw_host)
    _record_violation(log_path, host=host_str, port=port, family=int(family), api=api)
    raise PermissionError(f"non-loopback egress blocked by smoke guard: {host_str}:{port}")


def _install_guard() -> None:
    log_path = os.environ.get(_LOG_ENV, "").strip()
    if not log_path:
        return

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection
    orig_getaddrinfo = socket.getaddrinfo
    local_hostname = socket.gethostname().strip().lower().rstrip(".")

    def guarded_connect(self: socket.socket, address: object):
        _check_address(log_path, self.family, address, "socket.connect")
        return orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: object) -> int:
        _check_address(log_path, self.family, address, "socket.connect_ex")
        return orig_connect_ex(self, address)

    def guarded_create_connection(address, *args, **kwargs):
        if isinstance(address, tuple) and address:
            host = address[0]
            port = address[1] if len(address) > 1 and isinstance(address[1], int) else None
            if not _is_loopback_host(host):
                _record_violation(log_path, host=str(host), port=port, family=int(socket.AF_UNSPEC), api="socket.create_connection")
                raise PermissionError(f"non-loopback egress blocked by smoke guard: {host}:{port}")
        return orig_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host is not None and not (flags & socket.AI_PASSIVE):
            host_str = host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else str(host)
            cleaned = host_str.strip().lower().rstrip(".")
            if cleaned and not _is_loopback_host(cleaned) and not (port is None and cleaned == local_hostname):
                parsed_port = int(port) if isinstance(port, int) else None
                _record_violation(log_path, host=host_str, port=parsed_port, family=int(family), api="socket.getaddrinfo")
                raise PermissionError(f"non-loopback DNS lookup blocked by smoke guard: {host_str}:{port}")
        return orig_getaddrinfo(host, port, family, type, proto, flags)

    socket.socket.connect = guarded_connect  # type: ignore[assignment]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[assignment]
    socket.create_connection = guarded_create_connection  # type: ignore[assignment]
    socket.getaddrinfo = guarded_getaddrinfo  # type: ignore[assignment]


_install_guard()

# Also preserve the existing controller native-CLI process scoping if requested.
if os.environ.get("AVIBE_SCOPE_NATIVE_INVENTORY") == "1":
    try:
        import psutil

        _harness = os.getppid()
        _process_iter = psutil.process_iter

        def _scoped_process_iter(*args, **kwargs):
            processes = _process_iter(*args, **kwargs)
            if sys._getframe(1).f_globals.get("__name__") != "core.backend_restart":
                return processes
            owned = {child.pid for child in psutil.Process(_harness).children(recursive=True)}
            return (proc for proc in processes if proc.pid in owned)

        _scoped_process_iter.cache_clear = _process_iter.cache_clear  # type: ignore[attr-defined]
        psutil.process_iter = _scoped_process_iter  # type: ignore[assignment]
    except Exception:
        pass
