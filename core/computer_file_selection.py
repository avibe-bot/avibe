"""Controller-private path and policy for selecting one regular local file."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Executor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

from config.atomic_io import write_atomic
from vibe.logging_config import APPLICATION_LOG_BACKUP_COUNT, APPLICATION_LOG_MAX_BYTES
from vibe.service_logging import ServiceFileHandler

SELECT_FILE = "select_file"
SELECT_FILE_POLICY = "select-file-policy.json"
POLICY_LIFETIME_MS = 120_000
_policy_writer = threading.Lock()
_audit_writer = threading.Lock()
logger = logging.getLogger(__name__)
_IOResult = TypeVar("_IOResult")


def file_selection_supported() -> bool:
    return sys.platform == "darwin"


class FileSelectionRefused(Exception):
    """A path or policy denial whose code is safe to return to callers."""


def selection_path_parts(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise FileSelectionRefused("file_path_denied")
    parts = tuple(value[1:].split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise FileSelectionRefused("file_path_denied")
    return parts


class _DarwinStatFS(ctypes.Structure):
    # POSIX fstatvfs omits MNT_LOCAL. Darwin's fstatfs returns it for this FD.
    _fields_ = [
        ("block_size", ctypes.c_uint32), ("io_size", ctypes.c_int32),
        ("counts", ctypes.c_uint64 * 5), ("fsid", ctypes.c_int32 * 2),
        ("owner", ctypes.c_uint32), ("kind", ctypes.c_uint32), ("flags", ctypes.c_uint32),
        ("subtype", ctypes.c_uint32), ("name", ctypes.c_char * 16),
        ("mount", ctypes.c_char * 1024), ("source", ctypes.c_char * 1024),
        ("extensions", ctypes.c_uint32 * 8),
    ]


@lru_cache(maxsize=1)
def _darwin_libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    ptr = ctypes.c_void_p
    signatures = (
        ("fstatfs64", ctypes.c_int, [ctypes.c_int, ctypes.POINTER(_DarwinStatFS)]),
        ("fgetxattr", ctypes.c_ssize_t, [ctypes.c_int, ctypes.c_char_p, ptr, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]),
    )
    for name, result, arguments in signatures:
        function = getattr(libc, name)
        function.restype = result
        function.argtypes = arguments
    return libc


def _check_darwin_entry(fd: int, *, directory: bool) -> None:
    libc = _darwin_libc()
    mount = _DarwinStatFS()
    if libc.fstatfs64(fd, ctypes.byref(mount)) != 0 or not mount.flags & 0x1000:  # MNT_LOCAL
        raise FileSelectionRefused("file_path_denied")
    if directory:
        return
    finder_info = (ctypes.c_ubyte * 32)()
    size = libc.fgetxattr(fd, b"com.apple.FinderInfo", finder_info, len(finder_info), 0, 0)
    if size < 0 and ctypes.get_errno() in {getattr(errno, "ENOATTR", 93), errno.ENOTSUP}:
        return
    # Finder aliases can make AppKit select a different inode.
    if size != len(finder_info) or finder_info[8] & 0x80 or bytes(finder_info[:4]) == b"alis":
        raise FileSelectionRefused("file_path_denied")


def _verify_entry(fd: int, *, directory: bool) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise FileSelectionRefused("file_path_denied")
    if sys.platform == "darwin":
        _check_darwin_entry(fd, directory=directory)
    return info


@contextmanager
def _open_directory_tree(parts: tuple[str, ...]):
    with ExitStack() as directories:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_DIRECTORY
        parent = os.open("/", flags)
        directories.callback(os.close, parent)
        _verify_entry(parent, directory=True)
        for part in parts:
            parent = os.open(part, flags, dir_fd=parent)
            directories.callback(os.close, parent)
            _verify_entry(parent, directory=True)
        yield parent


@contextmanager
def open_selection(parts: tuple[str, ...]):
    """Keep the file and its ancestors open across the native transaction."""
    try:
        with _open_directory_tree(parts[:-1]) as parent:
            name = parts[-1]
            if not stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise FileSelectionRefused("file_path_denied")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                info = _verify_entry(fd, directory=False)
                yield {"device": str(info.st_dev), "inode": str(info.st_ino)}
            finally:
                os.close(fd)
    except OSError as exc:
        code = "file_path_permission_denied" if exc.errno in {errno.EACCES, errno.EPERM} else "file_path_denied"
        raise FileSelectionRefused(code) from exc


def picker_fields(picker: Any) -> dict[str, int] | None:
    limits = {"sheet_id": 2**32 - 1, "host_pid": 2**31 - 1, "host_window_id": 2**32 - 1, "space_id": 2**64 - 1}
    if (
        not isinstance(picker, dict)
        or set(picker) != limits.keys()
        or not all(type(picker[key]) is int and 0 < picker[key] <= limit for key, limit in limits.items())
    ):
        return None
    return {key: picker[key] for key in limits}


def picker_proof(evidence: Mapping[str, Any]) -> dict[str, int] | None:
    picker = picker_fields(evidence.get("file_picker"))
    identity = evidence.get("identity")
    if (
        evidence.get("kind") != "app_dialog"
        or picker is None
        or not isinstance(identity, Mapping)
        or identity.get("window_id") != picker["sheet_id"]
        or identity.get("space_id") != picker["space_id"]
    ):
        return None
    return picker


@dataclass
class FileSelection:
    """One Controller-owned attempt and the native policy revision it can revoke."""

    session: str
    turn_id: str | None
    ensure_live: Callable[[], bool]
    script_token: str | None = None
    generation: int | None = None
    _revoked: threading.Event = field(default_factory=threading.Event, init=False)
    _stopped: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False)
    _executor: Executor | None = field(default=None, init=False)
    _workers: set[asyncio.Future[Any]] = field(default_factory=set, init=False)
    _publishing: bool = field(default=False, init=False)
    _cleanup: asyncio.Future[bool] | None = field(default=None, init=False)
    _target: Path | None = field(default=None, init=False)
    _revision: str | None = field(default=None, init=False)

    def bind_loop(self, executor: Executor | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        self._executor = executor

    def track_io(self, worker: asyncio.Future[_IOResult]) -> asyncio.Future[_IOResult]:
        self._workers.add(worker)
        worker.add_done_callback(self._workers.discard)
        return worker

    def run_io(self, run: Callable[[], _IOResult]) -> asyncio.Future[_IOResult]:
        return self.track_io(asyncio.get_running_loop().run_in_executor(self._executor, run))

    def io_pending(self) -> bool:
        return any(not worker.done() for worker in self._workers)

    async def drain_io(self) -> None:
        while workers := tuple(worker for worker in self._workers if not worker.done()):
            await asyncio.wait(workers)

    def live(self) -> bool:
        return not self._revoked.is_set() and self.ensure_live()

    def require_not_revoked(self) -> None:
        """Worker-safe half of the admission check."""
        if self._revoked.is_set():
            raise FileSelectionRefused("file_selection_interrupted")

    async def wait_stopped(self) -> None:
        await self._stopped.wait()

    def begin_publication(self) -> None:
        self._publishing = True

    def publish(
        self, state_path: Path, target: Mapping[str, Any], picker: dict[str, int], identity: dict[str, str],
    ) -> str:
        """Worker only. Flush the exact lease, rechecking Stop before publication."""
        with _policy_writer:
            try:
                self.require_not_revoked()
                revision = secrets.token_urlsafe(32)
                path = state_path.with_name(SELECT_FILE_POLICY)
                self._target, self._revision = path, revision
                write_atomic(path, json.dumps({
                    "version": 1,
                    "revision": revision,
                    "session": target["session"],
                    "expires_at_unix_ms": time.time_ns() // 1_000_000 + POLICY_LIFETIME_MS,
                    "pid": target["pid"],
                    "window_id": target["window_id"],
                    "picker": picker,
                    "file_identity": identity,
                }, separators=(",", ":")), before_replace=self.require_not_revoked)
                return revision
            except OSError as exc:
                raise FileSelectionRefused("file_policy_unavailable") from exc

    def revoke(self) -> None:
        """Invalidate immediately without waiting for storage or the writer lock."""
        self._revoked.set()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._on_stop)

    def _on_stop(self) -> None:
        self._stopped.set()
        if self._publishing and self._cleanup is None:
            self._schedule_cleanup()

    def _schedule_cleanup(self) -> asyncio.Future[bool]:
        if self._cleanup is None or (self._cleanup.done() and not self._cleanup.result()):
            self._cleanup = self.run_io(self._remove_policy)
        return self._cleanup

    def retire_policy(self) -> asyncio.Future[bool]:
        """Queue removal before any subsequent file-close or audit work."""
        self._revoked.set()
        return self._schedule_cleanup()

    async def settle_policy(self) -> bool:
        return await asyncio.shield(self.retire_policy())

    def _remove_policy(self) -> bool:
        with _policy_writer:
            if self._target is None:
                return True
            try:
                fd = os.open(self._target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                        return False
                    current = json.loads(handle.read(4097))
                if not isinstance(current, dict) or not isinstance(current.get("revision"), str):
                    return False
                if current["revision"] == self._revision:
                    self._target.unlink()
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                logger.warning("Computer Use could not revoke a file selection policy")
                return False
            self._target = None
            return True


def safe_result_label(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", value) else fallback


class _PrivateAuditHandler(ServiceFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1
            ):
                raise OSError("invalid file selection audit destination")
            return os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise


class FileSelectionAudit:
    def __init__(self, state_path: Path) -> None:
        self.path = state_path.with_name("select-file-audit.jsonl")

    def _handler(self) -> ServiceFileHandler:
        return _PrivateAuditHandler(
            self.path, encoding="utf-8", maxBytes=APPLICATION_LOG_MAX_BYTES, backupCount=APPLICATION_LOG_BACKUP_COUNT,
        )

    def check_available(self) -> None:
        with _audit_writer:
            self._handler().close()

    def record(self, operation: FileSelection, arguments: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        payload = result.get("structuredContent") or {}
        params = payload.get("params") or {}
        path = arguments.get("path")
        row = {
            "time_unix_ms": time.time_ns() // 1_000_000,
            "session": operation.session,
            "turn": operation.turn_id,
            "pid": arguments.get("pid") if type(arguments.get("pid")) is int else None,
            "window_id": arguments.get("window_id") if type(arguments.get("window_id")) is int else None,
            "path_sha256": hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest() if isinstance(path, str) else None,
            "outcome": safe_result_label(payload.get("code") or payload.get("status"), "unknown"),
            "stage": safe_result_label(
                params.get("stage") or payload.get("stage"),
                "handoff" if payload.get("committed") is True else "admission",
            ),
            "committed": params.get("committed", payload.get("committed")),
            "panel_closed": params.get("panel_closed", payload.get("panel_closed")),
        }
        with _audit_writer:
            handler = self._handler()
            try:
                handler.handle(logging.LogRecord(
                    __name__, logging.INFO, "", 0, json.dumps(row, separators=(",", ":")), (), None,
                ))
            finally:
                handler.close()
