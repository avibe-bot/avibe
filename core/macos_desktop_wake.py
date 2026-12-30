"""Wake the macOS Avibe Desktop app and its own helpers after memory pressure clears.

When macOS exhausts memory and swap (`no_paging_space_action`), the kernel can
suspend large windowed apps (marking them with ``PROC_FLAG_PA_SUSP``) and expect
the user to resume them from the Force Quit Applications dialog. Because the
Avibe background service runs independently, Web/IM surfaces stay alive while
the desktop window remains frozen indefinitely even after memory pressure
returns to normal.

This watchdog runs only in the macOS service owner process when launched with
Desktop bundle provenance (``AVIBE_DESKTOP_APP_BUNDLE_DIR``). Using read-only
kernel probes that never trigger authorization prompts, it watches for our own
verified Desktop app (and its own WebKit / bundle helpers) carrying
``PROC_FLAG_PA_SUSP`` with zero CPU movement once memory pressure is back to
normal, verifies bundle and live process signatures, and sends a single
``SIGCONT`` per memory-pressure episode.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import plistlib
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import NamedTuple, Protocol

from config import paths
from core.process_isolation import isolated_subprocess_kwargs
from vibe import runtime
from vibe.desktop_runtime import DESKTOP_APP_BUNDLE_DIR_ENV

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 15.0
MIN_STALL_SECONDS = 10.0

# sysctlbyname("kern.memorystatus_vm_pressure_level") levels.
VM_PRESSURE_NORMAL = 1

# <sys/proc_info.h> / <sys/proc.h>
PROC_ALL_PIDS = 1
PROC_PIDTASKALLINFO = 2
PROC_PIDTASKALLINFO_SIZE = 232  # sizeof(struct proc_bsdinfo)=136 + sizeof(struct proc_taskinfo)=96
PROC_PIDPATHINFO_MAXSIZE = 4096  # 4 * MAXPATHLEN

PROC_FLAG_TRACED = 0x2  # Debugger attached (e.g. lldb/gdb)
PROC_FLAG_INEXIT = 0x4
PROC_FLAG_PA_SUSP = 0x1000  # Suspended due to resource starvation
SSTOP = 4  # BSD job-control / signal stop (SIGSTOP/SIGTSTP/debugger)
SZOMB = 5

# XNU csops() operations and flags (<System/sys/codesign.h>).
CS_OPS_STATUS = 0
CS_OPS_IDENTITY = 11
CS_OPS_TEAMID = 14
CS_VALID = 0x00000001
CS_ADHOC = 0x00000002
CS_PLATFORM_BINARY = 0x04000000

AVIBE_DESKTOP_BUNDLE_ID = "bot.avibe.desktop"
AVIBE_DESKTOP_EXECUTABLE_NAME = "avibe-desktop"
AVIBE_DESKTOP_TEAM_ID = "68B2SQ6YK3"
# Matches ROLLBACK_CODESIGN_REQ in desktop/src-tauri/src/update_install.rs.
AVIBE_DESKTOP_CODESIGN_REQ = (
    f'=anchor apple generic and identifier "{AVIBE_DESKTOP_BUNDLE_ID}"'
    " and certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */"
    " and certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */"
    f' and certificate leaf[subject.OU] = "{AVIBE_DESKTOP_TEAM_ID}"'
)

_CODESIGN_PATH = Path("/usr/bin/codesign")
_CODESIGN_TIMEOUT_SECONDS = 15.0
_MAX_PID_BUFFER_BYTES = 1024 * 1024
_STATE_FILENAME = "macos-desktop-wake.json"
_STATE_SCHEMA_VERSION = 1
_MAX_STATE_BYTES = 64 * 1024
_WEBKIT_PREFIXES = tuple(
    root + "/System/Library/Frameworks/WebKit.framework/"
    for root in ("", "/System/Volumes/Preboot/Cryptexes/OS")
)
_WEBKIT_IDENTITY_PREFIX = "com.apple.WebKit."


class ProcessSnapshot(NamedTuple):
    pid: int
    ppid: int
    uid: int
    ruid: int
    flags: int
    status: int
    start_time: tuple[int, int]  # (pbi_start_tvsec, pbi_start_tvusec)
    cpu_time: int  # pti_total_user + pti_total_system


class CodeSigningInfo(NamedTuple):
    status: int
    identity: str | None
    team_id: str | None


class DesktopBundle(NamedTuple):
    bundle_path: Path
    executable_path: Path
    contents_dir: Path
    runtime_dir: Path


class _Target(NamedTuple):
    snapshot: ProcessSnapshot
    exe_path: str
    signing: CodeSigningInfo
    is_helper: bool
    app_key: tuple[int, tuple[int, int]]  # owning main app (pid, start_time)


class WakeProbe(Protocol):
    def memory_pressure_level(self) -> int | None: ...
    def list_pids(self) -> list[int]: ...
    def read_process_info(self, pid: int) -> ProcessSnapshot | None: ...
    def read_process_path(self, pid: int) -> str | None: ...
    def read_responsible_pid(self, pid: int) -> int | None: ...
    def read_code_signing(self, pid: int) -> CodeSigningInfo | None: ...
    def verify_bundle_signature(self, bundle: DesktopBundle) -> bool: ...
    def send_sigcont(self, pid: int) -> bool: ...


def desktop_app_bundle_from_env(env: Mapping[str, str] | None = None) -> DesktopBundle | None:
    """Derive the owning macOS ``.app`` bundle from ``AVIBE_DESKTOP_APP_BUNDLE_DIR``.

    Expects ``<bundle>.app/Contents/Resources/runtime`` with real (non-symlink)
    bundle directories and main executable ``Contents/MacOS/avibe-desktop``.
    """
    source = os.environ if env is None else env
    raw = (source.get(DESKTOP_APP_BUNDLE_DIR_ENV) or "").strip()
    if not raw:
        return None
    runtime_raw = Path(raw)
    if not runtime_raw.is_absolute():
        return None
    if len(runtime_raw.parts) < 5 or runtime_raw.parts[-3:] != ("Contents", "Resources", "runtime"):
        return None
    bundle_raw = runtime_raw.parents[2]
    if bundle_raw.suffix != ".app":
        return None

    contents_raw = bundle_raw / "Contents"
    macos_raw = contents_raw / "MacOS"
    exe_raw = macos_raw / AVIBE_DESKTOP_EXECUTABLE_NAME
    try:
        for candidate in (bundle_raw, contents_raw, macos_raw, exe_raw):
            if candidate.is_symlink():
                return None
        bundle_path = bundle_raw.resolve(strict=True)
        if not bundle_path.is_dir():
            return None
        contents_dir = (bundle_path / "Contents").resolve(strict=True)
        macos_dir = (contents_dir / "MacOS").resolve(strict=True)
        executable_path = (macos_dir / AVIBE_DESKTOP_EXECUTABLE_NAME).resolve(strict=True)
        if not executable_path.is_file() or executable_path.parent != macos_dir:
            return None
        runtime_dir = (contents_dir / "Resources" / "runtime").resolve(strict=True)
        if not runtime_dir.is_dir():
            return None
    except (OSError, RuntimeError):
        return None

    return DesktopBundle(
        bundle_path=bundle_path,
        executable_path=executable_path,
        contents_dir=contents_dir,
        runtime_dir=runtime_dir,
    )


def _bundle_plist_matches(bundle: DesktopBundle) -> bool:
    macos_dir = bundle.contents_dir / "MacOS"
    plist_path = bundle.contents_dir / "Info.plist"
    try:
        for candidate in (bundle.bundle_path, bundle.contents_dir, macos_dir, plist_path, bundle.executable_path):
            if candidate.is_symlink():
                return False
        if not bundle.executable_path.is_file():
            return False
        with plist_path.open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return (
        data.get("CFBundleIdentifier") == AVIBE_DESKTOP_BUNDLE_ID
        and data.get("CFBundleExecutable") == AVIBE_DESKTOP_EXECUTABLE_NAME
    )


def _parse_csops_string_blob(raw: bytes) -> str | None:
    if len(raw) < 8:
        return None
    _reserved, length = struct.unpack_from(">2I", raw, 0)
    if length < 8 or length > len(raw):
        return None
    text = raw[8:length].split(b"\x00", 1)[0]
    if not text:
        return None
    try:
        return text.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_path_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_webkit_helper_path(exe_path: str) -> bool:
    if not exe_path.startswith(_WEBKIT_PREFIXES):
        return False
    return ".." not in PurePosixPath(exe_path).parts


class MacOsWakeProbe:
    """Read-only macOS kernel probe using ``libSystem``/``libproc`` plus ``codesign``."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self._libproc = ctypes.CDLL("/usr/lib/libproc.dylib")

        self._sysctlbyname = self._libc.sysctlbyname
        self._sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        self._sysctlbyname.restype = ctypes.c_int

        self._csops = self._libc.csops
        self._csops.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
        self._csops.restype = ctypes.c_int

        try:
            responsible = self._libc.responsibility_get_pid_responsible_for_pid
            responsible.argtypes = [ctypes.c_int]
            responsible.restype = ctypes.c_int
            self._responsible = responsible
        except AttributeError:
            self._responsible = None

        self._proc_listpids = self._libproc.proc_listpids
        self._proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        self._proc_listpids.restype = ctypes.c_int

        self._proc_pidinfo = self._libproc.proc_pidinfo
        self._proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        self._proc_pidinfo.restype = ctypes.c_int

        self._proc_pidpath = self._libproc.proc_pidpath
        self._proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        self._proc_pidpath.restype = ctypes.c_int

    def memory_pressure_level(self) -> int | None:
        val = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        rc = self._sysctlbyname(
            b"kern.memorystatus_vm_pressure_level",
            ctypes.byref(val),
            ctypes.byref(size),
            None,
            0,
        )
        if rc != 0 or size.value != ctypes.sizeof(val):
            return None
        return int(val.value)

    def list_pids(self) -> list[int]:
        needed = self._proc_listpids(PROC_ALL_PIDS, 0, None, 0)
        if needed <= 0:
            return []
        buf_size = min(max(needed * 2, 4096), _MAX_PID_BUFFER_BYTES)
        while True:
            buf = ctypes.create_string_buffer(buf_size)
            nbytes = self._proc_listpids(PROC_ALL_PIDS, 0, buf, buf_size)
            if nbytes <= 0:
                return []
            if nbytes < buf_size or buf_size >= _MAX_PID_BUFFER_BYTES:
                break
            buf_size = min(buf_size * 2, _MAX_PID_BUFFER_BYTES)
        count = nbytes // 4
        pids = struct.unpack_from(f"<{count}i", buf.raw, 0)
        return [pid for pid in pids if pid > 0]

    def read_process_info(self, pid: int) -> ProcessSnapshot | None:
        buf = ctypes.create_string_buffer(PROC_PIDTASKALLINFO_SIZE)
        ret = self._proc_pidinfo(pid, PROC_PIDTASKALLINFO, 0, buf, PROC_PIDTASKALLINFO_SIZE)
        if ret != PROC_PIDTASKALLINFO_SIZE:
            return None
        raw = buf.raw
        flags, status, _xstatus, pbi_pid, ppid, uid, _gid, ruid = struct.unpack_from("<8I", raw, 0)
        if pbi_pid != pid:
            return None
        start_sec, start_usec = struct.unpack_from("<2Q", raw, 120)
        total_user, total_system = struct.unpack_from("<2Q", raw, 152)
        return ProcessSnapshot(
            pid=pid,
            ppid=ppid,
            uid=uid,
            ruid=ruid,
            flags=flags,
            status=status,
            start_time=(start_sec, start_usec),
            cpu_time=total_user + total_system,
        )

    def read_process_path(self, pid: int) -> str | None:
        buf = ctypes.create_string_buffer(PROC_PIDPATHINFO_MAXSIZE)
        length = self._proc_pidpath(pid, buf, PROC_PIDPATHINFO_MAXSIZE)
        if length <= 0:
            return None
        return os.fsdecode(buf.raw[:length])

    def read_responsible_pid(self, pid: int) -> int | None:
        if self._responsible is None:
            return None
        found = self._responsible(pid)
        return int(found) if found > 0 else None

    def read_code_signing(self, pid: int) -> CodeSigningInfo | None:
        status = ctypes.c_uint32(0)
        if self._csops(pid, CS_OPS_STATUS, ctypes.byref(status), ctypes.sizeof(status)) != 0:
            return None
        id_buf = ctypes.create_string_buffer(512)
        identity = (
            _parse_csops_string_blob(id_buf.raw)
            if self._csops(pid, CS_OPS_IDENTITY, id_buf, len(id_buf)) == 0
            else None
        )
        team_buf = ctypes.create_string_buffer(64)
        team_id = (
            _parse_csops_string_blob(team_buf.raw)
            if self._csops(pid, CS_OPS_TEAMID, team_buf, len(team_buf)) == 0
            else None
        )
        return CodeSigningInfo(status=int(status.value), identity=identity, team_id=team_id)

    def verify_bundle_signature(self, bundle: DesktopBundle) -> bool:
        if not _bundle_plist_matches(bundle) or not _CODESIGN_PATH.is_file():
            return False
        try:
            result = subprocess.run(
                [str(_CODESIGN_PATH), "--verify", "--strict", "-R", AVIBE_DESKTOP_CODESIGN_REQ, str(bundle.bundle_path)],
                capture_output=True,
                text=True,
                timeout=_CODESIGN_TIMEOUT_SECONDS,
                check=False,
                **isolated_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def send_sigcont(self, pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGCONT)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False


def _matches_main_app_signing(signing: CodeSigningInfo | None) -> bool:
    return (
        signing is not None
        and (signing.status & CS_VALID) != 0
        and (signing.status & CS_ADHOC) == 0
        and signing.identity == AVIBE_DESKTOP_BUNDLE_ID
        and signing.team_id == AVIBE_DESKTOP_TEAM_ID
    )


def _matches_helper_signing(exe_path: str, signing: CodeSigningInfo | None, bundle: DesktopBundle) -> bool:
    if signing is None or (signing.status & CS_VALID) == 0:
        return False
    if _is_webkit_helper_path(exe_path):
        return (
            (signing.status & CS_PLATFORM_BINARY) != 0
            and signing.identity is not None
            and signing.identity.startswith(_WEBKIT_IDENTITY_PREFIX)
        )
    # Lexically fence to our own bundle's Contents/ (outside runtime/) before
    # touching the filesystem so unrelated paths on protected/network volumes
    # are never stat'd or resolved.
    contents_prefix = f"{bundle.contents_dir}{os.sep}"
    runtime_prefix = f"{bundle.runtime_dir}{os.sep}"
    if (
        not exe_path.startswith(contents_prefix)
        or exe_path.startswith(runtime_prefix)
        or exe_path == str(bundle.runtime_dir)
        or ".." in Path(exe_path).parts
    ):
        return False
    try:
        candidate = Path(exe_path)
        if candidate.is_symlink():
            return False
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    if not _is_path_within(resolved, bundle.contents_dir) or _is_path_within(resolved, bundle.runtime_dir):
        return False
    if (signing.status & CS_ADHOC) != 0 or signing.team_id != AVIBE_DESKTOP_TEAM_ID:
        return False
    return signing.identity is not None and (
        signing.identity == AVIBE_DESKTOP_BUNDLE_ID or signing.identity.startswith(f"{AVIBE_DESKTOP_BUNDLE_ID}.")
    )


def _is_eligible_for_wake(snapshot: ProcessSnapshot, *, own_uid: int, own_pid: int) -> bool:
    # XNU's proc_dopcontrol/no_paging_space_action suspends via task_suspend
    # without setting p_stat=SSTOP, whereas POSIX SIGSTOP/SIGTSTP and debuggers
    # set SSTOP (and debuggers also set PROC_FLAG_TRACED). Rejecting SSTOP here
    # protects manual stops even when a stale PROC_FLAG_PA_SUSP persists.
    return (
        snapshot.pid != own_pid
        and snapshot.uid == own_uid
        and snapshot.ruid == own_uid
        and snapshot.status not in (SSTOP, SZOMB)
        and (snapshot.flags & PROC_FLAG_INEXIT) == 0
        and (snapshot.flags & PROC_FLAG_TRACED) == 0
        and (snapshot.flags & PROC_FLAG_PA_SUSP) != 0
    )


def _default_state_path() -> Path:
    return paths.get_runtime_dir() / _STATE_FILENAME


def _load_handled_keys(state_path: Path | None) -> set[tuple[int, tuple[int, int]]]:
    if state_path is None:
        return set()
    try:
        if state_path.is_symlink() or not state_path.is_file():
            return set()
        with state_path.open("rb") as handle:
            raw = handle.read(_MAX_STATE_BYTES + 1)
        if len(raw) > _MAX_STATE_BYTES:
            return set()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return set()
    if not isinstance(payload, dict) or payload.get("schema_version") != _STATE_SCHEMA_VERSION:
        return set()
    raw_entries = payload.get("handled")
    if not isinstance(raw_entries, list):
        return set()
    keys: set[tuple[int, tuple[int, int]]] = set()
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        start_sec = entry.get("start_sec")
        start_usec = entry.get("start_usec")
        if (
            type(pid) is int
            and pid > 0
            and type(start_sec) is int
            and start_sec >= 0
            and type(start_usec) is int
            and start_usec >= 0
        ):
            keys.add((pid, (start_sec, start_usec)))
    return keys


def _save_handled_keys(state_path: Path | None, keys: frozenset[tuple[int, tuple[int, int]]]) -> bool:
    if state_path is None:
        return False
    payload = {
        "schema_version": _STATE_SCHEMA_VERSION,
        "handled": [
            {"pid": pid, "start_sec": start_sec, "start_usec": start_usec}
            for pid, (start_sec, start_usec) in sorted(keys)
        ],
    }
    try:
        if state_path.is_symlink():
            return False
        state_path.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_json(state_path, payload)
        return True
    except OSError:
        logger.debug("Could not persist macOS desktop wake state to %s", state_path, exc_info=True)
        return False


class MacOsDesktopWakeWatchdog:
    """Watches for macOS memory-suspended Avibe Desktop processes and wakes them once pressure clears."""

    def __init__(
        self,
        *,
        bundle: DesktopBundle,
        stopping: Callable[[], bool],
        probe: WakeProbe,
        owns_service: Callable[[], bool] | None = None,
        own_uid: int | None = None,
        own_pid: int | None = None,
        min_stall_seconds: float = MIN_STALL_SECONDS,
        state_path: Path | None = None,
    ) -> None:
        self._bundle = bundle
        self._expected_exe_path = str(bundle.executable_path)
        self._stopping = stopping
        self._probe = probe
        self._owns_service = (
            owns_service if owns_service is not None else runtime.current_process_owns_service_instance
        )
        self._own_uid = os.getuid() if own_uid is None else own_uid
        self._own_pid = os.getpid() if own_pid is None else own_pid
        self._min_stall_seconds = min_stall_seconds
        self._state_path = state_path

        self._pressure_epoch = 0
        self._in_pressure = False
        # (pid, start_time) -> (last_cpu_time, first_stalled_at)
        self._stalled: dict[tuple[int, tuple[int, int]], tuple[int, float]] = {}
        # (pid, start_time) -> pressure_epoch already handled (woken or confirmed moving)
        loaded_handled = _load_handled_keys(state_path)
        self._handled_epoch: dict[tuple[int, tuple[int, int]], int] = dict.fromkeys(loaded_handled, 0)
        self._persisted_keys: frozenset[tuple[int, tuple[int, int]]] = frozenset(loaded_handled)

    def _persist_handled(self) -> None:
        if self._state_path is None:
            return
        current = frozenset(
            key for key, epoch in self._handled_epoch.items() if epoch == self._pressure_epoch
        )
        if current == self._persisted_keys:
            return
        if _save_handled_keys(self._state_path, current):
            self._persisted_keys = current

    def _can_act(self) -> bool:
        return not self._stopping() and self._owns_service()

    def _is_same_user_live(self, snapshot: ProcessSnapshot) -> bool:
        return (
            snapshot.pid != self._own_pid
            and snapshot.uid == self._own_uid
            and snapshot.ruid == self._own_uid
            and snapshot.status != SZOMB
            and (snapshot.flags & PROC_FLAG_INEXIT) == 0
        )

    def _exe_matches_main_app(self, exe_path: str | None) -> bool:
        # Compare kernel vnode path lexically against our pre-resolved bundle
        # executable path so normal polls never stat/resolve unrelated paths.
        return exe_path == self._expected_exe_path

    def _prune_handled_epoch(
        self,
        all_pid_set: set[int],
        pid_snapshots: dict[int, ProcessSnapshot],
    ) -> None:
        """Prune handled identities only on positive evidence of exit, reuse, or flag clear."""
        for key in list(self._handled_epoch):
            pid, start_time = key
            snap = pid_snapshots.get(pid)
            if snap is not None:
                if (
                    snap.start_time != start_time
                    or snap.status == SZOMB
                    or (snap.flags & PROC_FLAG_INEXIT) != 0
                    or (snap.flags & PROC_FLAG_PA_SUSP) == 0
                ):
                    self._handled_epoch.pop(key, None)
                continue
            if pid not in all_pid_set and self._probe.read_process_info(pid) is None:
                self._handled_epoch.pop(key, None)

    def _discover_targets(
        self,
    ) -> tuple[list[int], dict[int, ProcessSnapshot], dict[int, ProcessSnapshot], list[_Target]]:
        all_pids = self._probe.list_pids()
        if not all_pids:
            return [], {}, {}, []

        pid_snapshots: dict[int, ProcessSnapshot] = {}
        same_user: list[ProcessSnapshot] = []
        for pid in all_pids:
            snap = self._probe.read_process_info(pid)
            if snap is None:
                continue
            pid_snapshots[pid] = snap
            if self._is_same_user_live(snap):
                same_user.append(snap)

        verified_apps: dict[int, tuple[ProcessSnapshot, str, CodeSigningInfo]] = {}
        for snap in same_user:
            exe_path = self._probe.read_process_path(snap.pid)
            if not self._exe_matches_main_app(exe_path):
                continue
            signing = self._probe.read_code_signing(snap.pid)
            if not _matches_main_app_signing(signing):
                continue
            assert exe_path is not None and signing is not None
            verified_apps[snap.pid] = (snap, exe_path, signing)

        if not verified_apps:
            return all_pids, pid_snapshots, {}, []

        targets: list[_Target] = []
        for snap, exe_path, signing in verified_apps.values():
            targets.append(
                _Target(
                    snapshot=snap,
                    exe_path=exe_path,
                    signing=signing,
                    is_helper=False,
                    app_key=(snap.pid, snap.start_time),
                )
            )

        for snap in same_user:
            if snap.pid in verified_apps or (snap.flags & PROC_FLAG_PA_SUSP) == 0:
                continue
            owner_pid = self._probe.read_responsible_pid(snap.pid)
            if (owner_pid is None or owner_pid == snap.pid) and snap.ppid in verified_apps:
                owner_pid = snap.ppid
            if owner_pid not in verified_apps:
                continue
            owner_snap = verified_apps[owner_pid][0]
            if (owner_snap.flags & PROC_FLAG_TRACED) != 0 or owner_snap.status == SSTOP:
                continue
            exe_path = self._probe.read_process_path(snap.pid)
            if not exe_path:
                continue
            signing = self._probe.read_code_signing(snap.pid)
            if not _matches_helper_signing(exe_path, signing, self._bundle):
                continue
            assert signing is not None
            targets.append(
                _Target(
                    snapshot=snap,
                    exe_path=exe_path,
                    signing=signing,
                    is_helper=True,
                    app_key=(owner_snap.pid, owner_snap.start_time),
                )
            )

        # Wake the main Desktop app before its helpers.
        targets.sort(key=lambda item: (item.is_helper, item.snapshot.pid))
        return all_pids, pid_snapshots, {pid: entry[0] for pid, entry in verified_apps.items()}, targets

    def _reverify_before_signal(
        self,
        target: _Target,
        expected_cpu: int,
    ) -> bool:
        if not self._can_act():
            return False
        if self._probe.memory_pressure_level() != VM_PRESSURE_NORMAL:
            return False

        pid = target.snapshot.pid
        owner_pid: int | None = None
        exe_path = self._probe.read_process_path(pid)
        signing = self._probe.read_code_signing(pid)
        if not target.is_helper:
            if exe_path != target.exe_path or not self._exe_matches_main_app(exe_path):
                return False
            if not _matches_main_app_signing(signing):
                return False
        else:
            if (
                exe_path != target.exe_path
                or signing is None
                or signing.identity != target.signing.identity
                or not _matches_helper_signing(exe_path, signing, self._bundle)
            ):
                return False
            app_pid, app_start = target.app_key
            app_snap = self._probe.read_process_info(app_pid)
            if (
                app_snap is None
                or app_snap.start_time != app_start
                or not self._is_same_user_live(app_snap)
                or (app_snap.flags & PROC_FLAG_TRACED) != 0
                or app_snap.status == SSTOP
            ):
                return False
            app_exe = self._probe.read_process_path(app_pid)
            app_signing = self._probe.read_code_signing(app_pid)
            if not self._exe_matches_main_app(app_exe) or not _matches_main_app_signing(app_signing):
                return False
            owner_pid = self._probe.read_responsible_pid(pid)
        # Perform the final live snapshot check last to minimize the window
        # before os.kill(pid, SIGCONT).
        snap = self._probe.read_process_info(pid)
        if snap is None or snap.start_time != target.snapshot.start_time:
            return False
        if not _is_eligible_for_wake(snap, own_uid=self._own_uid, own_pid=self._own_pid):
            return False
        if snap.cpu_time != expected_cpu:
            return False
        if target.is_helper:
            app_pid = target.app_key[0]
            if owner_pid != app_pid and not ((owner_pid is None or owner_pid == pid) and snap.ppid == app_pid):
                return False
        return True

    def check(self, now: float) -> list[int]:
        """Run one poll; return the PIDs sent ``SIGCONT`` during this check."""
        if not self._can_act():
            return []

        pressure = self._probe.memory_pressure_level()
        if pressure is None:
            return []
        if pressure != VM_PRESSURE_NORMAL:
            if not self._in_pressure:
                self._in_pressure = True
                self._pressure_epoch += 1
                self._handled_epoch.clear()
                self._persist_handled()
            self._stalled.clear()
            return []
        self._in_pressure = False

        all_pids, pid_snapshots, verified_apps, targets = self._discover_targets()
        if not all_pids:
            # Inconclusive process enumeration: keep handled identities intact.
            return []

        self._prune_handled_epoch(set(all_pids), pid_snapshots)

        if not verified_apps:
            self._stalled.clear()
            self._persist_handled()
            return []

        live_keys = {(t.snapshot.pid, t.snapshot.start_time) for t in targets}
        for stale in list(self._stalled):
            if stale not in live_keys:
                self._stalled.pop(stale, None)

        ready_to_wake: list[tuple[_Target, int]] = []
        for target in targets:
            snap = target.snapshot
            key = (snap.pid, snap.start_time)
            if not _is_eligible_for_wake(snap, own_uid=self._own_uid, own_pid=self._own_pid):
                self._stalled.pop(key, None)
                continue
            if self._handled_epoch.get(key) == self._pressure_epoch:
                self._stalled.pop(key, None)
                continue

            previous = self._stalled.get(key)
            if previous is None:
                self._stalled[key] = (snap.cpu_time, now)
                continue
            prev_cpu, first_seen_at = previous
            if snap.cpu_time != prev_cpu:
                # CPU moved under normal pressure, so the process is awake even
                # though PROC_FLAG_PA_SUSP persists after waking.
                self._stalled.pop(key, None)
                self._handled_epoch[key] = self._pressure_epoch
                continue
            if now - first_seen_at < self._min_stall_seconds:
                continue
            ready_to_wake.append((target, prev_cpu))

        if not ready_to_wake:
            self._persist_handled()
            return []
        if not self._can_act() or not self._probe.verify_bundle_signature(self._bundle):
            self._persist_handled()
            return []

        woken_pids: list[int] = []
        woken_labels: list[str] = []
        for target, stalled_cpu in ready_to_wake:
            key = (target.snapshot.pid, target.snapshot.start_time)
            self._stalled.pop(key, None)
            if not self._reverify_before_signal(target, stalled_cpu):
                continue
            if self._probe.send_sigcont(target.snapshot.pid):
                self._handled_epoch[key] = self._pressure_epoch
                woken_pids.append(target.snapshot.pid)
                label = target.signing.identity or Path(target.exe_path).name
                woken_labels.append(f"{label}(pid={target.snapshot.pid})")

        self._persist_handled()
        if woken_labels:
            logger.info(
                "Woke macOS memory-suspended Avibe Desktop process(es): %s",
                ", ".join(woken_labels),
            )
        return woken_pids


def _build_watchdog(stopping: Callable[[], bool]) -> MacOsDesktopWakeWatchdog | None:
    bundle = desktop_app_bundle_from_env()
    if bundle is None:
        return None
    try:
        probe = MacOsWakeProbe()
    except OSError:
        logger.warning("macOS desktop wake watchdog unavailable", exc_info=True)
        return None
    return MacOsDesktopWakeWatchdog(
        bundle=bundle,
        stopping=stopping,
        probe=probe,
        state_path=_default_state_path(),
    )


async def watch_macos_desktop_wake(
    stopping: Callable[[], bool],
    *,
    interval: float = CHECK_INTERVAL_SECONDS,
) -> None:
    """Periodically wake macOS memory-suspended Avibe Desktop processes until shutdown."""
    if sys.platform != "darwin":
        return
    try:
        watchdog = await asyncio.to_thread(_build_watchdog, stopping)
    except Exception:
        logger.error("macOS desktop wake watchdog initialization failed", exc_info=True)
        return
    if watchdog is None:
        return
    while not stopping():
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(watchdog.check, time.monotonic())
        except Exception:
            logger.error("macOS desktop wake watchdog check failed", exc_info=True)
