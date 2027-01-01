"""Shared Runtime contract for the desktop-owned Computer Use daemon.

The desktop shell is the only process allowed to start the Cua daemon and the
only writer of ``computer-use.json``. Runtime processes use this module to:

* derive the effective user-facing status,
* derive the status consumed by the Workbench and the Controller-owned CLI, and
* keep the daemon state contract independent from backend launch configuration.

Computer Use requests enter through ``vibe computer`` and the Controller's
internal IPC. Backend processes do not receive a Computer Use MCP server.

The state directory intentionally does not use ``AVIBE_HOME``. It belongs to
the operating-system desktop application and must be shared by every Runtime
that the shell can adopt.
"""

from __future__ import annotations

import contextlib
import ctypes
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import platform as platform_module
import socket
import stat
import sys
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

COMPUTER_USE_SCHEMA_VERSION = 1
# Advertised by this Runtime: it approves the current shipped policy/snapshot
# pair. A Desktop shell selects that pair only on this exact marker.
COMPUTER_USE_TOOL_PROFILE = "session-display-v1"
COMPUTER_USE_DESKTOP_PROFILE = "mac-desktop-control-v2"
COMPUTER_USE_FILE_PICKER_PROFILE = "mac-file-picker-v1"
COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256 = "8defec3b083a88d626ca322989cee6d9e762967a376cc4a4bbf195eae144b3fd"
COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256 = "45fa1c254091cfd36177949461292457e20e10b67bd4606b810c979093c27fe8"
_DESKTOP_CONTROL_V1_SNAPSHOT_SHA256 = (
    "ea6792faad8df794862b89393f62608912cced1f39a3aa851432106cd8f352f6"
)
COMPUTER_USE_WINDOWS_DESKTOP_PROFILE = "win-desktop-control-v1"
COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256 = "692c31dc71f6763b88085f4f7ffbc94d10f729ce21874536732f455d8bbb53de"
# Frozen snapshot digests each released profile marker names. A Desktop shell
# writes exactly these bytes to a Runtime that advertises the marker, so the
# current snapshot may change only together with a new marker.
COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS: Mapping[str, Mapping[str, str]] = {
    COMPUTER_USE_WINDOWS_DESKTOP_PROFILE: {"windows": COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256},
    COMPUTER_USE_DESKTOP_PROFILE: {"macos": COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256},
    COMPUTER_USE_FILE_PICKER_PROFILE: {"macos": COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256},
    "mac-desktop-control-v1": {"macos": _DESKTOP_CONTROL_V1_SNAPSHOT_SHA256},
    "session-display-v1": {
        "macos": "e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4",
        "windows": "06d543552434ea8791790aca4cdacc4e9d6d63af976621006c4d8ea6a242c6d7",
    },
}
# Windows Preview's single availability/rollback guard. Setting this to zero
# disables admission, JS and Settings without changing macOS or saved opt-in.
COMPUTER_USE_WINDOWS_SCHEMA_VERSION = 1
COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256 = (
    "06d543552434ea8791790aca4cdacc4e9d6d63af976621006c4d8ea6a242c6d7"
)
_WINDOWS_RELEASED_29_SHA256 = "73bfd2054d93bbc57e8ee3a6bb99d5ddda0e25cc08a1d0713c5902eb599e9d15"
COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256 = frozenset(
    {
        COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256,
        COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256,
        _WINDOWS_RELEASED_29_SHA256,
        # Released Windows 29-tool snapshot with identical driver/tool surface.
        "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad",
    }
)
COMPUTER_USE_STATE_DIR_ENV = "AVIBE_COMPUTER_USE_STATE_DIR"
COMPUTER_USE_STATE_FILE = "computer-use.json"
COMPUTER_USE_LOCK_FILE = "computer-use.lock"
COMPUTER_USE_TOOL_SNAPSHOT_SHA256 = (
    "e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4"
)

# Released 29-tool surface, also used by Windows. Never widen this tuple when
# adding a macOS-only tool: historical snapshot digests keep their exact sets.
COMPUTER_USE_TOOL_NAMES = (
    "list_apps",
    "list_windows",
    "get_window_state",
    "verify_state",
    "get_accessibility_tree",
    "get_screen_size",
    "get_desktop_state",
    "get_cursor_position",
    "zoom",
    "launch_app",
    "kill_app",
    "bring_to_front",
    "set_window_frame",
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll",
    "type_text",
    "press_key",
    "hotkey",
    "set_value",
    "clipboard_read",
    "clipboard_write",
    "start_session",
    "end_session",
    "get_session",
    "list_sessions",
    "health_report",
)
COMPUTER_USE_MACOS_TOOL_NAMES = (*COMPUTER_USE_TOOL_NAMES, "invoke_menu")
# Session-owned overlay theme and capture-policy read, added on both platforms
# by the session-display-v1 profile. They deliver no input. Whether the
# overlay cursor is shown stays with the person: `set_agent_cursor_enabled`
# is deliberately not in an Agent-callable pair.
COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES = (
    "set_agent_cursor_theme",
    "get_session_state",
)
# Driver tools an Agent must never call through Avibe, whatever pair it is in.
COMPUTER_USE_AGENT_FORBIDDEN_TOOLS = frozenset({"set_agent_cursor_enabled", "select_file"})

# Each approved snapshot digest and its exact tool set. A newer Runtime adopted
# by an older desktop keeps its original surface, without menu invocation or
# (for the oldest snapshot) window activation.
COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS: Mapping[str, frozenset[str]] = {
    COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256: frozenset((
        *COMPUTER_USE_MACOS_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
        "get_avibe_desktop_state", "avibe_desktop_input", "select_file",
    )),
    COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256: frozenset((
        *COMPUTER_USE_MACOS_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
        "get_avibe_desktop_state", "avibe_desktop_input",
    )),
    _DESKTOP_CONTROL_V1_SNAPSHOT_SHA256: frozenset((
        *COMPUTER_USE_MACOS_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
        "get_avibe_desktop_state", "avibe_desktop_input",
    )),
    COMPUTER_USE_TOOL_SNAPSHOT_SHA256: frozenset(
        (*COMPUTER_USE_MACOS_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES)
    ),
    "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97": frozenset(
        COMPUTER_USE_MACOS_TOOL_NAMES
    ),
    "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "d46448a2f8a03c7be23d52c8089f5a86b3abb61add102b950170d89cc238a944": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256: frozenset((
        *COMPUTER_USE_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
        "get_avibe_desktop_state", "avibe_desktop_input",
    )),
    COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256: frozenset(
        (*COMPUTER_USE_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES)
    ),
    _WINDOWS_RELEASED_29_SHA256: frozenset(COMPUTER_USE_TOOL_NAMES),
    "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "f446154884a6ac3e3126c1d6ca4a886c8d1caea7f41449124a9ad5ca47e9c7fe": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "1614e37e369df122b2bb74be4d1c790f304c9325d3b57b301deb62f8c11e8fd6": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "37b99238c5f59a64ddece25467aa51148ac6267baa928cbb5d3404196d9d4c71": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "0af1e40dbf8d48303c25d969fa54b54ccff5d0c36f2f7966b4f04964c13e5ba0": frozenset(
        COMPUTER_USE_TOOL_NAMES
    ),
    "edf496838092b2fa21807724b30308c4e9a90a404c9a9b7783a299b71e427144": frozenset(
        COMPUTER_USE_TOOL_NAMES
    )
    - {"bring_to_front"},
}

_STATE_VALUES = frozenset(
    {
        "off",
        "needs_permission",
        "starting",
        "ready",
        "error",
        "stopped",
        "needs_runtime",
    }
)
_SHA256_HEX_LENGTH = 64
_WINDOWS_NAMED_PIPE_PREFIX = "\\\\.\\pipe\\"
_WINDOWS_NAMED_PIPE_MAX_CHARS = 256
_WINDOWS_ERROR_LOCK_VIOLATION = 33


class ComputerUseStateError(ValueError):
    """The desktop state file does not satisfy the versioned contract."""


class ComputerUseStateUnverified(ComputerUseStateError):
    """The opened record is not a trusted source of saved opt-in."""


@dataclass(frozen=True)
class ToolSnapshot:
    path: Path
    sha256: str


@dataclass(frozen=True)
class ComputerUseState:
    schema_version: int
    enabled: bool
    state: str
    reason: str | None
    shell_pid: int
    instance_id: str
    generation: int
    driver_version: str
    tool_snapshot: ToolSnapshot
    socket_path: str | None = None
    proxy_executable: str | None = None
    host_bundle_id: str | None = None

    @property
    def daemon_key(self) -> tuple[str, int]:
        return (self.instance_id, self.generation)


@dataclass(frozen=True)
class ComputerUseStatus:
    status: str
    reason: str | None
    state: ComputerUseState | None = None

    @property
    def enabled(self) -> bool | None:
        """Saved opt-in, independent of readiness; None is not an Off value."""
        if self.reason in {"invalid_state_file", "state_unverified"}:
            return None
        if self.state is not None:
            return self.state.enabled
        if self.status == "off" and self.reason == "never_enabled":
            return False
        return None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": self.status, "reason": self.reason, "enabled": self.enabled}
        if self.state is not None:
            payload.update(
                {
                    "state": self.state.state,
                    "instance_id": self.state.instance_id,
                    "generation": self.state.generation,
                    "driver_version": self.state.driver_version,
                }
            )
        return payload


@dataclass
class _SnapshotCacheEntry:
    size: int
    mtime_ns: int
    digest: str


class SnapshotVerifier:
    """Hash snapshots only when their filesystem identity changes."""

    def __init__(self) -> None:
        self._cache: dict[Path, _SnapshotCacheEntry] = {}

    def digest(self, path: Path) -> str | None:
        try:
            stat_result = path.stat()
        except OSError:
            self._cache.pop(path, None)
            return None
        cached = self._cache.get(path)
        if (
            cached is not None
            and cached.size == stat_result.st_size
            and cached.mtime_ns == stat_result.st_mtime_ns
        ):
            return cached.digest
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            self._cache.pop(path, None)
            return None
        self._cache[path] = _SnapshotCacheEntry(
            size=stat_result.st_size,
            mtime_ns=stat_result.st_mtime_ns,
            digest=digest,
        )
        return digest

    def verifies(self, snapshot: ToolSnapshot) -> bool:
        return self.digest(snapshot.path) == snapshot.sha256


_snapshot_verifier = SnapshotVerifier()
_warned_snapshot_failures: set[tuple[str, str]] = set()


def desktop_computer_use_dir(
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the desktop app-data directory independently of ``AVIBE_HOME``."""

    env = os.environ if environ is None else environ
    override = str(env.get(COMPUTER_USE_STATE_DIR_ENV) or "").strip()
    if override:
        return Path(override).expanduser()

    platform_name = platform or sys.platform
    user_home = Path.home() if home is None else home
    if platform_name == "darwin":
        return user_home / "Library" / "Application Support" / "bot.avibe.desktop"
    if platform_name == "win32":
        appdata = str(env.get("APPDATA") or "").strip()
        if appdata:
            return Path(appdata) / "bot.avibe.desktop"
        return user_home / "AppData" / "Roaming" / "bot.avibe.desktop"
    xdg_data_home = str(env.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg_data_home).expanduser() if xdg_data_home else user_home / ".local" / "share"
    return base / "bot.avibe.desktop"


def computer_use_state_path(**kwargs: Any) -> Path:
    return desktop_computer_use_dir(**kwargs) / COMPUTER_USE_STATE_FILE


def computer_use_lock_path(**kwargs: Any) -> Path:
    return desktop_computer_use_dir(**kwargs) / COMPUTER_USE_LOCK_FILE


def _required_bool(payload: Mapping[str, Any], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise ComputerUseStateError(f"{key} must be a boolean")
    return value


def _required_int(payload: Mapping[str, Any], key: str, *, minimum: int = 0) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ComputerUseStateError(f"{key} must be an integer >= {minimum}")
    return value


def _required_string(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ComputerUseStateError(f"{key} must be a non-empty string")
    return value


def _optional_reason(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("reason")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ComputerUseStateError("reason must be null or a non-empty string")
    return value


def _absolute_path(payload: Mapping[str, Any], key: str) -> str:
    value = _required_string(payload, key)
    if not Path(value).is_absolute():
        raise ComputerUseStateError(f"{key} must be an absolute path")
    return value


def _is_windows_named_pipe(value: str) -> bool:
    if not value.casefold().startswith(_WINDOWS_NAMED_PIPE_PREFIX.casefold()):
        return False
    name = value[len(_WINDOWS_NAMED_PIPE_PREFIX) :]
    return bool(name) and len(value) <= _WINDOWS_NAMED_PIPE_MAX_CHARS and not any(
        character in "\x00\\/" for character in name
    )


def _endpoint_path(payload: Mapping[str, Any], key: str) -> str:
    value = _required_string(payload, key)
    if value.casefold().startswith(_WINDOWS_NAMED_PIPE_PREFIX.casefold()):
        if _is_windows_named_pipe(value):
            return value
    elif Path(value).is_absolute():
        return value
    raise ComputerUseStateError(f"{key} must be an absolute path or Windows named pipe")


def parse_computer_use_state(payload: Any) -> ComputerUseState:
    if not isinstance(payload, dict):
        raise ComputerUseStateError("state file must contain a JSON object")
    schema_version = _required_int(payload, "schema_version", minimum=1)
    if schema_version != COMPUTER_USE_SCHEMA_VERSION:
        raise ComputerUseStateError(f"unsupported schema_version: {schema_version}")

    state_name = _required_string(payload, "state")
    if state_name not in _STATE_VALUES:
        raise ComputerUseStateError(f"unknown state: {state_name}")

    raw_snapshot = payload.get("tool_snapshot")
    if not isinstance(raw_snapshot, dict):
        raise ComputerUseStateError("tool_snapshot must be an object")
    snapshot_path = Path(_absolute_path(raw_snapshot, "path"))
    snapshot_sha256 = _required_string(raw_snapshot, "sha256").lower()
    if len(snapshot_sha256) != _SHA256_HEX_LENGTH or any(
        character not in "0123456789abcdef" for character in snapshot_sha256
    ):
        raise ComputerUseStateError("tool_snapshot.sha256 must be a SHA-256 hex digest")

    socket_path: str | None = None
    proxy_executable: str | None = None
    host_bundle_id: str | None = None
    if state_name == "ready":
        socket_path = _endpoint_path(payload, "socket_path")
        proxy_executable = _absolute_path(payload, "proxy_executable")
        host_bundle_id = _required_string(payload, "host_bundle_id")

    return ComputerUseState(
        schema_version=schema_version,
        enabled=_required_bool(payload, "enabled"),
        state=state_name,
        reason=_optional_reason(payload),
        shell_pid=_required_int(payload, "shell_pid", minimum=1),
        instance_id=_required_string(payload, "instance_id"),
        generation=_required_int(payload, "generation", minimum=0),
        driver_version=_required_string(payload, "driver_version"),
        tool_snapshot=ToolSnapshot(snapshot_path, snapshot_sha256),
        socket_path=socket_path,
        proxy_executable=proxy_executable,
        host_bundle_id=host_bundle_id,
    )


def read_computer_use_state(path: Path | None = None) -> ComputerUseState | None:
    target = path or computer_use_state_path()
    try:
        if os.name == "nt":
            from core.computer_windows import AdmissionRefused, read_state_text

            try:
                raw = read_state_text(target)
            except AdmissionRefused as exc:
                raise ComputerUseStateUnverified("state_unverified") from exc
        else:
            raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise ComputerUseStateError(f"state file is unreadable: {exc}") from exc
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ComputerUseStateError("state file is malformed JSON") from exc
    return parse_computer_use_state(payload)


def _snapshot_valid(state: ComputerUseState, verifier: SnapshotVerifier) -> bool:
    valid = verifier.verifies(state.tool_snapshot)
    if not valid:
        warning_key = (str(state.tool_snapshot.path), state.tool_snapshot.sha256)
        if warning_key not in _warned_snapshot_failures:
            _warned_snapshot_failures.add(warning_key)
            logger.warning(
                "Computer-use tool snapshot failed verification: path=%s expected_sha256=%s",
                state.tool_snapshot.path,
                state.tool_snapshot.sha256,
            )
    return valid


def _windows_private_artifact_is_safe(path: Path, *, fd: int | None = None) -> bool:
    """Require a regular, non-reparse object owned by this user, with user/SYSTEM ACL."""

    try:
        from core.private_fs import windows_security

        info = path.lstat() if fd is None else os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
        security = windows_security()
        reader = (
            security._named_path_security(path)
            if fd is None
            else security._file_descriptor_security(fd, path)
        )
        with reader as (owner, dacl, _descriptor), contextlib.ExitStack() as stack:
            if not owner or not dacl:
                return False
            trusted = [
                security._descriptor_owner(
                    stack.enter_context(security._descriptor_from_sddl(f"O:{sid}"))
                )
                for sid in (security.current_user_sid, "SY")
            ]
            if not security.advapi32.EqualSid(owner, trusted[0]):
                return False
            for ace_type, _flags, sid in security._aces(dacl):
                if ace_type == security._ACCESS_DENIED_ACE_TYPE:
                    continue
                if ace_type != security._ACCESS_ALLOWED_ACE_TYPE or not any(
                    security.advapi32.EqualSid(sid, candidate) for candidate in trusted
                ):
                    return False
        return True
    except (OSError, ImportError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
        return False


def _windows_lock_probe(lock_path: Path) -> str:
    """Return ``held``, ``free``, ``missing``, or ``unverified``."""

    try:
        before = lock_path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unverified"
    if not _windows_private_artifact_is_safe(lock_path):
        return "unverified"
    fd: int | None = None
    try:
        from ctypes import wintypes
        import msvcrt

        fd = os.open(lock_path, os.O_RDWR)
        opened = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            return "unverified"
        if not _windows_private_artifact_is_safe(lock_path, fd=fd):
            return "unverified"

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("internal", ctypes.c_size_t),
                ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD),
                ("offset_high", wintypes.DWORD),
                ("h_event", wintypes.HANDLE),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_Overlapped),
        ]
        kernel32.LockFileEx.restype = wintypes.BOOL
        kernel32.UnlockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_Overlapped),
        ]
        kernel32.UnlockFileEx.restype = wintypes.BOOL

        overlapped = _Overlapped()
        flags = 0x00000001 | 0x00000002  # FAIL_IMMEDIATELY | EXCLUSIVE
        if kernel32.LockFileEx(
            msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(overlapped)
        ):
            if not kernel32.UnlockFileEx(
                msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(overlapped)
            ):
                return "unverified"
            return "free"
        if ctypes.get_last_error() == _WINDOWS_ERROR_LOCK_VIOLATION:
            return "held"
        return "unverified"
    except FileNotFoundError:
        return "missing"
    except (OSError, ImportError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
        return "unverified"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _windows_lock_is_held(lock_path: Path) -> bool:
    return _windows_lock_probe(lock_path) == "held"


def _shell_lock_is_held(lock_path: Path) -> bool:
    if os.name == "nt":
        return _windows_lock_is_held(lock_path)
    import fcntl

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def windows_computer_use_supported() -> bool:
    return (
        COMPUTER_USE_WINDOWS_SCHEMA_VERSION == 1
        and ctypes.sizeof(ctypes.c_void_p) == 8
        and platform_module.machine().casefold() in {"amd64", "x86_64"}
    )


def desktop_computer_use_shell_is_live(
    *,
    state_path: Path | None = None,
    lock_path: Path | None = None,
    shell_lock_held: Callable[[Path], bool] = _shell_lock_is_held,
) -> bool:
    """Whether the native shell owns the Computer Use lock.

    Missing or damaged optional state does not mean that the native shell is
    absent: the shell acquires the lock before it reads or repairs that state.
    The lock is therefore the support signal, while a valid state record
    remains the source for the feature's effective status.
    """

    if os.name == "nt" and not windows_computer_use_supported():
        return False
    target = state_path or computer_use_state_path()
    try:
        state = read_computer_use_state(target)
    except ComputerUseStateError:
        state = None
    resolved_lock_path = lock_path or target.with_name(COMPUTER_USE_LOCK_FILE)
    if os.name == "nt" and target.exists() and not _windows_private_artifact_is_safe(target):
        return False
    if not shell_lock_held(resolved_lock_path):
        return False
    return state is None or state.state != "stopped"


def _unix_socket_accepts(path: str, *, timeout: float = 0.1) -> bool:
    if os.name == "nt":
        return False
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(path)
    except OSError:
        return False
    finally:
        client.close()
    return True


def _endpoint_accepts(path: str, *, timeout: float = 0.1) -> bool:
    # A named-pipe connection alone cannot prove the shell-owned generation.
    # Windows enablement requires the reviewed end-to-end identity contract.
    if os.name == "nt":
        return False
    return _unix_socket_accepts(path, timeout=timeout)


def effective_computer_use_status(
    *,
    state_path: Path | None = None,
    lock_path: Path | None = None,
    verifier: SnapshotVerifier | None = None,
    shell_lock_held: Callable[[Path], bool] = _shell_lock_is_held,
    socket_accepts: Callable[[str], bool] | None = None,
) -> ComputerUseStatus:
    target = state_path or computer_use_state_path()
    checker = verifier or _snapshot_verifier
    try:
        state = read_computer_use_state(target)
    except ComputerUseStateUnverified:
        return ComputerUseStatus("unavailable", "state_unverified")
    except ComputerUseStateError:
        return ComputerUseStatus("unavailable", "invalid_state_file")
    if state is None:
        return ComputerUseStatus("off", "never_enabled")
    if not state.enabled:
        return ComputerUseStatus("off", "toggle_off", state)
    if os.name == "nt":
        if not windows_computer_use_supported():
            reason = "platform_unsupported" if COMPUTER_USE_WINDOWS_SCHEMA_VERSION != 1 else "unsupported_architecture"
            return ComputerUseStatus("unavailable", reason, state)
        if not _windows_private_artifact_is_safe(target):
            return ComputerUseStatus("unavailable", "state_unverified", state)
        if state.tool_snapshot.sha256 not in COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256:
            return ComputerUseStatus("unavailable", "snapshot_invalid", state)
    if not _snapshot_valid(state, checker):
        return ComputerUseStatus("unavailable", "snapshot_invalid", state)
    resolved_lock_path = lock_path or target.with_name(COMPUTER_USE_LOCK_FILE)
    if os.name == "nt" and shell_lock_held is _shell_lock_is_held:
        lock_probe = _windows_lock_probe(resolved_lock_path)
        if lock_probe == "missing":
            return ComputerUseStatus("unavailable", "shell_not_running", state)
        if lock_probe != "held":
            return ComputerUseStatus("unavailable", "lock_unverified", state)
    elif not shell_lock_held(resolved_lock_path):
        return ComputerUseStatus("unavailable", "shell_not_running", state)
    if state.state == "stopped":
        return ComputerUseStatus("unavailable", "shell_not_running", state)
    if os.name == "nt" and state.state == "ready":
        from core.computer_windows import windows_ready_refusal

        assert state.socket_path is not None
        if not _is_windows_named_pipe(state.socket_path):
            return ComputerUseStatus("unavailable", "pipe_unverified", state)
        reason = windows_ready_refusal(state.socket_path, state.shell_pid)
        return ComputerUseStatus("unavailable", reason, state) if reason else ComputerUseStatus("ready", None, state)
    if state.state != "ready":
        return ComputerUseStatus(state.state, state.reason, state)
    assert state.socket_path is not None
    endpoint_checker = socket_accepts or _endpoint_accepts
    if not endpoint_checker(state.socket_path):
        return ComputerUseStatus("unavailable", "daemon_unreachable", state)
    return ComputerUseStatus("ready", None, state)
