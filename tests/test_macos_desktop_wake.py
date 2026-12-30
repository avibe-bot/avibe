from __future__ import annotations

import asyncio
import logging
import os
import plistlib
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from core.macos_desktop_wake import (
    AVIBE_DESKTOP_BUNDLE_ID,
    AVIBE_DESKTOP_EXECUTABLE_NAME,
    AVIBE_DESKTOP_TEAM_ID,
    CS_ADHOC,
    CS_PLATFORM_BINARY,
    CS_VALID,
    MIN_STALL_SECONDS,
    PROC_FLAG_INEXIT,
    PROC_FLAG_PA_SUSP,
    PROC_FLAG_TRACED,
    SZOMB,
    VM_PRESSURE_NORMAL,
    CodeSigningInfo,
    DesktopBundle,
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
APP_SIGNING = CodeSigningInfo(
    status=CS_VALID,
    identity=AVIBE_DESKTOP_BUNDLE_ID,
    team_id=AVIBE_DESKTOP_TEAM_ID,
)
WEBKIT_SIGNING = CodeSigningInfo(
    status=CS_VALID | CS_PLATFORM_BINARY,
    identity="com.apple.WebKit.WebContent",
    team_id=None,
)
BUNDLE_HELPER_SIGNING = CodeSigningInfo(
    status=CS_VALID,
    identity=f"{AVIBE_DESKTOP_BUNDLE_ID}.helper",
    team_id=AVIBE_DESKTOP_TEAM_ID,
)


def _make_bundle(tmp_path: Path) -> DesktopBundle:
    bundle_root = tmp_path / "Avibe.app"
    contents = bundle_root / "Contents"
    macos = contents / "MacOS"
    runtime_dir = contents / "Resources" / "runtime"
    helpers = contents / "Helpers"
    macos.mkdir(parents=True)
    runtime_dir.mkdir(parents=True)
    helpers.mkdir(parents=True)
    exe = macos / AVIBE_DESKTOP_EXECUTABLE_NAME
    exe.write_bytes(b"#!/bin/sh\n")
    (helpers / "avibe-helper").write_bytes(b"#!/bin/sh\n")
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump(
            {
                "CFBundleIdentifier": AVIBE_DESKTOP_BUNDLE_ID,
                "CFBundleExecutable": AVIBE_DESKTOP_EXECUTABLE_NAME,
            },
            handle,
        )
    bundle = desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: str(runtime_dir)})
    assert bundle is not None
    return bundle


@dataclass
class FakeProcess:
    snapshot: ProcessSnapshot
    exe_path: str
    signing: CodeSigningInfo | None
    responsible_pid: int | None = None


@dataclass
class FakeProbe:
    pressure: int | None = VM_PRESSURE_NORMAL
    bundle_valid: bool = True
    processes: dict[int, FakeProcess] = field(default_factory=dict)
    woken: list[int] = field(default_factory=list)
    verify_calls: int = 0
    on_verify: object = None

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

    def read_code_signing(self, pid: int) -> CodeSigningInfo | None:
        proc = self.processes.get(pid)
        return proc.signing if proc is not None else None

    def verify_bundle_signature(self, bundle: DesktopBundle) -> bool:
        self.verify_calls += 1
        if callable(self.on_verify):
            self.on_verify()
        return self.bundle_valid

    def send_sigcont(self, pid: int) -> bool:
        self.woken.append(pid)
        return True


def _snap(
    pid: int,
    *,
    ppid: int = 1,
    uid: int = 501,
    ruid: int = 501,
    flags: int = PROC_FLAG_PA_SUSP,
    status: int = 2,
    start_time: tuple[int, int] = (1700000000, 1),
    cpu_time: int = 1000,
) -> ProcessSnapshot:
    return ProcessSnapshot(
        pid=pid,
        ppid=ppid,
        uid=uid,
        ruid=ruid,
        flags=flags,
        status=status,
        start_time=start_time,
        cpu_time=cpu_time,
    )


def _watchdog(
    bundle: DesktopBundle,
    probe: FakeProbe,
    *,
    stopping=lambda: False,
    owns_service=lambda: True,
    own_uid: int = 501,
    own_pid: int = 9999,
    state_path: Path | None = None,
) -> MacOsDesktopWakeWatchdog:
    return MacOsDesktopWakeWatchdog(
        bundle=bundle,
        stopping=stopping,
        probe=probe,
        owns_service=owns_service,
        own_uid=own_uid,
        own_pid=own_pid,
        min_stall_seconds=MIN_STALL_SECONDS,
        state_path=state_path,
    )


def test_desktop_app_bundle_from_env_validates_layout_and_rejects_symlinks(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    assert bundle.bundle_path == (tmp_path / "Avibe.app").resolve()
    assert bundle.executable_path == (tmp_path / "Avibe.app/Contents/MacOS/avibe-desktop").resolve()

    assert desktop_app_bundle_from_env({}) is None
    assert desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: "relative/Contents/Resources/runtime"}) is None
    assert desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: str(tmp_path / "NotApp/Contents/Resources/runtime")}) is None

    if hasattr(os, "symlink"):
        link_app = tmp_path / "Linked.app"
        os.symlink(bundle.bundle_path, link_app)
        assert desktop_app_bundle_from_env({DESKTOP_APP_BUNDLE_DIR_ENV: str(link_app / "Contents/Resources/runtime")}) is None


def test_wakes_main_app_and_own_helpers_once_after_pressure_returns_to_normal(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = _make_bundle(tmp_path)
    helper_exe = str((bundle.contents_dir / "Helpers/avibe-helper").resolve())
    probe = FakeProbe(
        pressure=2,  # WARN
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
            201: FakeProcess(_snap(201, cpu_time=3000), WEBKIT_CONTENT_EXE, WEBKIT_SIGNING, responsible_pid=200),
            202: FakeProcess(_snap(202, ppid=200, cpu_time=2000), helper_exe, BUNDLE_HELPER_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)

    # Under memory pressure: never wakes, never calls codesign.
    assert wd.check(0.0) == []
    assert wd.check(20.0) == []
    assert probe.verify_calls == 0

    # Pressure returns to normal: first observation only records baseline CPU.
    probe.pressure = VM_PRESSURE_NORMAL
    assert wd.check(40.0) == []
    assert probe.woken == []
    assert probe.verify_calls == 0

    # Shorter than MIN_STALL_SECONDS: still waiting.
    assert wd.check(45.0) == []
    assert probe.woken == []

    # After MIN_STALL_SECONDS with zero CPU movement: wakes main app first, then helpers, logging one line.
    with caplog.at_level(logging.INFO, logger="core.macos_desktop_wake"):
        woken = wd.check(55.0)
    assert woken == [200, 201, 202]
    assert probe.woken == [200, 201, 202]
    assert probe.verify_calls == 1
    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) == 1
    assert "bot.avibe.desktop(pid=200)" in info_records[0].message
    assert "com.apple.WebKit.WebContent(pid=201)" in info_records[0].message
    assert "bot.avibe.desktop.helper(pid=202)" in info_records[0].message


def test_persistent_pa_susp_flag_does_not_wake_repeatedly_until_new_pressure_episode(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)

    assert wd.check(0.0) == []
    assert wd.check(15.0) == [200]
    assert probe.woken == [200]

    # PROC_FLAG_PA_SUSP stays set after waking:
    # (a) CPU unchanged -> still no repeat wake.
    assert wd.check(30.0) == []
    assert wd.check(45.0) == []
    # (b) CPU advances (app ran), then sits idle under normal pressure -> still no repeat wake.
    probe.processes[200].snapshot = _snap(200, cpu_time=9000)
    assert wd.check(60.0) == []
    assert wd.check(90.0) == []
    assert wd.check(120.0) == []
    assert probe.woken == [200]
    assert probe.verify_calls == 1

    # A second memory-pressure episode occurs and clears -> now eligible once again.
    probe.pressure = 4  # CRITICAL
    assert wd.check(135.0) == []
    probe.pressure = VM_PRESSURE_NORMAL
    assert wd.check(150.0) == []
    assert wd.check(165.0) == [200]
    assert probe.woken == [200, 200]


def test_moving_cpu_with_stale_pa_susp_is_never_woken(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)

    assert wd.check(0.0) == []
    probe.processes[200].snapshot = _snap(200, cpu_time=5050)
    assert wd.check(15.0) == []
    # Even if it later pauses idly under normal pressure, it was already proven awake in this epoch.
    assert wd.check(30.0) == []
    assert wd.check(45.0) == []
    assert probe.woken == []
    assert probe.verify_calls == 0


def test_debugger_traced_and_manual_sigstop_are_never_woken(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            # User manual SIGSTOP (status=4 SSTOP, no PROC_FLAG_PA_SUSP)
            200: FakeProcess(
                _snap(200, flags=0, status=4, cpu_time=5000),
                str(bundle.executable_path),
                APP_SIGNING,
                responsible_pid=200,
            ),
            # Debugger-traced app that ALSO has stale PROC_FLAG_PA_SUSP
            210: FakeProcess(
                _snap(210, flags=PROC_FLAG_PA_SUSP | PROC_FLAG_TRACED, status=4, cpu_time=5000),
                str(bundle.executable_path),
                APP_SIGNING,
                responsible_pid=210,
            ),
            # Helper owned by the traced app must also stay untouched.
            211: FakeProcess(
                _snap(211, flags=PROC_FLAG_PA_SUSP, cpu_time=1000),
                WEBKIT_CONTENT_EXE,
                WEBKIT_SIGNING,
                responsible_pid=210,
            ),
            # Exiting / zombie
            220: FakeProcess(
                _snap(220, flags=PROC_FLAG_PA_SUSP | PROC_FLAG_INEXIT, cpu_time=5000),
                str(bundle.executable_path),
                APP_SIGNING,
                responsible_pid=220,
            ),
            221: FakeProcess(
                _snap(221, flags=PROC_FLAG_PA_SUSP, status=SZOMB, cpu_time=5000),
                str(bundle.executable_path),
                APP_SIGNING,
                responsible_pid=221,
            ),
        },
    )
    wd = _watchdog(bundle, probe)

    assert wd.check(0.0) == []
    assert wd.check(20.0) == []
    assert probe.woken == []
    assert probe.verify_calls == 0


def test_manual_sigstop_after_prior_recovery_is_preserved_across_service_restart(tmp_path: Path) -> None:
    """A restarted service remembers previously recovered processes so manual SIGSTOP is not overridden."""
    bundle = _make_bundle(tmp_path)
    state_path = tmp_path / "runtime" / "macos-desktop-wake.json"

    # 1. App is suspended by macOS memory pressure and woken once; handled identity is persisted.
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
            201: FakeProcess(_snap(201, cpu_time=3000), WEBKIT_CONTENT_EXE, WEBKIT_SIGNING, responsible_pid=200),
        },
    )
    wd_before = _watchdog(bundle, probe, state_path=state_path)
    assert wd_before.check(0.0) == []
    assert wd_before.check(15.0) == [200, 201]
    assert state_path.is_file()

    # 2. App runs, then user manually sends SIGSTOP (status=4 SSTOP, stale PROC_FLAG_PA_SUSP still set),
    #    and the background service restarts with a fresh watchdog instance.
    probe.processes[200].snapshot = _snap(200, flags=PROC_FLAG_PA_SUSP, status=4, cpu_time=9000)
    probe.processes[201].snapshot = _snap(201, flags=PROC_FLAG_PA_SUSP, status=4, cpu_time=6000)
    wd_after = _watchdog(bundle, probe, state_path=state_path)
    assert wd_after.check(0.0) == []
    assert wd_after.check(15.0) == []
    assert wd_after.check(45.0) == []
    assert probe.woken == [200, 201]  # No new SIGCONT sent after restart.

    # 3. Also works when the app recovered externally (CPU observed moving with stale PROC_FLAG_PA_SUSP)
    #    before manual SIGSTOP + service restart.
    state_path_ext = tmp_path / "runtime" / "macos-desktop-wake-ext.json"
    probe_ext = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            300: FakeProcess(_snap(300, cpu_time=1000), str(bundle.executable_path), APP_SIGNING, responsible_pid=300),
        },
    )
    wd_ext_1 = _watchdog(bundle, probe_ext, state_path=state_path_ext)
    assert wd_ext_1.check(0.0) == []
    probe_ext.processes[300].snapshot = _snap(300, cpu_time=1500)
    assert wd_ext_1.check(15.0) == []
    # Now user sends manual SIGSTOP and service restarts.
    probe_ext.processes[300].snapshot = _snap(300, flags=PROC_FLAG_PA_SUSP, status=4, cpu_time=1500)
    wd_ext_2 = _watchdog(bundle, probe_ext, state_path=state_path_ext)
    assert wd_ext_2.check(0.0) == []
    assert wd_ext_2.check(20.0) == []
    assert probe_ext.woken == []

    # 4. A genuine new memory-pressure episode clears persisted handled state and allows waking once again.
    probe.pressure = 2  # WARN
    assert wd_after.check(60.0) == []
    probe.pressure = VM_PRESSURE_NORMAL
    wd_after_pressure_restart = _watchdog(bundle, probe, state_path=state_path)
    assert wd_after_pressure_restart.check(0.0) == []
    assert wd_after_pressure_restart.check(15.0) == [200, 201]
    assert probe.woken == [200, 201, 200, 201]


def test_corrupt_persisted_state_file_fails_safely(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    state_path = tmp_path / "runtime" / "macos-desktop-wake.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{not valid json", encoding="utf-8")
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe, state_path=state_path)
    assert wd.check(0.0) == []
    assert wd.check(15.0) == [200]


def test_strict_boundary_never_wakes_other_apps_agents_or_unsigned_processes(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    other_app = _make_bundle(tmp_path / "other")
    runtime_python = str((bundle.runtime_dir / "python/bin/python3").resolve())

    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            # Our real app is running fine (not suspended), so helpers are scanned against it.
            200: FakeProcess(_snap(200, flags=0, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
            # Another Avibe.app at a different path (e.g. dev copy)
            301: FakeProcess(_snap(301, cpu_time=100), str(other_app.executable_path), APP_SIGNING, responsible_pid=301),
            # Chrome
            302: FakeProcess(
                _snap(302, cpu_time=100),
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                CodeSigningInfo(CS_VALID, "com.google.Chrome", "EQHXZ8M8AV"),
                responsible_pid=302,
            ),
            # Safari's WebKit helper (responsible to pid 302, not our 200)
            303: FakeProcess(_snap(303, cpu_time=100), WEBKIT_CONTENT_EXE, WEBKIT_SIGNING, responsible_pid=302),
            # Bundled runtime / agent python inheriting responsible_pid=200 must NEVER be woken
            304: FakeProcess(
                _snap(304, ppid=200, cpu_time=100),
                runtime_python,
                CodeSigningInfo(CS_VALID, "org.python.python", AVIBE_DESKTOP_TEAM_ID),
                responsible_pid=200,
            ),
            # Arbitrary agent child inheriting responsible_pid=200
            305: FakeProcess(
                _snap(305, ppid=200, cpu_time=100),
                "/usr/bin/python3",
                CodeSigningInfo(CS_VALID | CS_PLATFORM_BINARY, "com.apple.python3", None),
                responsible_pid=200,
            ),
            # Different UID running our bundle executable
            306: FakeProcess(
                _snap(306, uid=502, ruid=502, cpu_time=100),
                str(bundle.executable_path),
                APP_SIGNING,
                responsible_pid=306,
            ),
            # Ad-hoc signed binary at our path
            307: FakeProcess(
                _snap(307, cpu_time=100),
                str(bundle.executable_path),
                CodeSigningInfo(CS_VALID | CS_ADHOC, AVIBE_DESKTOP_BUNDLE_ID, AVIBE_DESKTOP_TEAM_ID),
                responsible_pid=307,
            ),
            # Wrong team ID at our path
            308: FakeProcess(
                _snap(308, cpu_time=100),
                str(bundle.executable_path),
                CodeSigningInfo(CS_VALID, AVIBE_DESKTOP_BUNDLE_ID, "OTHERTEAM1"),
                responsible_pid=308,
            ),
            # WebKit helper whose responsible_pid explicitly names another app even if ppid=200
            309: FakeProcess(
                _snap(309, ppid=200, cpu_time=100),
                WEBKIT_CONTENT_EXE,
                WEBKIT_SIGNING,
                responsible_pid=302,
            ),
        },
    )
    wd = _watchdog(bundle, probe)

    assert wd.check(0.0) == []
    assert wd.check(20.0) == []
    assert probe.woken == []
    assert probe.verify_calls == 0


def test_wakes_only_suspended_webkit_helper_when_main_app_is_awake(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    probe = FakeProbe(
        pressure=VM_PRESSURE_NORMAL,
        processes={
            200: FakeProcess(_snap(200, flags=0, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
            201: FakeProcess(_snap(201, cpu_time=3000), WEBKIT_CONTENT_EXE, WEBKIT_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)

    assert wd.check(0.0) == []
    assert wd.check(15.0) == [201]
    assert probe.woken == [201]


def test_aborts_wake_when_bundle_signature_fails_or_toctou_changes(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)

    # 1. Invalid bundle seal blocks SIGCONT.
    probe = FakeProbe(
        bundle_valid=False,
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe)
    assert wd.check(0.0) == []
    assert wd.check(15.0) == []
    assert probe.woken == []
    assert probe.verify_calls == 1

    # 2. PID reused (start_time changes) during codesign verification -> aborted.
    probe2 = FakeProbe(
        processes={
            200: FakeProcess(_snap(200, start_time=(1700000000, 1), cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    probe2.on_verify = lambda: setattr(
        probe2.processes[200],
        "snapshot",
        _snap(200, start_time=(1700000999, 9), cpu_time=5000),
    )
    wd2 = _watchdog(bundle, probe2)
    assert wd2.check(0.0) == []
    assert wd2.check(15.0) == []
    assert probe2.woken == []

    # 3. Memory pressure spikes during codesign verification -> aborted.
    probe3 = FakeProbe(
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    probe3.on_verify = lambda: setattr(probe3, "pressure", 2)
    wd3 = _watchdog(bundle, probe3)
    assert wd3.check(0.0) == []
    assert wd3.check(15.0) == []
    assert probe3.woken == []


def test_respects_shutdown_and_service_ownership(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    stopping = False
    owns = True
    probe = FakeProbe(
        processes={
            200: FakeProcess(_snap(200, cpu_time=5000), str(bundle.executable_path), APP_SIGNING, responsible_pid=200),
        },
    )
    wd = _watchdog(bundle, probe, stopping=lambda: stopping, owns_service=lambda: owns)
    assert wd.check(0.0) == []
    owns = False
    assert wd.check(15.0) == []
    owns = True
    stopping = True
    assert wd.check(30.0) == []
    assert probe.woken == []


def test_watch_macos_desktop_wake_exits_without_bundle_or_off_darwin(monkeypatch) -> None:
    monkeypatch.delenv(DESKTOP_APP_BUNDLE_DIR_ENV, raising=False)
    asyncio.run(watch_macos_desktop_wake(lambda: False, interval=0.01))

    monkeypatch.setattr(sys, "platform", "linux")
    asyncio.run(watch_macos_desktop_wake(lambda: False, interval=0.01))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native kernel probes")
def test_macos_native_probe_reads_pressure_and_self_metadata() -> None:
    probe = MacOsWakeProbe()
    pressure = probe.memory_pressure_level()
    assert pressure in (1, 2, 4)

    own_pid = os.getpid()
    assert own_pid in probe.list_pids()

    snap = probe.read_process_info(own_pid)
    assert snap is not None
    assert snap.pid == own_pid
    assert snap.uid == os.getuid()
    assert snap.ruid == os.getuid()
    assert snap.cpu_time > 0

    exe_path = probe.read_process_path(own_pid)
    assert exe_path is not None and Path(exe_path).is_file()

    signing = probe.read_code_signing(own_pid)
    assert signing is not None
    assert (signing.status & CS_VALID) != 0


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native codesign verification")
def test_macos_native_codesign_rejects_unsigned_temp_bundle(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    probe = MacOsWakeProbe()
    assert probe.verify_bundle_signature(bundle) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native SIGSTOP/SIGCONT kernel test")
def test_macos_native_real_sigstop_not_woken_and_injected_pa_susp_wakes_disposable_child(tmp_path: Path) -> None:
    """Exercise real libproc, sysctl, SIGSTOP, and SIGCONT on a disposable child process.

    Setting kernel PROC_FLAG_PA_SUSP (0x1000) natively requires genuine swap
    exhaustion (`no_paging_space_action`), which cannot be provoked safely on a
    hosted runner. This test proves:
    1. A real `SIGSTOP`ped child has frozen CPU and no `PROC_FLAG_PA_SUSP`, so
       the watchdog refuses to wake it.
    2. When `PROC_FLAG_PA_SUSP` is injected onto the real `proc_pidinfo` reading
       of that stopped child, the watchdog delivers a real `SIGCONT`, the child
       resumes executing (`status` returns from `SSTOP` and CPU time advances),
       and subsequent checks do not wake it again even while `PROC_FLAG_PA_SUSP`
       remains set.
    """
    real_probe = MacOsWakeProbe()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(0.02)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Wait until the child is running and accumulating CPU time.
        deadline = time.monotonic() + 5.0
        child_path = None
        while time.monotonic() < deadline:
            snap = real_probe.read_process_info(child.pid)
            child_path = real_probe.read_process_path(child.pid)
            if snap is not None and snap.cpu_time > 0 and child_path:
                break
            time.sleep(0.02)
        assert child_path is not None

        resolved_exe = Path(child_path).resolve(strict=True)
        fake_bundle = DesktopBundle(
            bundle_path=tmp_path / "Avibe.app",
            executable_path=resolved_exe,
            contents_dir=tmp_path / "Avibe.app" / "Contents",
            runtime_dir=tmp_path / "Avibe.app" / "Contents" / "Resources" / "runtime",
        )

        # Pause the disposable child with a real POSIX SIGSTOP.
        os.kill(child.pid, signal.SIGSTOP)
        deadline = time.monotonic() + 5.0
        stopped_snap = None
        while time.monotonic() < deadline:
            s = real_probe.read_process_info(child.pid)
            if s is not None and s.status == 4:  # SSTOP
                stopped_snap = s
                break
            time.sleep(0.02)
        assert stopped_snap is not None
        assert (stopped_snap.flags & PROC_FLAG_PA_SUSP) == 0

        inject_pa_susp = False
        sent_signals: list[int] = []

        class _TestChildProbe:
            def memory_pressure_level(self) -> int | None:
                # Use the real kernel sysctl; only fall back to NORMAL if a busy
                # hosted runner happens to be under transient warn pressure.
                level = real_probe.memory_pressure_level()
                assert level in (1, 2, 4)
                return VM_PRESSURE_NORMAL

            def list_pids(self) -> list[int]:
                return [child.pid]

            def read_process_info(self, pid: int) -> ProcessSnapshot | None:
                snap = real_probe.read_process_info(pid)
                if snap is None or not inject_pa_susp or pid != child.pid:
                    return snap
                return snap._replace(flags=snap.flags | PROC_FLAG_PA_SUSP)

            def read_process_path(self, pid: int) -> str | None:
                return real_probe.read_process_path(pid)

            def read_responsible_pid(self, pid: int) -> int | None:
                return real_probe.read_responsible_pid(pid)

            def read_code_signing(self, pid: int) -> CodeSigningInfo | None:
                assert real_probe.read_code_signing(pid) is not None
                return APP_SIGNING

            def verify_bundle_signature(self, bundle: DesktopBundle) -> bool:
                return bundle == fake_bundle

            def send_sigcont(self, pid: int) -> bool:
                sent_signals.append(pid)
                return real_probe.send_sigcont(pid)

        wd = MacOsDesktopWakeWatchdog(
            bundle=fake_bundle,
            stopping=lambda: False,
            probe=_TestChildProbe(),
            owns_service=lambda: True,
            min_stall_seconds=0.05,
        )

        # 1. Plain SIGSTOP without PROC_FLAG_PA_SUSP is NEVER woken.
        assert wd.check(0.0) == []
        assert wd.check(1.0) == []
        assert sent_signals == []
        still_stopped = real_probe.read_process_info(child.pid)
        assert still_stopped is not None and still_stopped.status == 4

        # 2. With PROC_FLAG_PA_SUSP present and frozen CPU, watchdog sends ONE real SIGCONT.
        inject_pa_susp = True
        assert wd.check(2.0) == []
        assert wd.check(3.0) == [child.pid]
        assert sent_signals == [child.pid]

        # Verify the real child actually resumed and accumulated CPU time again.
        cpu_before = still_stopped.cpu_time
        resumed = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = real_probe.read_process_info(child.pid)
            if cur is not None and cur.status != 4 and cur.cpu_time > cpu_before:
                resumed = True
                break
            time.sleep(0.02)
        assert resumed is True

        # 3. Even while PROC_FLAG_PA_SUSP stays set, subsequent checks never re-wake it.
        assert wd.check(4.0) == []
        assert wd.check(5.0) == []
        assert sent_signals == [child.pid]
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
