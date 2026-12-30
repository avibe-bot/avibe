"""Wake the macOS Avibe Desktop app and its helpers after memory pressure clears."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import signal
import struct
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple

from vibe import runtime
from vibe.desktop_runtime import DESKTOP_APP_BUNDLE_DIR_ENV

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60.0
VM_PRESSURE_NORMAL = 1
PROC_ALL_PIDS, PROC_PIDTASKALLINFO, PROC_PIDTASKALLINFO_SIZE, PROC_PIDPATHINFO_MAXSIZE = 1, 2, 232, 4096
PROC_FLAG_TRACED, PROC_FLAG_INEXIT, PROC_FLAG_PA_SUSP = 0x2, 0x4, 0x1000
SSTOP, SZOMB = 4, 5
_APP_EXE = "avibe-desktop"
_WEBKIT = (
    "/System/Library/Frameworks/WebKit.framework/",
    "/System/Volumes/Preboot/Cryptexes/OS/System/Library/Frameworks/WebKit.framework/",
)


class ProcessSnapshot(NamedTuple):
    pid: int
    uid: int
    ruid: int
    flags: int
    status: int
    start_time: tuple[int, int]
    cpu_time: int


def desktop_app_bundle_from_env(env: Mapping[str, str] | None = None) -> tuple[Path, Path, Path] | None:
    """Return ``(executable, contents_dir, runtime_dir)`` from ``AVIBE_DESKTOP_APP_BUNDLE_DIR``."""
    raw = ((os.environ if env is None else env).get(DESKTOP_APP_BUNDLE_DIR_ENV) or "").strip()
    rt = Path(raw) if raw else None
    if rt is None or not rt.is_absolute() or len(rt.parts) < 5 or rt.parts[-3:] != ("Contents", "Resources", "runtime") or rt.parents[2].suffix != ".app":
        return None
    try:
        contents = (rt.parents[2].resolve(strict=True) / "Contents").resolve(strict=True)
        exe = (contents / "MacOS" / _APP_EXE).resolve(strict=True)
        runtime_dir = (contents / "Resources" / "runtime").resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return (exe, contents, runtime_dir) if exe.is_file() else None


class MacOsWakeProbe:
    """Read-only macOS kernel probe via ``libSystem`` and ``libproc``."""

    def __init__(self) -> None:
        libc, libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib"), ctypes.CDLL("/usr/lib/libproc.dylib")
        for attr, lib, name, argtypes in (
            ("_sysctl", libc, "sysctlbyname", [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]),
            ("_responsible", libc, "responsibility_get_pid_responsible_for_pid", [ctypes.c_int]),
            ("_listpids", libproc, "proc_listpids", [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]),
            ("_pidinfo", libproc, "proc_pidinfo", [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]),
            ("_pidpath", libproc, "proc_pidpath", [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]),
        ):
            fn = getattr(lib, name, None)
            if fn is not None:
                fn.argtypes, fn.restype = argtypes, ctypes.c_int
            setattr(self, attr, fn)

    def memory_pressure_level(self) -> int | None:
        val, size = ctypes.c_int(0), ctypes.c_size_t(4)
        rc = self._sysctl(b"kern.memorystatus_vm_pressure_level", ctypes.byref(val), ctypes.byref(size), None, 0)
        return int(val.value) if rc == 0 and size.value == 4 else None

    def list_pids(self) -> list[int]:
        needed = self._listpids(PROC_ALL_PIDS, 0, None, 0)
        buf_size = min(max(needed * 2, 4096), 1024 * 1024) if needed > 0 else 0
        while buf_size:
            buf = ctypes.create_string_buffer(buf_size)
            n = self._listpids(PROC_ALL_PIDS, 0, buf, buf_size)
            if n <= 0:
                return []
            if n < buf_size or buf_size >= 1024 * 1024:
                return [p for p in struct.unpack_from(f"<{n // 4}i", buf.raw, 0) if p > 0]
            buf_size = min(buf_size * 2, 1024 * 1024)
        return []

    def read_process_info(self, pid: int) -> ProcessSnapshot | None:
        buf = ctypes.create_string_buffer(PROC_PIDTASKALLINFO_SIZE)
        if self._pidinfo(pid, PROC_PIDTASKALLINFO, 0, buf, PROC_PIDTASKALLINFO_SIZE) != PROC_PIDTASKALLINFO_SIZE:
            return None
        flags, status, _, pbi_pid, _, uid, _, ruid = struct.unpack_from("<8I", buf.raw, 0)
        if pbi_pid != pid:
            return None
        return ProcessSnapshot(pid, uid, ruid, flags, status, struct.unpack_from("<2Q", buf.raw, 120), sum(struct.unpack_from("<2Q", buf.raw, 152)))

    def read_process_path(self, pid: int) -> str | None:
        buf = ctypes.create_string_buffer(PROC_PIDPATHINFO_MAXSIZE)
        n = self._pidpath(pid, buf, PROC_PIDPATHINFO_MAXSIZE)
        return os.fsdecode(buf.raw[:n]) if n > 0 else None

    def read_responsible_pid(self, pid: int) -> int | None:
        found = self._responsible(pid) if self._responsible is not None else -1
        return int(found) if found > 0 else None

    def send_sigcont(self, pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGCONT)
            return True
        except OSError:
            return False


class MacOsDesktopWakeWatchdog:
    """Sends SIGCONT once per pressure episode when Avibe Desktop stays memory-suspended."""

    def __init__(self, *, bundle: tuple[Path, Path, Path], stopping: Callable[[], bool], probe, owns_service: Callable[[], bool] | None = None, own_uid: int | None = None, own_pid: int | None = None) -> None:
        self._exe, self._contents_prefix, self._runtime_prefix = str(bundle[0]), f"{bundle[1]}{os.sep}", f"{bundle[2]}{os.sep}"
        self._stopping, self._probe = stopping, probe
        self._owns_service = owns_service or runtime.current_process_owns_service_instance
        self._uid, self._pid = (os.getuid() if own_uid is None else own_uid), (os.getpid() if own_pid is None else own_pid)
        self._last_cpu: dict[tuple[int, tuple[int, int]], int] = {}
        self._woken_cpu: dict[tuple[int, tuple[int, int]], int] = {}

    def _is_helper(self, exe: str) -> bool:
        return ".." not in Path(exe).parts and (exe.startswith(_WEBKIT) or (exe.startswith(self._contents_prefix) and not exe.startswith(self._runtime_prefix)))

    def _eligible(self, s: ProcessSnapshot) -> bool:
        return s.pid != self._pid and s.uid == self._uid and s.ruid == self._uid and s.status not in (SSTOP, SZOMB) and (s.flags & (PROC_FLAG_INEXIT | PROC_FLAG_TRACED)) == 0 and (s.flags & PROC_FLAG_PA_SUSP) != 0

    def check(self) -> list[int]:
        if self._stopping() or not self._owns_service():
            return []
        pressure = self._probe.memory_pressure_level()
        if pressure != VM_PRESSURE_NORMAL:
            if pressure is not None:
                self._woken_cpu.clear()
            self._last_cpu.clear()
            return []
        same_user = [s for p in self._probe.list_pids() if (s := self._probe.read_process_info(p)) is not None and s.pid != self._pid and s.uid == self._uid and s.ruid == self._uid and s.status != SZOMB and (s.flags & PROC_FLAG_INEXIT) == 0]
        if not same_user:
            return []
        live_pa = {(s.pid, s.start_time) for s in same_user if (s.flags & PROC_FLAG_PA_SUSP) != 0}
        self._woken_cpu = {k: v for k, v in self._woken_cpu.items() if k in live_pa}
        apps = {s.pid: s for s in same_user if self._probe.read_process_path(s.pid) == self._exe}
        if not apps:
            self._last_cpu.clear()
            return []
        targets = [(False, s, _APP_EXE) for s in apps.values()]
        for s in same_user:
            if s.pid not in apps and self._eligible(s):
                owner = self._probe.read_responsible_pid(s.pid)
                if owner in apps and apps[owner].status != SSTOP and (apps[owner].flags & PROC_FLAG_TRACED) == 0:
                    exe = self._probe.read_process_path(s.pid)
                    if exe and self._is_helper(exe):
                        targets.append((True, s, Path(exe).name))
        targets.sort(key=lambda item: (item[0], item[1].pid))
        next_cpu, woken = {}, []
        for _, s, name in targets:
            if not self._eligible(s):
                continue
            key = (s.pid, s.start_time)
            prev = self._last_cpu.get(key)
            next_cpu[key] = s.cpu_time
            if prev is None or s.cpu_time != prev or self._woken_cpu.get(key) == s.cpu_time:
                continue
            fresh = self._probe.read_process_info(s.pid)
            if fresh is not None and fresh.start_time == s.start_time and self._eligible(fresh) and fresh.cpu_time == prev and self._probe.send_sigcont(s.pid):
                self._woken_cpu[key] = s.cpu_time
                woken.append((s.pid, name))
        self._last_cpu = next_cpu
        if woken:
            logger.info("Woke macOS memory-suspended Avibe Desktop: %s", ", ".join(f"{n}(pid={p})" for p, n in woken))
        return [pid for pid, _ in woken]


def _build_watchdog(stopping: Callable[[], bool]) -> MacOsDesktopWakeWatchdog | None:
    bundle = desktop_app_bundle_from_env()
    try:
        return MacOsDesktopWakeWatchdog(bundle=bundle, stopping=stopping, probe=MacOsWakeProbe()) if bundle else None
    except OSError:
        logger.warning("macOS desktop wake watchdog unavailable", exc_info=True)
        return None


async def watch_macos_desktop_wake(stopping: Callable[[], bool], *, interval: float = CHECK_INTERVAL_SECONDS) -> None:
    if sys.platform != "darwin":
        return
    watchdog = await asyncio.to_thread(_build_watchdog, stopping)
    while watchdog is not None and not stopping():
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(watchdog.check)
        except Exception:
            logger.error("macOS desktop wake watchdog check failed", exc_info=True)
