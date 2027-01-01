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
import unicodedata
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from config.atomic_io import write_atomic
from config.paths import get_config_path, get_vibe_remote_dir, physical_home
from config.v2_config import V2Config, config_recovery_refusal, valid_computer_use_absolute_path
from core.computer_desktop import _config_stamp

SELECT_FILE = "select_file"
SELECT_FILE_POLICY = "select-file-policy.json"
POLICY_LIFETIME_MS = 120_000
_policy_writer = threading.Lock()
logger = logging.getLogger(__name__)


def file_selection_supported() -> bool:
    return sys.platform == "darwin"


class FileSelectionRefused(Exception):
    """A path or policy denial whose code is safe to return to callers."""


class FileSelectionFolderError(ValueError):
    """A custom root failed the owner settings admission check."""


def _key(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def _credential_name(name: str) -> bool:
    return (
        name in {"credentials", "keychains", "login data", "local state", "logins.json", "key4.db", "secrets"}
        or name.startswith(("id_rsa", "id_ed25519", "credentials.", "secrets.", "passwords."))
        or name.endswith((".key", ".keychain", ".keychain-db", ".pem", ".p12", ".pfx", ".kdbx"))
    )


def selection_path_parts(value: Any) -> tuple[str, ...]:
    if not valid_computer_use_absolute_path(value):
        raise FileSelectionRefused("file_path_denied")
    parts = tuple(value[1:].split("/"))
    if any(_credential_name(_key(part)) for part in parts):
        raise FileSelectionRefused("file_path_denied")
    return parts


def _protected_roots(home: Path, config_path: Path) -> tuple[Path, ...]:
    return (
        *(home / name for name in (".ssh", ".avibe", ".vibe_remote", "Library")),
        get_vibe_remote_dir(), config_path.parent,
        *(Path(path) for path in (
            "/Applications", "/System", "/Library", "/private/etc", "/private/var/db",
            "/usr", "/bin", "/sbin", "/dev",
        )),
    )


def _is_protected(parts: tuple[str, ...], denied: tuple[Path, ...]) -> bool:
    candidate = tuple(map(_key, parts))
    for root in denied:
        prefix = tuple(map(_key, root.parts[1:]))
        if candidate[:len(prefix)] == prefix:
            return True
    return False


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
        ("acl_get_fd_np", ptr, [ctypes.c_int, ctypes.c_int]),
        ("acl_get_entry", ctypes.c_int, [ptr, ctypes.c_int, ctypes.POINTER(ptr)]),
        ("acl_get_tag_type", ctypes.c_int, [ptr, ctypes.POINTER(ctypes.c_int)]),
        ("acl_get_permset_mask_np", ctypes.c_int, [ptr, ctypes.POINTER(ctypes.c_uint64)]),
        ("acl_free", ctypes.c_int, [ptr]),
    )
    for name, result, arguments in signatures:
        function = getattr(libc, name)
        function.restype = result
        function.argtypes = arguments
    return libc


def _darwin_acl_allows_write(libc: ctypes.CDLL, fd: int) -> bool:
    acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        return ctypes.get_errno() not in {errno.ENOENT, getattr(errno, "ENOATTR", 93)}
    try:
        entry = ctypes.c_void_p()
        index = 0  # ACL_FIRST_ENTRY
        while True:
            if libc.acl_get_entry(acl, index, ctypes.byref(entry)) != 0:
                return ctypes.get_errno() != errno.EINVAL  # no more entries
            index = -1  # ACL_NEXT_ENTRY
            tag, permissions = ctypes.c_int(), ctypes.c_uint64()
            if (
                libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0
                or libc.acl_get_permset_mask_np(entry, ctypes.byref(permissions)) != 0
            ):
                return True
            # Allow ACEs for mutation make ownership ambiguous. Built-in deny
            # ACEs such as Downloads' everyone-deny-delete remain supported.
            write_permissions = sum(1 << bit for bit in (2, 4, 5, 6, 8, 10, 12, 13))
            if tag.value == 1 and permissions.value & write_permissions:
                return True
    finally:
        libc.acl_free(acl)


def _check_darwin_entry(fd: int) -> None:
    libc = _darwin_libc()
    mount = _DarwinStatFS()
    if libc.fstatfs64(fd, ctypes.byref(mount)) != 0 or not mount.flags & 0x1000 or mount.flags & 0x200000:
        raise FileSelectionRefused("file_path_denied")
    if _darwin_acl_allows_write(libc, fd):
        raise FileSelectionRefused("file_path_denied")
    finder_info = (ctypes.c_ubyte * 32)()
    size = libc.fgetxattr(fd, b"com.apple.FinderInfo", finder_info, len(finder_info), 0, 0)
    if size < 0 and ctypes.get_errno() in {getattr(errno, "ENOATTR", 93), errno.ENOTSUP}:
        return
    # Finder flags at offset 8: isAlias (0x8000) and isInvisible (0x4000).
    if size != len(finder_info) or finder_info[8] & 0xC0 or bytes(finder_info[:4]) == b"alis":
        raise FileSelectionRefused("file_path_denied")


def _verify_entry(fd: int, *, directory: bool) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
        or info.st_uid not in {0, os.geteuid()}
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        or getattr(info, "st_flags", 0) & 0x8000  # UF_HIDDEN
    ):
        raise FileSelectionRefused("file_path_denied")
    if sys.platform == "darwin":
        _check_darwin_entry(fd)
    return info


@dataclass(frozen=True)
class FileSelectionPolicy:
    configuration_path: Path
    stamp: list[int]
    roots: dict[str, Path]
    denied: tuple[Path, ...]

    @classmethod
    def load(cls) -> FileSelectionPolicy:
        try:
            path = get_config_path().absolute()
            if not stat.S_ISREG(path.lstat().st_mode):
                raise FileSelectionRefused("file_policy_unavailable")
            stamp = _config_stamp(path)
            config = V2Config.load(path, recover=False)
            if config_recovery_refusal(config, "ui", "runtime") or stamp != _config_stamp(path):
                raise FileSelectionRefused("file_policy_unavailable")
            home = physical_home(Path.home())
            roots = {}
            for folder in config.runtime.computer_use_file_folders:
                if folder.startswith("/"):
                    root_id = "custom:" + hashlib.sha256(folder.encode("utf-8")).hexdigest()
                    roots[root_id] = Path(folder)
                else:
                    roots[folder] = home / folder
            return cls(path, stamp, roots, _protected_roots(home, path))
        except (OSError, ValueError) as exc:
            raise FileSelectionRefused("file_policy_unavailable") from exc

    def root_for(self, parts: tuple[str, ...]) -> str:
        if _is_protected(parts, self.denied):
            raise FileSelectionRefused("file_path_denied")
        for name, root in sorted(self.roots.items(), key=lambda item: len(item[1].parts), reverse=True):
            prefix = root.parts[1:]
            if parts[:len(prefix)] == prefix and len(parts) > len(prefix):
                return name
        raise FileSelectionRefused("file_path_denied")


def validate_added_folders(folders: list[str], config_path: Path) -> None:
    """Check custom roots before saving owner consent. Missing presets are harmless."""
    denied = _protected_roots(physical_home(Path.home()), config_path.absolute())
    for folder in folders:
        if not folder.startswith("/"):
            continue
        try:
            parts = selection_path_parts(folder)
            if _is_protected(parts, denied):
                raise FileSelectionRefused("file_path_denied")
            with _open_directory_tree(parts):
                pass
        except (OSError, FileSelectionRefused) as exc:
            raise FileSelectionFolderError("Computer Use needs a safe local directory") from exc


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
            # Identifiable browser profile roots remain protected even when
            # stored under an otherwise allowed folder.
            for marker in ("Local State", "Secure Preferences", "prefs.js"):
                try:
                    os.stat(marker, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise FileSelectionRefused("file_path_denied")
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
        raise FileSelectionRefused("file_path_denied") from exc


def picker_proof(evidence: Mapping[str, Any]) -> dict[str, int] | None:
    picker = evidence.get("file_picker")
    identity = evidence.get("identity")
    limits = {"sheet_id": 2**32 - 1, "host_pid": 2**31 - 1, "host_window_id": 2**32 - 1, "space_id": 2**64 - 1}
    if (
        evidence.get("kind") != "app_dialog"
        or not isinstance(picker, dict)
        or set(picker) != limits.keys()
        or not all(type(picker[key]) is int and 0 < picker[key] <= limit for key, limit in limits.items())
        or not isinstance(identity, Mapping)
        or identity.get("window_id") != picker["sheet_id"]
        or identity.get("space_id") != picker["space_id"]
    ):
        return None
    return {key: picker[key] for key in limits}


@dataclass
class FileSelection:
    """One Controller-owned attempt and the native policy revision it can revoke."""

    session: str
    turn_id: str | None
    ensure_live: Callable[[], bool]
    script_token: str | None = None
    root_id: str | None = None
    generation: int | None = None
    _revoked: threading.Event = field(default_factory=threading.Event, init=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False)
    _cleanup: asyncio.Task[None] | None = field(default=None, init=False)
    _target: Path | None = field(default=None, init=False)
    _revision: str | None = field(default=None, init=False)

    def bind_loop(self) -> None:
        self._loop = asyncio.get_running_loop()

    def live(self) -> bool:
        return not self._revoked.is_set() and self.ensure_live()

    def publish(self, state_path: Path, policy: FileSelectionPolicy, driver_session: str) -> str:
        """Worker only. Flush the new policy and recheck it before making it visible."""
        def check() -> None:
            if self._revoked.is_set():
                raise FileSelectionRefused("file_selection_interrupted")
            if _config_stamp(policy.configuration_path) != policy.stamp:
                raise FileSelectionRefused("file_policy_unavailable")

        with _policy_writer:
            try:
                check()
                revision = secrets.token_urlsafe(32)
                target = state_path.with_name(SELECT_FILE_POLICY)
                self._target, self._revision = target, revision
                write_atomic(target, json.dumps({
                    "version": 1,
                    "configuration_path": str(policy.configuration_path),
                    "configuration_stamp": policy.stamp,
                    "revision": revision,
                    "session": driver_session,
                    "expires_at_unix_ms": time.time_ns() // 1_000_000 + POLICY_LIFETIME_MS,
                    "allowed_roots": [str(root) for root in policy.roots.values()],
                    "denied_roots": [str(root) for root in policy.denied],
                }, separators=(",", ":")), before_replace=check)
                return revision
            except OSError as exc:
                raise FileSelectionRefused("file_policy_unavailable") from exc

    def revoke(self) -> None:
        """Invalidate immediately without waiting for storage or the writer lock."""
        self._revoked.set()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._schedule_cleanup)

    def _schedule_cleanup(self) -> asyncio.Task[None]:
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(asyncio.to_thread(self._remove_policy))
        return self._cleanup

    async def settle_policy(self) -> None:
        self._revoked.set()
        await asyncio.shield(self._schedule_cleanup())

    def _remove_policy(self) -> None:
        with _policy_writer:
            if self._target is None:
                return
            try:
                current = json.loads(self._target.read_text(encoding="utf-8"))
                if isinstance(current, dict) and current.get("revision") == self._revision:
                    self._target.unlink()
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                logger.warning("Computer Use could not revoke a file selection policy")
                return
            self._target = None


def safe_result_label(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", value) else fallback


class FileSelectionAudit:
    def __init__(self, state_path: Path) -> None:
        self.path = state_path.with_name("select-file-audit.jsonl")

    @contextmanager
    def open(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1
            ):
                raise OSError("invalid file selection audit destination")
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def record(fd: int, operation: FileSelection, arguments: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        payload = result.get("structuredContent") or {}
        params = payload.get("params") or {}
        path = arguments.get("path")
        row = {
            "time_unix_ms": time.time_ns() // 1_000_000,
            "session": operation.session,
            "turn": operation.turn_id,
            "pid": arguments.get("pid") if type(arguments.get("pid")) is int else None,
            "window_id": arguments.get("window_id") if type(arguments.get("window_id")) is int else None,
            "root": operation.root_id,
            "path_sha256": hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest() if isinstance(path, str) else None,
            "outcome": safe_result_label(payload.get("code") or payload.get("status"), "unknown"),
            "stage": safe_result_label(
                params.get("stage") or payload.get("stage"),
                "handoff" if payload.get("committed") is True else "admission",
            ),
            "committed": params.get("committed", payload.get("committed")),
            "panel_closed": params.get("panel_closed", payload.get("panel_closed")),
        }
        os.write(fd, (json.dumps(row, separators=(",", ":")) + "\n").encode())
