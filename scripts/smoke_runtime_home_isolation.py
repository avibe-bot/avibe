#!/usr/bin/env python3
"""Hosted multi-home runtime isolation smoke harness.

Proves on macOS and Linux that vibe/runtime.py's _process_home_matches_current
isolates `vibe stop` and `vibe restart` across distinct AVIBE_HOME directories
sharing the same runner user and HOME:

  1. `vibe stop` in Home A stops exactly A's service and UI, leaving B running
     (verified by PID files, `ps`, `lsof` on B's port, and `/ready` + `/health`).
  2. `vibe restart` in Home B replaces exactly B's service and UI with new PIDs,
     leaving A stopped.
  3. A stale PID file in a third Home C (both a dead PID and a cross-home stale
     `vibe.pid` naming B's live service PID) does not make `vibe stop` touch A
     or B.
  4. `vibe stop` in an empty fourth Home D (no service) exits cleanly without
     touching A or B.

Writes strictly closed-field JSON evidence (booleans, integer counts/exit codes,
and the closed platform enum) to EVIDENCE_PATH.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ALLOWED_PLATFORMS = frozenset({"darwin", "linux"})

BOOL_EVIDENCE_KEYS = frozenset(
    {
        "ok",
        "step_1_stop_a_isolated",
        "step_2_restart_b_isolated",
        "step_3_stale_pid_third_home_isolated",
        "step_4_stop_empty_home_clean",
        "setup_homes_started",
        "setup_distinct_initial_pids",
        "step_1_a_stopped",
        "step_1_a_pid_files_cleared",
        "step_1_b_pids_unchanged_ps",
        "step_1_b_listener_unchanged_lsof",
        "step_1_b_ready_ok",
        "step_2_restart_b_succeeded",
        "step_2_b_pids_replaced",
        "step_2_b_new_pids_alive_ps",
        "step_2_b_listener_alive_lsof",
        "step_2_b_ready_ok",
        "step_2_a_remained_stopped",
        "step_3_a_restarted",
        "step_3_dead_stale_pid_files_cleared",
        "step_3_dead_stale_left_a_and_b_intact",
        "step_3_cross_home_stale_left_a_and_b_intact",
        "step_4_left_a_and_b_intact",
        "cleanup_a_stopped",
        "cleanup_b_stopped",
    }
)

INT_EVIDENCE_KEYS = frozenset(
    {
        "schema_version",
        "step_1_stop_a_rc",
        "step_2_restart_b_rc",
        "step_3_dead_stale_stop_rc",
        "step_4_empty_home_stop_rc",
        "cleanup_signal_refused_count",
        "cleanup_unverified_live_count",
        "assertions_passed_count",
        "assertions_total_count",
    }
)

CLOSED_EVIDENCE_KEYS = frozenset({"platform"}) | BOOL_EVIDENCE_KEYS | INT_EVIDENCE_KEYS

_SAFE_PASSTHROUGH_ENV = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "USER",
    "LOGNAME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "VIRTUAL_ENV",
)

_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(frozen=True)
class HomeSnapshot:
    service_pid: int | None
    ui_pid: int | None
    service_lstart: str | None
    ui_lstart: str | None
    listening_pids: frozenset[int]
    ready_ok: bool


@dataclass(frozen=True)
class RecordedProcess:
    pid: int
    lstart: str | None
    cmdline: tuple[str, ...] | None
    avibe_home: Path
    verified: bool = True


def validate_closed_evidence(evidence: dict[str, object]) -> None:
    """Fail closed unless evidence contains only the closed schema of bools, ints, and platform."""
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be a dict")
    keys = set(evidence)
    if keys != CLOSED_EVIDENCE_KEYS:
        missing = sorted(CLOSED_EVIDENCE_KEYS - keys)
        extra = sorted(keys - CLOSED_EVIDENCE_KEYS)
        raise ValueError(f"closed evidence key mismatch: missing={missing} extra={extra}")
    if evidence["platform"] not in ALLOWED_PLATFORMS:
        raise ValueError(f"unsupported platform value: {evidence['platform']!r}")
    for key in BOOL_EVIDENCE_KEYS:
        if type(evidence[key]) is not bool:
            raise ValueError(f"evidence[{key!r}] must be bool, got {type(evidence[key]).__name__}")
    for key in INT_EVIDENCE_KEYS:
        if type(evidence[key]) is not int:
            raise ValueError(f"evidence[{key!r}] must be int, got {type(evidence[key]).__name__}")


def evaluate_evidence(checks: dict[str, object], *, platform_name: str) -> dict[str, object]:
    """Compute top-level verdicts from raw step observations and validate closed fields."""
    setup_homes_started = bool(checks.get("setup_homes_started", False))
    setup_distinct_initial_pids = bool(checks.get("setup_distinct_initial_pids", False))

    step_1_stop_a_rc = int(checks.get("step_1_stop_a_rc", -1))
    step_1_a_stopped = bool(checks.get("step_1_a_stopped", False))
    step_1_a_pid_files_cleared = bool(checks.get("step_1_a_pid_files_cleared", False))
    step_1_b_pids_unchanged_ps = bool(checks.get("step_1_b_pids_unchanged_ps", False))
    step_1_b_listener_unchanged_lsof = bool(checks.get("step_1_b_listener_unchanged_lsof", False))
    step_1_b_ready_ok = bool(checks.get("step_1_b_ready_ok", False))
    step_1 = (
        setup_homes_started
        and setup_distinct_initial_pids
        and step_1_stop_a_rc == 0
        and step_1_a_stopped
        and step_1_a_pid_files_cleared
        and step_1_b_pids_unchanged_ps
        and step_1_b_listener_unchanged_lsof
        and step_1_b_ready_ok
    )

    step_2_restart_b_rc = int(checks.get("step_2_restart_b_rc", -1))
    step_2_restart_b_succeeded = bool(checks.get("step_2_restart_b_succeeded", False))
    step_2_b_pids_replaced = bool(checks.get("step_2_b_pids_replaced", False))
    step_2_b_new_pids_alive_ps = bool(checks.get("step_2_b_new_pids_alive_ps", False))
    step_2_b_listener_alive_lsof = bool(checks.get("step_2_b_listener_alive_lsof", False))
    step_2_b_ready_ok = bool(checks.get("step_2_b_ready_ok", False))
    step_2_a_remained_stopped = bool(checks.get("step_2_a_remained_stopped", False))
    step_2 = (
        step_1
        and step_2_restart_b_rc == 0
        and step_2_restart_b_succeeded
        and step_2_b_pids_replaced
        and step_2_b_new_pids_alive_ps
        and step_2_b_listener_alive_lsof
        and step_2_b_ready_ok
        and step_2_a_remained_stopped
    )

    step_3_a_restarted = bool(checks.get("step_3_a_restarted", False))
    step_3_dead_stale_stop_rc = int(checks.get("step_3_dead_stale_stop_rc", -1))
    step_3_dead_stale_pid_files_cleared = bool(checks.get("step_3_dead_stale_pid_files_cleared", False))
    step_3_dead_stale_left_a_and_b_intact = bool(checks.get("step_3_dead_stale_left_a_and_b_intact", False))
    step_3_cross_home_stale_left_a_and_b_intact = bool(
        checks.get("step_3_cross_home_stale_left_a_and_b_intact", False)
    )
    step_3 = (
        step_2
        and step_3_a_restarted
        and step_3_dead_stale_stop_rc == 0
        and step_3_dead_stale_pid_files_cleared
        and step_3_dead_stale_left_a_and_b_intact
        and step_3_cross_home_stale_left_a_and_b_intact
    )

    step_4_empty_home_stop_rc = int(checks.get("step_4_empty_home_stop_rc", -1))
    step_4_left_a_and_b_intact = bool(checks.get("step_4_left_a_and_b_intact", False))
    step_4 = step_3 and step_4_empty_home_stop_rc == 0 and step_4_left_a_and_b_intact

    cleanup_a_stopped = bool(checks.get("cleanup_a_stopped", False))
    cleanup_b_stopped = bool(checks.get("cleanup_b_stopped", False))
    cleanup_signal_refused_count = int(checks.get("cleanup_signal_refused_count", 0))
    cleanup_unverified_live_count = int(checks.get("cleanup_unverified_live_count", 0))

    passed_count = sum(1 for item in (step_1, step_2, step_3, step_4) if item)
    ok = (
        step_1
        and step_2
        and step_3
        and step_4
        and cleanup_a_stopped
        and cleanup_b_stopped
        and cleanup_unverified_live_count == 0
    )

    evidence: dict[str, object] = {
        "schema_version": 1,
        "platform": platform_name,
        "ok": ok,
        "step_1_stop_a_isolated": step_1,
        "step_2_restart_b_isolated": step_2,
        "step_3_stale_pid_third_home_isolated": step_3,
        "step_4_stop_empty_home_clean": step_4,
        "setup_homes_started": setup_homes_started,
        "setup_distinct_initial_pids": setup_distinct_initial_pids,
        "step_1_stop_a_rc": step_1_stop_a_rc,
        "step_1_a_stopped": step_1_a_stopped,
        "step_1_a_pid_files_cleared": step_1_a_pid_files_cleared,
        "step_1_b_pids_unchanged_ps": step_1_b_pids_unchanged_ps,
        "step_1_b_listener_unchanged_lsof": step_1_b_listener_unchanged_lsof,
        "step_1_b_ready_ok": step_1_b_ready_ok,
        "step_2_restart_b_rc": step_2_restart_b_rc,
        "step_2_restart_b_succeeded": step_2_restart_b_succeeded,
        "step_2_b_pids_replaced": step_2_b_pids_replaced,
        "step_2_b_new_pids_alive_ps": step_2_b_new_pids_alive_ps,
        "step_2_b_listener_alive_lsof": step_2_b_listener_alive_lsof,
        "step_2_b_ready_ok": step_2_b_ready_ok,
        "step_2_a_remained_stopped": step_2_a_remained_stopped,
        "step_3_a_restarted": step_3_a_restarted,
        "step_3_dead_stale_stop_rc": step_3_dead_stale_stop_rc,
        "step_3_dead_stale_pid_files_cleared": step_3_dead_stale_pid_files_cleared,
        "step_3_dead_stale_left_a_and_b_intact": step_3_dead_stale_left_a_and_b_intact,
        "step_3_cross_home_stale_left_a_and_b_intact": step_3_cross_home_stale_left_a_and_b_intact,
        "step_4_empty_home_stop_rc": step_4_empty_home_stop_rc,
        "step_4_left_a_and_b_intact": step_4_left_a_and_b_intact,
        "cleanup_a_stopped": cleanup_a_stopped,
        "cleanup_b_stopped": cleanup_b_stopped,
        "cleanup_signal_refused_count": cleanup_signal_refused_count,
        "cleanup_unverified_live_count": cleanup_unverified_live_count,
        "assertions_passed_count": passed_count,
        "assertions_total_count": 4,
    }
    validate_closed_evidence(evidence)
    return evidence


def allocate_distinct_ports(count: int = 2) -> list[int]:
    """Bind ephemeral loopback sockets simultaneously to obtain distinct free ports."""
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    if len(set(ports)) != count:
        raise RuntimeError(f"failed to allocate {count} distinct ports: {ports}")
    return ports


def build_isolated_env(*, avibe_home: Path, runner_home: Path, tmp_dir: Path) -> dict[str, str]:
    """Build a sanitized environment targeting only avibe_home under runner_home."""
    env: dict[str, str] = {}
    for key in _SAFE_PASSTHROUGH_ENV:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.update(
        {
            "HOME": str(runner_home),
            "AVIBE_HOME": str(avibe_home),
            "XDG_CONFIG_HOME": str(runner_home / ".config"),
            "XDG_DATA_HOME": str(runner_home / ".local" / "share"),
            "XDG_CACHE_HOME": str(runner_home / ".cache"),
            "XDG_STATE_HOME": str(runner_home / ".local" / "state"),
            "TMPDIR": str(tmp_dir),
            "PYTHONPATH": str(REPO_ROOT),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
            "VIBE_ASKILL_AUTO_UPDATE": "0",
            "VIBE_INSTALL_SKIP_ASKILL": "1",
        }
    )
    return env


def _write_config_in_isolated_process(*, port: int) -> None:
    """Persist a credential-free, hub-disabled V2Config into the active AVIBE_HOME."""
    from config.v2_config import V2Config

    avibe_home = os.environ.get("AVIBE_HOME")
    if not avibe_home:
        raise RuntimeError("AVIBE_HOME must be set before seeding config")
    cfg = V2Config.default()
    cfg.ui.setup_host = "127.0.0.1"
    cfg.ui.setup_port = port
    cfg.ui.open_browser = False
    cfg.model_hub.enabled = False
    cfg.model_hub.runtime_default_applied = True
    cfg.update.auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.update.model_hub_engine_auto_update = False
    cfg.save(Path(avibe_home) / "config" / "config.json")


def seed_home_config(avibe_home: Path, *, port: int, runner_home: Path, tmp_dir: Path) -> None:
    """Seed V2Config inside a subprocess with isolated HOME and AVIBE_HOME."""
    env = build_isolated_env(avibe_home=avibe_home, runner_home=runner_home, tmp_dir=tmp_dir)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--seed-config-port", str(port)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"seed_home_config failed ({result.returncode}): {result.stderr.strip()}")


def read_pid_file(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        pid = int(raw.splitlines()[0].strip())
    except ValueError:
        return None
    return pid if pid > 0 else None


def ps_pid_alive(pid: int) -> bool:
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "pid="],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        return False
    return result.stdout.strip() == str(pid)


def ps_pid_lstart(pid: int) -> str | None:
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        return None
    text = result.stdout.strip()
    return text or None


def lsof_listening_pids(port: int) -> frozenset[int]:
    lsof_bin = shutil.which("lsof")
    if not lsof_bin:
        raise RuntimeError("lsof is required on the runner to verify listening sockets")
    result = subprocess.run(
        [lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"lsof exited {result.returncode}: {result.stderr.strip()}")
    pids: set[int] = set()
    for line in result.stdout.splitlines():
        token = line.strip()
        if token.isdigit():
            pids.add(int(token))
    return frozenset(pids)


def probe_http_ready(port: int) -> bool:
    for path, check in (
        ("/ready", lambda data: isinstance(data, dict) and data.get("ready") is True),
        ("/health", lambda data: isinstance(data, dict) and data.get("status") == "ok"),
    ):
        url = f"http://127.0.0.1:{port}{path}"
        try:
            with _HTTP_OPENER.open(url, timeout=3.0) as resp:
                if resp.status != 200:
                    return False
                payload = json.loads(resp.read().decode("utf-8"))
                if not check(payload):
                    return False
        except (urllib.error.URLError, OSError, ValueError):
            return False
    return True


def snapshot_home(avibe_home: Path, *, port: int) -> HomeSnapshot:
    svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
    ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
    return HomeSnapshot(
        service_pid=svc_pid,
        ui_pid=ui_pid,
        service_lstart=ps_pid_lstart(svc_pid) if svc_pid else None,
        ui_lstart=ps_pid_lstart(ui_pid) if ui_pid else None,
        listening_pids=lsof_listening_pids(port),
        ready_ok=probe_http_ready(port),
    )


def snapshot_unchanged(before: HomeSnapshot, after: HomeSnapshot) -> bool:
    return (
        before.service_pid is not None
        and before.ui_pid is not None
        and after.service_pid == before.service_pid
        and after.ui_pid == before.ui_pid
        and before.service_lstart is not None
        and after.service_lstart == before.service_lstart
        and before.ui_lstart is not None
        and after.ui_lstart == before.ui_lstart
        and before.ui_pid in after.listening_pids
        and after.ready_ok is True
    )


def run_vibe(
    args: list[str],
    *,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    env = build_isolated_env(avibe_home=avibe_home, runner_home=runner_home, tmp_dir=tmp_dir)
    return subprocess.run(
        [sys.executable, "-m", "vibe", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def wait_for_home_ready(avibe_home: Path, *, port: int, timeout: float = 90.0) -> HomeSnapshot:
    deadline = time.monotonic() + timeout
    last = snapshot_home(avibe_home, port=port)
    while time.monotonic() < deadline:
        last = snapshot_home(avibe_home, port=port)
        if (
            last.service_pid is not None
            and last.ui_pid is not None
            and last.service_lstart is not None
            and last.ui_lstart is not None
            and last.ui_pid in last.listening_pids
            and last.ready_ok
        ):
            return last
        time.sleep(0.5)
    raise RuntimeError(
        f"home {avibe_home.name} did not become ready within {timeout:.0f}s: "
        f"svc={last.service_pid} ui={last.ui_pid} listeners={sorted(last.listening_pids)} ready={last.ready_ok}"
    )


def wait_for_restart_complete(
    avibe_home: Path,
    *,
    port: int,
    old_service_pid: int,
    old_ui_pid: int,
    timeout: float = 120.0,
    settle_timeout: float = 30.0,
) -> tuple[bool, HomeSnapshot]:
    status_path = avibe_home / "runtime" / "restart_status.json"
    deadline = time.monotonic() + timeout
    succeeded = False
    while time.monotonic() < deadline:
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            state = payload.get("state")
            if state == "succeeded" and payload.get("ok") is True:
                succeeded = True
                break
            if state in {"failed", "rolled_back"}:
                succeeded = False
                break
        time.sleep(0.5)
    if not succeeded:
        return False, snapshot_home(avibe_home, port=port)

    # Wait briefly for old PIDs to finish exiting and new PIDs to answer /ready.
    settle_deadline = time.monotonic() + settle_timeout
    snap = snapshot_home(avibe_home, port=port)
    while True:
        snap = snapshot_home(avibe_home, port=port)
        if (
            snap.service_pid not in (None, old_service_pid)
            and snap.ui_pid not in (None, old_ui_pid)
            and snap.service_lstart is not None
            and snap.ui_lstart is not None
            and snap.ui_pid in snap.listening_pids
            and snap.ready_ok
            and not ps_pid_alive(old_service_pid)
            and not ps_pid_alive(old_ui_pid)
        ):
            return True, snap
        if time.monotonic() >= settle_deadline:
            return False, snap
        time.sleep(0.5)


def spawn_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=15)
    return int(proc.pid)


def record_live_process(pid: int | None, *, avibe_home: Path) -> RecordedProcess | None:
    """Capture full birth identity (PID, lstart, cmdline, AVIBE_HOME) for safe cleanup.

    Returns None only when the PID is absent or already exited. When the PID is
    live but its identity/AVIBE_HOME cannot be verified (e.g. AccessDenied or
    missing AVIBE_HOME), returns an unverified RecordedProcess so cleanup never
    signals it and fails closed if it is still alive at the end.
    """
    if pid is None or pid <= 0 or not ps_pid_alive(pid):
        return None
    resolved_target = avibe_home.resolve()
    lstart = ps_pid_lstart(pid)
    try:
        proc = psutil.Process(pid)
        cmdline = tuple(proc.cmdline())
        env_home = proc.environ().get("AVIBE_HOME")
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        if not ps_pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, lstart=lstart, cmdline=None, avibe_home=resolved_target, verified=False)
    if not lstart or not cmdline or not env_home:
        if not ps_pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, lstart=lstart, cmdline=None, avibe_home=resolved_target, verified=False)
    try:
        if Path(env_home).resolve() != resolved_target:
            if not ps_pid_alive(pid):
                return None
            return RecordedProcess(pid=pid, lstart=lstart, cmdline=None, avibe_home=resolved_target, verified=False)
    except OSError:
        if not ps_pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, lstart=lstart, cmdline=None, avibe_home=resolved_target, verified=False)
    return RecordedProcess(pid=pid, lstart=lstart, cmdline=cmdline, avibe_home=resolved_target, verified=True)


def record_home_processes(
    snap: HomeSnapshot,
    *,
    avibe_home: Path,
    recorded: list[RecordedProcess],
) -> None:
    seen = {(item.pid, item.lstart, item.avibe_home, item.verified) for item in recorded}
    for pid in (snap.service_pid, snap.ui_pid):
        entry = record_live_process(pid, avibe_home=avibe_home)
        if entry is not None:
            key = (entry.pid, entry.lstart, entry.avibe_home, entry.verified)
            if key not in seen:
                recorded.append(entry)
                seen.add(key)


def process_matches_recorded_identity(recorded: RecordedProcess) -> bool:
    """Fail closed unless the live PID still matches start time, cmdline, and temp AVIBE_HOME."""
    if not recorded.verified or recorded.pid <= 0 or not recorded.lstart or not recorded.cmdline:
        return False
    if not ps_pid_alive(recorded.pid):
        return False
    if ps_pid_lstart(recorded.pid) != recorded.lstart:
        return False
    try:
        proc = psutil.Process(recorded.pid)
        cmdline = tuple(proc.cmdline())
        env_home = proc.environ().get("AVIBE_HOME")
    except (psutil.Error, OSError):
        return False
    if not cmdline or cmdline != recorded.cmdline or not env_home:
        return False
    try:
        return Path(env_home).resolve() == recorded.avibe_home.resolve()
    except OSError:
        return False


def terminate_recorded_pids(
    recorded: Iterable[RecordedProcess],
    *,
    sigterm_wait_seconds: float = 5.0,
) -> tuple[int, int]:
    """Signal only live processes still proven to match their recorded temp-home identity.

    Returns ``(refused_count, unverified_live_count)``:
    - ``refused_count``: verified recordings whose PID is still alive but no longer
      matches its recorded identity (refused without signalling).
    - ``unverified_live_count``: unverified recordings whose PID is still alive at
      cleanup (never signalled; causes closed-field evidence ``ok`` to fail closed).
    """
    refused_count = 0
    unverified_live_count = 0
    pending: list[RecordedProcess] = []
    seen: set[tuple[int, str | None, Path, bool]] = set()
    seen_unverified_pids: set[int] = set()
    for rec in recorded:
        key = (rec.pid, rec.lstart, rec.avibe_home, rec.verified)
        if key in seen or rec.pid <= 0:
            continue
        seen.add(key)
        if not ps_pid_alive(rec.pid):
            continue
        if not rec.verified:
            if rec.pid not in seen_unverified_pids:
                seen_unverified_pids.add(rec.pid)
                unverified_live_count += 1
            continue
        if not process_matches_recorded_identity(rec):
            refused_count += 1
            continue
        try:
            os.kill(rec.pid, signal.SIGTERM)
            pending.append(rec)
        except OSError:
            pass

    deadline = time.monotonic() + sigterm_wait_seconds
    while pending and time.monotonic() < deadline:
        pending = [rec for rec in pending if ps_pid_alive(rec.pid)]
        if pending:
            time.sleep(0.2)

    for rec in pending:
        if not ps_pid_alive(rec.pid):
            continue
        if not process_matches_recorded_identity(rec):
            refused_count += 1
            continue
        try:
            os.kill(rec.pid, signal.SIGKILL)
        except OSError:
            pass
    return refused_count, unverified_live_count


def write_evidence_atomic(path: Path, evidence: dict[str, object]) -> None:
    validate_closed_evidence(evidence)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_smoke(work_root: Path, evidence_path: Path) -> dict[str, object]:
    platform_name = sys.platform
    if platform_name not in ALLOWED_PLATFORMS:
        raise RuntimeError(f"unsupported platform for this smoke harness: {platform_name}")

    runner_home = work_root / "runner-home"
    tmp_dir = work_root / "tmp"
    home_a = work_root / "home-a"
    home_b = work_root / "home-b"
    home_c = work_root / "home-c"
    home_d = work_root / "home-d"
    for directory in (runner_home, tmp_dir, home_a, home_b, home_c, home_d):
        directory.mkdir(parents=True, exist_ok=True)

    port_a: int | None = None
    port_b: int | None = None
    checks: dict[str, object] = {}
    recorded_processes: list[RecordedProcess] = []

    try:
        port_a, port_b = allocate_distinct_ports(2)
        seed_home_config(home_a, port=port_a, runner_home=runner_home, tmp_dir=tmp_dir)
        seed_home_config(home_b, port=port_b, runner_home=runner_home, tmp_dir=tmp_dir)

        # Setup: start Home A and Home B from the checked-out source.
        start_a = run_vibe(["start", "--no-open-browser"], avibe_home=home_a, runner_home=runner_home, tmp_dir=tmp_dir)
        if start_a.returncode != 0:
            raise RuntimeError(f"home A start exited {start_a.returncode}: {start_a.stderr.strip()}")
        snap_a1 = wait_for_home_ready(home_a, port=port_a)
        record_home_processes(snap_a1, avibe_home=home_a, recorded=recorded_processes)

        start_b = run_vibe(["start", "--no-open-browser"], avibe_home=home_b, runner_home=runner_home, tmp_dir=tmp_dir)
        if start_b.returncode != 0:
            raise RuntimeError(f"home B start exited {start_b.returncode}: {start_b.stderr.strip()}")
        snap_b1 = wait_for_home_ready(home_b, port=port_b)
        record_home_processes(snap_b1, avibe_home=home_b, recorded=recorded_processes)

        checks["setup_homes_started"] = True
        initial_pids = [snap_a1.service_pid, snap_a1.ui_pid, snap_b1.service_pid, snap_b1.ui_pid]
        checks["setup_distinct_initial_pids"] = all(p is not None for p in initial_pids) and len(set(initial_pids)) == 4
        print(
            f"SETUP ok: home_a(port={port_a}, svc={snap_a1.service_pid}, ui={snap_a1.ui_pid}) "
            f"home_b(port={port_b}, svc={snap_b1.service_pid}, ui={snap_b1.ui_pid})",
            flush=True,
        )

        # (1) vibe stop in Home A stops exactly A and leaves B running.
        stop_a = run_vibe(["stop"], avibe_home=home_a, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["step_1_stop_a_rc"] = stop_a.returncode
        snap_a_after_stop = snapshot_home(home_a, port=port_a)
        snap_b_after_a_stop = snapshot_home(home_b, port=port_b)
        assert snap_a1.service_pid is not None and snap_a1.ui_pid is not None
        assert snap_b1.service_pid is not None and snap_b1.ui_pid is not None

        checks["step_1_a_stopped"] = (
            not ps_pid_alive(snap_a1.service_pid)
            and not ps_pid_alive(snap_a1.ui_pid)
            and len(snap_a_after_stop.listening_pids) == 0
        )
        checks["step_1_a_pid_files_cleared"] = (
            not (home_a / "runtime" / "vibe.pid").exists()
            and not (home_a / "runtime" / "vibe-ui.pid").exists()
        )
        checks["step_1_b_pids_unchanged_ps"] = (
            snap_b_after_a_stop.service_pid == snap_b1.service_pid
            and snap_b_after_a_stop.ui_pid == snap_b1.ui_pid
            and snap_b_after_a_stop.service_lstart == snap_b1.service_lstart
            and snap_b_after_a_stop.ui_lstart == snap_b1.ui_lstart
        )
        checks["step_1_b_listener_unchanged_lsof"] = snap_b1.ui_pid in snap_b_after_a_stop.listening_pids
        checks["step_1_b_ready_ok"] = snap_b_after_a_stop.ready_ok
        print(f"STEP 1 done: stop_a_rc={stop_a.returncode}", flush=True)

        # (2) vibe restart in Home B replaces exactly B's service (new PIDs, A unchanged).
        restart_b = run_vibe(["restart"], avibe_home=home_b, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["step_2_restart_b_rc"] = restart_b.returncode
        restart_ok, snap_b2 = wait_for_restart_complete(
            home_b,
            port=port_b,
            old_service_pid=snap_b1.service_pid,
            old_ui_pid=snap_b1.ui_pid,
        )
        record_home_processes(snap_b2, avibe_home=home_b, recorded=recorded_processes)
        snap_a_after_b_restart = snapshot_home(home_a, port=port_a)

        checks["step_2_restart_b_succeeded"] = restart_ok
        checks["step_2_b_pids_replaced"] = (
            snap_b2.service_pid is not None
            and snap_b2.ui_pid is not None
            and snap_b2.service_pid != snap_b1.service_pid
            and snap_b2.ui_pid != snap_b1.ui_pid
            and not ps_pid_alive(snap_b1.service_pid)
            and not ps_pid_alive(snap_b1.ui_pid)
        )
        checks["step_2_b_new_pids_alive_ps"] = (
            snap_b2.service_lstart is not None and snap_b2.ui_lstart is not None
        )
        checks["step_2_b_listener_alive_lsof"] = (
            snap_b2.ui_pid is not None and snap_b2.ui_pid in snap_b2.listening_pids
        )
        checks["step_2_b_ready_ok"] = snap_b2.ready_ok
        checks["step_2_a_remained_stopped"] = (
            not (home_a / "runtime" / "vibe.pid").exists()
            and not (home_a / "runtime" / "vibe-ui.pid").exists()
            and len(snap_a_after_b_restart.listening_pids) == 0
        )
        print(
            f"STEP 2 done: restart_b_rc={restart_b.returncode} succeeded={restart_ok} "
            f"new_svc={snap_b2.service_pid} new_ui={snap_b2.ui_pid}",
            flush=True,
        )

        # (3) A stale pid file in a THIRD home does not make stop touch A or B.
        # Bring Home A back up so BOTH A and B are live when Home C runs `vibe stop`.
        start_a2 = run_vibe(["start", "--no-open-browser"], avibe_home=home_a, runner_home=runner_home, tmp_dir=tmp_dir)
        if start_a2.returncode != 0:
            raise RuntimeError(f"home A restart for step 3 exited {start_a2.returncode}: {start_a2.stderr.strip()}")
        snap_a2 = wait_for_home_ready(home_a, port=port_a)
        record_home_processes(snap_a2, avibe_home=home_a, recorded=recorded_processes)
        checks["step_3_a_restarted"] = True

        # 3a: Dead-PID stale pid files in Home C.
        (home_c / "runtime").mkdir(parents=True, exist_ok=True)
        dead_pid = spawn_dead_pid()
        (home_c / "runtime" / "vibe.pid").write_text(f"{dead_pid}\n", encoding="utf-8")
        (home_c / "runtime" / "vibe-ui.pid").write_text(f"{dead_pid}\n", encoding="utf-8")
        stop_c_dead = run_vibe(["stop"], avibe_home=home_c, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["step_3_dead_stale_stop_rc"] = stop_c_dead.returncode
        checks["step_3_dead_stale_pid_files_cleared"] = (
            not (home_c / "runtime" / "vibe.pid").exists()
            and not (home_c / "runtime" / "vibe-ui.pid").exists()
        )
        checks["step_3_dead_stale_left_a_and_b_intact"] = (
            snapshot_unchanged(snap_a2, snapshot_home(home_a, port=port_a))
            and snapshot_unchanged(snap_b2, snapshot_home(home_b, port=port_b))
        )

        # 3b: Cross-home stale vibe.pid in Home C pointing to Home B's live service PID.
        assert snap_b2.service_pid is not None
        (home_c / "runtime" / "vibe.pid").write_text(f"{snap_b2.service_pid}\n", encoding="utf-8")
        run_vibe(["stop"], avibe_home=home_c, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["step_3_cross_home_stale_left_a_and_b_intact"] = (
            snapshot_unchanged(snap_a2, snapshot_home(home_a, port=port_a))
            and snapshot_unchanged(snap_b2, snapshot_home(home_b, port=port_b))
        )
        print(f"STEP 3 done: dead_stale_rc={stop_c_dead.returncode}", flush=True)

        # (4) vibe stop in a home with no service answers cleanly and leaves A and B intact.
        stop_d = run_vibe(["stop"], avibe_home=home_d, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["step_4_empty_home_stop_rc"] = stop_d.returncode
        checks["step_4_left_a_and_b_intact"] = (
            snapshot_unchanged(snap_a2, snapshot_home(home_a, port=port_a))
            and snapshot_unchanged(snap_b2, snapshot_home(home_b, port=port_b))
        )
        print(f"STEP 4 done: empty_home_stop_rc={stop_d.returncode}", flush=True)
    finally:
        stop_a_final = run_vibe(["stop"], avibe_home=home_a, runner_home=runner_home, tmp_dir=tmp_dir)
        stop_b_final = run_vibe(["stop"], avibe_home=home_b, runner_home=runner_home, tmp_dir=tmp_dir)
        checks["cleanup_a_stopped"] = (
            stop_a_final.returncode == 0
            and (port_a is None or len(lsof_listening_pids(port_a)) == 0)
            and not (home_a / "runtime" / "vibe.pid").exists()
        )
        checks["cleanup_b_stopped"] = (
            stop_b_final.returncode == 0
            and (port_b is None or len(lsof_listening_pids(port_b)) == 0)
            and not (home_b / "runtime" / "vibe.pid").exists()
        )
        refused_count, unverified_live_count = terminate_recorded_pids(recorded_processes)
        checks["cleanup_signal_refused_count"] = refused_count
        checks["cleanup_unverified_live_count"] = unverified_live_count
        evidence = evaluate_evidence(checks, platform_name=platform_name)
        write_evidence_atomic(evidence_path, evidence)
        print(f"EVIDENCE_WRITTEN ok={evidence['ok']} passed={evidence['assertions_passed_count']}/4", flush=True)

    return evidence


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "--seed-config-port":
        _write_config_in_isolated_process(port=int(args[1]))
        return 0

    runner_temp = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()).resolve()
    evidence_env = os.environ.get("EVIDENCE_PATH")
    evidence_path = (
        Path(evidence_env).resolve()
        if evidence_env
        else runner_temp / f"runtime-home-isolation-{sys.platform}.json"
    )
    work_root = Path(tempfile.mkdtemp(prefix="avibe-home-isolation-", dir=str(runner_temp)))
    try:
        evidence = run_smoke(work_root, evidence_path)
    except Exception as exc:
        print(f"SMOKE_FAILED: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
    return 0 if evidence.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
