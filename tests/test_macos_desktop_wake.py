from __future__ import annotations

import asyncio
import logging
import os
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from core import macos_desktop_wake
from core.macos_desktop_wake import (
    PROC_FLAG_INEXIT,
    PROC_FLAG_PA_SUSP,
    PROC_FLAG_TRACED,
    SSTOP,
    SZOMB,
    VM_PRESSURE_NORMAL,
    MacOsDesktopWakeWatchdog,
    MacOsWakeProbe,
    ProcessSnapshot,
    desktop_app_bundle_from_env,
    watch_macos_desktop_wake,
)
from vibe.desktop_runtime import DESKTOP_APP_BUNDLE_DIR_ENV

WEBKIT_CONTENT_EXE = (
    "/System/Volumes/Preboot/Cryptexes/OS/System/Library/Frameworks/WebKit.framework/"
    "Versions/A/XPCServices/com.apple.WebKit.WebContent.xpc/Contents/MacOS/com.apple.WebKit.WebContent"
)


def _make_bundle(tmp_path: Path) -> tuple[Path, Path, Path]:
    macos = tmp_path / "Avibe.app/Contents/MacOS"
    runtime_dir = tmp_path / "Avibe.app/Contents/Resources/runtime"
    helpers = tmp_path / "Avibe.app/Contents/Helpers"
    macos.mkdir(parents=True)
    runtime_dir.mkdir(parents=True)
    helpers.mkdir(parents=True)
    (macos / "avibe-desktop").write_bytes(b"#!/bin/sh\n")
    (helpers / "avibe-helper").write_bytes(b"#!/bin/sh\n")
    bundle = desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: str(runtime_dir)})
    assert bundle is not None
    return bundle


@dataclass
class FakeProcess:
    snapshot: ProcessSnapshot
    exe_path: str
    responsible_pid: int | None = None


@dataclass
class FakeProbe:
    pressure: int | None = VM_PRESSURE_NORMAL
    processes: dict[int, FakeProcess] = field(default_factory=dict)
    woken: list[int] = field(default_factory=list)

    def memory_pressure_level(self) -> int | None:
        return self.pressure

    def list_pids(self) -> list[int]:
        return list(self.processes)

    def read_process_info(self, pid: int) -> ProcessSnapshot | None:
        proc = self.processes.get(pid)
        return proc.snapshot if proc is not None else None

    def read_process_path(self, pid: int) -> str | None:
        proc = self.processes.get(pid)
        return proc.exe_path if proc is not None else None

    def read_responsible_pid(self, pid: int) -> int | None:
        proc = self.processes.get(pid)
        return proc.responsible_pid if proc is not None else None

    def send_sigcont(self, pid: int) -> bool:
        self.woken.append(pid)
        return True


def _snap(
    pid: int,
    *,
    uid: int = 501,
    ruid: int = 501,
    flags: int = PROC_FLAG_PA_SUSP,
    status: int = 2,
    start_time: tuple[int, int] = (1700000000, 1),
    cpu_time: int = 1000,
) -> ProcessSnapshot:
    return ProcessSnapshot(pid, uid, ruid, flags, status, start_time, cpu_time)


def _watchdog(bundle: tuple[Path, Path, Path], probe: FakeProbe, *, stopping=lambda: False, owns_service=lambda: True) -> MacOsDesktopWakeWatchdog:
    return MacOsDesktopWakeWatchdog(
        bundle=bundle,
        stopping=stopping,
        probe=probe,
        owns_service=owns_service,
        own_uid=501,
        own_pid=9999,
    )


def test_desktop_app_bundle_from_env_validates_layout(tmp_path: Path) -> None:
    exe, _, _ = _make_bundle(tmp_path)
    assert exe == (tmp_path / "Avibe.app/Contents/MacOS/avibe-desktop").resolve()
    assert desktop_app_bundle_from_env({}) is None
    assert desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: "relative/Contents/Resources/runtime"}) is None
    assert desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: str(tmp_path / "NotApp/Contents/Resources/runtime")}) is None


def test_wakes_app_and_helpers_once_per_pressure_episode_without_log_spam(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = _make_bundle(tmp_path)
    exe, contents, _ = bundle
    helper_exe = str((contents / "Helpers/avibe-helper").resolve())
    probe = FakeProbe(
        pressure=2,  # WARN
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(exe), responsible_pid=200),
            201: FakeProcess(_snap(201, cpu_time=3000), WEBKIT_CONTENT_EXE, responsible_pid=200),
            202: FakeProcess(_snap(202, cpu_time=2000), helper_exe, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)

    # Under memory pressure: never wakes.
    assert wd.check() == []
    assert wd.check() == []

    # Pressure returns to normal: first look records baseline CPU, second look wakes main app then helpers.
    probe.pressure = VM_PRESSURE_NORMAL
    assert wd.check() == []
    with caplog.at_level(logging.INFO, logger="core.macos_desktop_wake"):
        assert wd.check() == [200, 201, 202]
    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) == 1
    assert "avibe-desktop(pid=200)" in info_records[0].message
    assert "com.apple.WebKit.WebContent(pid=201)" in info_records[0].message
    assert "avibe-helper(pid=202)" in info_records[0].message

    # Quiet helpers keep PROC_FLAG_PA_SUSP with unchanged CPU after waking -> no repeat signal or log spam.
    assert wd.check() == []
    assert wd.check() == []
    assert probe.woken == [200, 201, 202]

    # Once a recovered process advances CPU and later stalls again (even if the second pressure spike
    # happened between 60s polls), recovery re-arms at the new CPU value.
    probe.processes[200].snapshot = _snap(200, cpu_time=9000)
    assert wd.check() == []
    assert wd.check() == [200]
    assert wd.check() == []
    assert probe.woken == [200, 201, 202, 200]

    # A new observed memory-pressure episode also clears _woken_cpu so a process stuck at the same CPU wakes again.
    probe.pressure = 4  # CRITICAL
    assert wd.check() == []
    probe.pressure = VM_PRESSURE_NORMAL
    assert wd.check() == []
    assert wd.check() == [200, 201, 202]
    assert probe.woken == [200, 201, 202, 200, 200, 201, 202]


def test_excludes_manual_sstop_traced_other_apps_other_uid_and_agent_subprocesses(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    exe, _, runtime_dir = bundle
    other_exe, _, _ = _make_bundle(tmp_path / "other")
    runtime_python = str((runtime_dir / "python/bin/python3").resolve())
    probe = FakeProbe(
        processes={
            200: FakeProcess(_snap(200, flags=0, cpu_time=5000), str(exe), responsible_pid=200),
            205: FakeProcess(_snap(205, flags=PROC_FLAG_PA_SUSP, status=SSTOP), str(exe), responsible_pid=205),
            206: FakeProcess(_snap(206, flags=PROC_FLAG_PA_SUSP), WEBKIT_CONTENT_EXE, responsible_pid=205),
            210: FakeProcess(_snap(210, flags=PROC_FLAG_PA_SUSP | PROC_FLAG_TRACED), str(exe), responsible_pid=210),
            211: FakeProcess(_snap(211, flags=PROC_FLAG_PA_SUSP), WEBKIT_CONTENT_EXE, responsible_pid=210),
            220: FakeProcess(_snap(220, flags=PROC_FLAG_PA_SUSP | PROC_FLAG_INEXIT), str(exe), responsible_pid=220),
            221: FakeProcess(_snap(221, flags=PROC_FLAG_PA_SUSP, status=SZOMB), str(exe), responsible_pid=221),
            301: FakeProcess(_snap(301), str(other_exe), responsible_pid=301),
            302: FakeProcess(_snap(302), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", responsible_pid=302),
            303: FakeProcess(_snap(303), WEBKIT_CONTENT_EXE, responsible_pid=302),
            304: FakeProcess(_snap(304, uid=502, ruid=502), str(exe), responsible_pid=304),
            305: FakeProcess(_snap(305), runtime_python, responsible_pid=200),
            306: FakeProcess(_snap(306), "/usr/bin/python3", responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)
    assert wd.check() == []
    assert wd.check() == []
    assert probe.woken == []


def test_respects_shutdown_ownership_and_offloads_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _make_bundle(tmp_path)
    probe = FakeProbe(processes={200: FakeProcess(_snap(200), str(bundle[0]), responsible_pid=200)})
    assert _watchdog(bundle, probe, stopping=lambda: True).check() == []
    assert _watchdog(bundle, probe, owns_service=lambda: False).check() == []

    monkeypatch.delenv(DESKTOP_APP_BUNDLE_DIR_ENV, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def _recording_to_thread(func, *args, **kwargs):
        calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _recording_to_thread)
    asyncio.run(watch_macos_desktop_wake(lambda: False, interval=0.01))
    assert calls == [macos_desktop_wake._build_watchdog]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native kernel probes")
def test_macos_native_probe_reads_pressure_and_self_metadata() -> None:
    probe = MacOsWakeProbe()
    assert probe.memory_pressure_level() in (1, 2, 4)
    own_pid = os.getpid()
    assert own_pid in probe.list_pids()
    snap = probe.read_process_info(own_pid)
    assert snap is not None and snap.pid == own_pid and snap.uid == os.getuid() and snap.cpu_time > 0
    exe_path = probe.read_process_path(own_pid)
    assert exe_path is not None and Path(exe_path).is_file()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native SIGSTOP exclusion test")
def test_macos_native_real_sigstop_is_never_woken_even_with_stale_pa_susp(tmp_path: Path) -> None:
    real_probe = MacOsWakeProbe()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(0.05)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        child_path = None
        while time.monotonic() < deadline and not child_path:
            child_path = real_probe.read_process_path(child.pid)
            time.sleep(0.02)
        assert child_path is not None
        fake_bundle = (Path(child_path), tmp_path / "Avibe.app/Contents", tmp_path / "Avibe.app/Contents/Resources/runtime")

        os.kill(child.pid, signal.SIGSTOP)
        deadline = time.monotonic() + 5.0
        stopped = None
        while time.monotonic() < deadline:
            s = real_probe.read_process_info(child.pid)
            if s is not None and s.status == SSTOP:
                stopped = s
                break
            time.sleep(0.02)
        assert stopped is not None and (stopped.flags & PROC_FLAG_PA_SUSP) == 0

        inject_stale = False
        sent: list[int] = []

        class _StoppedChildProbe:
            def memory_pressure_level(self) -> int | None:
                assert real_probe.memory_pressure_level() in (1, 2, 4)
                return VM_PRESSURE_NORMAL
            def list_pids(self) -> list[int]:
                return [child.pid]
            def read_process_info(self, pid: int) -> ProcessSnapshot | None:
                s = real_probe.read_process_info(pid)
                return s._replace(flags=s.flags | PROC_FLAG_PA_SUSP) if (s and inject_stale and pid == child.pid) else s
            def read_process_path(self, pid: int) -> str | None:
                return real_probe.read_process_path(pid)
            def read_responsible_pid(self, pid: int) -> int | None:
                return real_probe.read_responsible_pid(pid)
            def send_sigcont(self, pid: int) -> bool:
                sent.append(pid)
                return real_probe.send_sigcont(pid)

        wd = MacOsDesktopWakeWatchdog(bundle=fake_bundle, stopping=lambda: False, probe=_StoppedChildProbe(), owns_service=lambda: True)
        assert wd.check() == []
        assert wd.check() == []
        inject_stale = True
        assert wd.check() == []
        assert wd.check() == []
        assert sent == []
        still = real_probe.read_process_info(child.pid)
        assert still is not None and still.status == SSTOP
    finally:
        try:
            os.kill(child.pid, signal.SIGCONT)
        except OSError:
            pass
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native SIGCONT delivery test")
def test_macos_native_injected_pa_susp_on_non_sstop_child_delivers_sigcont_once(tmp_path: Path) -> None:
    real_probe = MacOsWakeProbe()
    child_code = (
        "import signal\n"
        "signal.signal(signal.SIGCONT, lambda s, f: print('WOKEN', flush=True))\n"
        "print('READY', flush=True)\n"
        "while True:\n"
        "    signal.pause()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-u", "-c", child_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    def _read_line_bounded(stream, timeout: float = 5.0) -> str:
        ready, _, _ = select.select([stream], [], [], timeout)
        assert ready, f"timed out waiting {timeout}s for child marker"
        return stream.readline().strip()

    try:
        assert child.stdout is not None
        assert _read_line_bounded(child.stdout) == "READY"
        deadline = time.monotonic() + 5.0
        prev_cpu: int | None = None
        settled = False
        while time.monotonic() < deadline:
            cur = real_probe.read_process_info(child.pid)
            if cur is not None and cur.status != SSTOP and prev_cpu is not None and cur.cpu_time == prev_cpu:
                settled = True
                break
            prev_cpu = cur.cpu_time if cur is not None else None
            time.sleep(0.05)
        assert settled
        child_path = real_probe.read_process_path(child.pid)
        assert child_path is not None
        fake_bundle = (Path(child_path), tmp_path / "Avibe.app/Contents", tmp_path / "Avibe.app/Contents/Resources/runtime")
        sent: list[int] = []

        class _PausedChildProbe:
            def memory_pressure_level(self) -> int | None:
                assert real_probe.memory_pressure_level() in (1, 2, 4)
                return VM_PRESSURE_NORMAL
            def list_pids(self) -> list[int]:
                return [child.pid]
            def read_process_info(self, pid: int) -> ProcessSnapshot | None:
                s = real_probe.read_process_info(pid)
                return s._replace(flags=s.flags | PROC_FLAG_PA_SUSP) if (s and pid == child.pid) else s
            def read_process_path(self, pid: int) -> str | None:
                return real_probe.read_process_path(pid)
            def read_responsible_pid(self, pid: int) -> int | None:
                return real_probe.read_responsible_pid(pid)
            def send_sigcont(self, pid: int) -> bool:
                sent.append(pid)
                return real_probe.send_sigcont(pid)

        wd = MacOsDesktopWakeWatchdog(bundle=fake_bundle, stopping=lambda: False, probe=_PausedChildProbe(), owns_service=lambda: True)
        assert wd.check() == []
        assert wd.check() == [child.pid]
        assert _read_line_bounded(child.stdout) == "WOKEN"
        # CPU advanced while handling SIGCONT, so the immediate next check does not send another signal.
        assert wd.check() == []
        assert sent == [child.pid]
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
