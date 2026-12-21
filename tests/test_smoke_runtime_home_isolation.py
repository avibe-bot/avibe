"""Contract and unit checks for the hosted runtime home isolation smoke workflow."""

from __future__ import annotations

import json
from pathlib import Path
import re
import signal

import pytest
import yaml

from scripts import ci_manifest_guard
from scripts import smoke_runtime_home_isolation as smoke

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/runtime-home-isolation-smoke.yml"
SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

EXPECTED_ACTION_PINS = {
    "actions/checkout": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "astral-sh/setup-uv": "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
    "actions/upload-artifact": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
}


def _all_passing_checks() -> dict[str, object]:
    return {
        "setup_homes_started": True,
        "setup_distinct_initial_pids": True,
        "step_1_stop_a_rc": 0,
        "step_1_a_stopped": True,
        "step_1_a_pid_files_cleared": True,
        "step_1_b_pids_unchanged_ps": True,
        "step_1_b_listener_unchanged_lsof": True,
        "step_1_b_ready_ok": True,
        "step_2_restart_b_rc": 0,
        "step_2_restart_b_succeeded": True,
        "step_2_b_pids_replaced": True,
        "step_2_b_new_pids_alive_ps": True,
        "step_2_b_listener_alive_lsof": True,
        "step_2_b_ready_ok": True,
        "step_2_a_remained_stopped": True,
        "step_3_a_restarted": True,
        "step_3_dead_stale_stop_rc": 0,
        "step_3_dead_stale_pid_files_cleared": True,
        "step_3_dead_stale_left_a_and_b_intact": True,
        "step_3_cross_home_stale_left_a_and_b_intact": True,
        "step_4_empty_home_stop_rc": 0,
        "step_4_left_a_and_b_intact": True,
        "cleanup_a_stopped": True,
        "cleanup_b_stopped": True,
    }


def test_workflow_is_dispatch_only_pinned_minimal_and_actionlint_guarded():
    assert "runtime-home-isolation-smoke.yml" in ci_manifest_guard.WORKFLOW_NAMES

    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch"}

    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    assert list(wf["jobs"]) == ["isolation-smoke"]
    job = wf["jobs"]["isolation-smoke"]
    assert job["if"] == "github.repository == 'avibe-bot/avibe'"
    assert job["runs-on"] == "${{ matrix.os }}"
    assert job["timeout-minutes"] == 20
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["os"] == ["macos-26", "ubuntu-latest"]
    assert "environment" not in job

    neighbour_wf = yaml.safe_load(
        (ROOT / ".github/workflows/desktop-first-open-attach.yml").read_text(encoding="utf-8")
    )
    neighbour_pins = {
        step["uses"].split("@", 1)[0]: step["uses"]
        for step in neighbour_wf["jobs"]["attach"]["steps"]
        if "uses" in step
    }

    seen_actions: set[str] = set()
    for step in job["steps"]:
        if "uses" in step:
            uses = step["uses"]
            assert SHA_PIN_RE.fullmatch(uses), uses
            action = uses.split("@", 1)[0]
            seen_actions.add(action)
            assert uses == EXPECTED_ACTION_PINS[action], (action, uses, EXPECTED_ACTION_PINS[action])
            if action in neighbour_pins:
                assert uses == neighbour_pins[action], (action, uses, neighbour_pins[action])
        run_cmd = step.get("run", "")
        assert "inputs." not in run_cmd, "workflow inputs must pass through env, not shell interpolation"

    assert seen_actions == set(EXPECTED_ACTION_PINS)

    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}

    run_step = next(step for step in job["steps"] if "smoke_runtime_home_isolation.py" in step.get("run", ""))
    assert run_step["env"] == {
        "EVIDENCE_PATH": "${{ runner.temp }}/runtime-home-isolation-${{ matrix.os }}.json",
    }

    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "${{ runner.temp }}/runtime-home-isolation-${{ matrix.os }}.json"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == 7


@pytest.mark.parametrize("platform_name", ["darwin", "linux"])
def test_evaluate_evidence_passes_and_validates_closed_fields(platform_name: str):
    evidence = smoke.evaluate_evidence(_all_passing_checks(), platform_name=platform_name)
    assert evidence["ok"] is True
    assert evidence["platform"] == platform_name
    assert evidence["step_1_stop_a_isolated"] is True
    assert evidence["step_2_restart_b_isolated"] is True
    assert evidence["step_3_stale_pid_third_home_isolated"] is True
    assert evidence["step_4_stop_empty_home_clean"] is True
    assert evidence["assertions_passed_count"] == 4
    assert evidence["assertions_total_count"] == 4
    smoke.validate_closed_evidence(evidence)


@pytest.mark.parametrize(
    ("mutated_key", "mutated_value", "expected_failed_step"),
    [
        ("setup_distinct_initial_pids", False, "step_1_stop_a_isolated"),
        ("step_1_stop_a_rc", 1, "step_1_stop_a_isolated"),
        ("step_1_a_stopped", False, "step_1_stop_a_isolated"),
        ("step_1_b_pids_unchanged_ps", False, "step_1_stop_a_isolated"),
        ("step_1_b_listener_unchanged_lsof", False, "step_1_stop_a_isolated"),
        ("step_2_restart_b_rc", 1, "step_2_restart_b_isolated"),
        ("step_2_b_pids_replaced", False, "step_2_restart_b_isolated"),
        ("step_2_a_remained_stopped", False, "step_2_restart_b_isolated"),
        ("step_3_dead_stale_stop_rc", 1, "step_3_stale_pid_third_home_isolated"),
        ("step_3_dead_stale_left_a_and_b_intact", False, "step_3_stale_pid_third_home_isolated"),
        ("step_3_cross_home_stale_left_a_and_b_intact", False, "step_3_stale_pid_third_home_isolated"),
        ("step_4_empty_home_stop_rc", 1, "step_4_stop_empty_home_clean"),
        ("step_4_left_a_and_b_intact", False, "step_4_stop_empty_home_clean"),
        ("cleanup_b_stopped", False, "ok"),
    ],
)
def test_evaluate_evidence_fails_closed_on_any_broken_assertion(
    mutated_key: str,
    mutated_value: object,
    expected_failed_step: str,
):
    checks = _all_passing_checks()
    checks[mutated_key] = mutated_value
    evidence = smoke.evaluate_evidence(checks, platform_name="darwin")
    assert evidence["ok"] is False
    assert evidence[expected_failed_step] is False


def test_validate_closed_evidence_rejects_extra_keys_freeform_strings_and_bad_types():
    valid = smoke.evaluate_evidence(_all_passing_checks(), platform_name="linux")

    with_extra = {**valid, "stderr": "leaked output"}
    with pytest.raises(ValueError, match="key mismatch"):
        smoke.validate_closed_evidence(with_extra)

    with_bad_platform = {**valid, "platform": "win32"}
    with pytest.raises(ValueError, match="unsupported platform"):
        smoke.validate_closed_evidence(with_bad_platform)

    with_int_for_bool = {**valid, "ok": 1}
    with pytest.raises(ValueError, match="must be bool"):
        smoke.validate_closed_evidence(with_int_for_bool)

    with_bool_for_int = {**valid, "step_1_stop_a_rc": True}
    with pytest.raises(ValueError, match="must be int"):
        smoke.validate_closed_evidence(with_bool_for_int)


def test_build_isolated_env_strips_tokens_and_desktop_vars(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "abc")
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", "/usr/local/bin/vibe")
    env = smoke.build_isolated_env(
        avibe_home=tmp_path / "home-a",
        runner_home=tmp_path / "runner-home",
        tmp_dir=tmp_path / "tmp",
    )
    assert "GITHUB_TOKEN" not in env
    assert "AVIBE_DESKTOP_RUNTIME_ID" not in env
    assert "VIBE_CURRENT_EXECUTABLE" not in env
    assert env["AVIBE_HOME"] == str(tmp_path / "home-a")
    assert env["HOME"] == str(tmp_path / "runner-home")
    assert env["VIBE_STARTUP_DEPENDENCY_RECONCILE"] == "0"
    assert env["VIBE_ASKILL_AUTO_UPDATE"] == "0"
    assert env["VIBE_INSTALL_SKIP_ASKILL"] == "1"


def test_seed_home_config_writes_isolated_config_without_avibe_home_env(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    target_home = tmp_path / "home-a"
    runner_home = tmp_path / "runner-home"
    tmp_dir = tmp_path / "tmp"
    for directory in (target_home, runner_home, tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    smoke.seed_home_config(target_home, port=15432, runner_home=runner_home, tmp_dir=tmp_dir)
    cfg_path = target_home / "config" / "config.json"
    payload = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert payload["ui"]["setup_host"] == "127.0.0.1"
    assert payload["ui"]["setup_port"] == 15432
    assert payload["ui"]["open_browser"] is False
    assert payload["model_hub"]["enabled"] is False
    assert payload["update"]["auto_update"] is False
    assert payload["update"]["check_interval_minutes"] == 0
    assert payload["update"]["model_hub_engine_auto_update"] is False


def test_write_evidence_atomic_writes_strict_json(tmp_path: Path):
    out = tmp_path / "evidence.json"
    evidence = smoke.evaluate_evidence(_all_passing_checks(), platform_name="darwin")
    smoke.write_evidence_atomic(out, evidence)
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == evidence
    smoke.validate_closed_evidence(loaded)


@pytest.mark.parametrize(
    ("live_lstart", "live_cmdline", "live_env"),
    [
        ("Mon Dec 21 12:00:05 2026", ["python3", "main.py"], {"AVIBE_HOME": "{home}"}),
        ("Mon Dec 21 12:00:00 2026", ["/usr/bin/unrelated"], {"AVIBE_HOME": "{home}"}),
        ("Mon Dec 21 12:00:00 2026", ["python3", "main.py"], {"AVIBE_HOME": "{other_home}"}),
        ("Mon Dec 21 12:00:00 2026", ["python3", "main.py"], {}),
    ],
)
def test_terminate_recorded_pids_refuses_recycled_pid_and_counts_refusal(
    monkeypatch,
    tmp_path: Path,
    live_lstart: str,
    live_cmdline: list[str],
    live_env: dict[str, str],
):
    home_a = (tmp_path / "home-a").resolve()
    home_b = (tmp_path / "home-b").resolve()
    home_a.mkdir()
    home_b.mkdir()
    resolved_env = {
        k: v.format(home=str(home_a), other_home=str(home_b)) for k, v in live_env.items()
    }

    class FakeProc:
        def __init__(self, pid: int):
            self.pid = pid

        def cmdline(self) -> list[str]:
            return list(live_cmdline)

        def environ(self) -> dict[str, str]:
            return dict(resolved_env)

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(smoke, "ps_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(smoke, "ps_pid_lstart", lambda pid: live_lstart if pid == 4242 else None)
    monkeypatch.setattr(smoke.psutil, "Process", FakeProc)
    monkeypatch.setattr(smoke.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    recorded = smoke.RecordedProcess(
        pid=4242,
        lstart="Mon Dec 21 12:00:00 2026",
        cmdline=("python3", "main.py"),
        avibe_home=home_a,
    )
    refused, unverified = smoke.terminate_recorded_pids([recorded], sigterm_wait_seconds=0.0)
    assert refused == 1
    assert unverified == 0
    assert killed == []


def test_terminate_recorded_pids_rechecks_identity_before_sigkill(monkeypatch, tmp_path: Path):
    home_a = (tmp_path / "home-a").resolve()
    home_a.mkdir()
    phase = {"reused": False}

    class FakeProc:
        def __init__(self, pid: int):
            self.pid = pid

        def cmdline(self) -> list[str]:
            return ["/bin/unrelated"] if phase["reused"] else ["python3", "main.py"]

        def environ(self) -> dict[str, str]:
            return {} if phase["reused"] else {"AVIBE_HOME": str(home_a)}

    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        if sig == signal.SIGTERM:
            phase["reused"] = True

    monkeypatch.setattr(smoke, "ps_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(
        smoke,
        "ps_pid_lstart",
        lambda pid: "Mon Dec 21 12:00:09 2026" if phase["reused"] else "Mon Dec 21 12:00:00 2026",
    )
    monkeypatch.setattr(smoke.psutil, "Process", FakeProc)
    monkeypatch.setattr(smoke.os, "kill", fake_kill)

    recorded = smoke.RecordedProcess(
        pid=4242,
        lstart="Mon Dec 21 12:00:00 2026",
        cmdline=("python3", "main.py"),
        avibe_home=home_a,
    )
    refused, unverified = smoke.terminate_recorded_pids([recorded], sigterm_wait_seconds=0.0)
    assert killed == [(4242, signal.SIGTERM)]
    assert refused == 1
    assert unverified == 0


def test_terminate_recorded_pids_signals_matching_home_process(monkeypatch, tmp_path: Path):
    home_a = (tmp_path / "home-a").resolve()
    home_a.mkdir()
    alive = {"flag": True}

    class FakeProc:
        def __init__(self, pid: int):
            self.pid = pid

        def cmdline(self) -> list[str]:
            return ["python3", "main.py"]

        def environ(self) -> dict[str, str]:
            return {"AVIBE_HOME": str(home_a)}

    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        alive["flag"] = False

    monkeypatch.setattr(smoke, "ps_pid_alive", lambda pid: pid == 4242 and alive["flag"])
    monkeypatch.setattr(smoke, "ps_pid_lstart", lambda pid: "Mon Dec 21 12:00:00 2026")
    monkeypatch.setattr(smoke.psutil, "Process", FakeProc)
    monkeypatch.setattr(smoke.os, "kill", fake_kill)

    recorded = smoke.RecordedProcess(
        pid=4242,
        lstart="Mon Dec 21 12:00:00 2026",
        cmdline=("python3", "main.py"),
        avibe_home=home_a,
    )
    refused, unverified = smoke.terminate_recorded_pids([recorded], sigterm_wait_seconds=0.1)
    assert killed == [(4242, signal.SIGTERM)]
    assert refused == 0
    assert unverified == 0


def test_capture_time_access_denied_records_unverified_never_signals_and_fails_closed(
    monkeypatch,
    tmp_path: Path,
):
    home_a = (tmp_path / "home-a").resolve()
    home_a.mkdir()

    class DeniedEnvProc:
        def __init__(self, pid: int):
            self.pid = pid

        def cmdline(self) -> list[str]:
            return ["python3", "main.py"]

        def environ(self) -> dict[str, str]:
            raise smoke.psutil.AccessDenied(self.pid)

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(smoke, "ps_pid_alive", lambda pid: pid in {5001, 5002})
    monkeypatch.setattr(smoke, "ps_pid_lstart", lambda pid: "Mon Dec 21 12:00:00 2026")
    monkeypatch.setattr(smoke.psutil, "Process", DeniedEnvProc)
    monkeypatch.setattr(smoke.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    snap = smoke.HomeSnapshot(
        service_pid=5001,
        ui_pid=5002,
        service_lstart="Mon Dec 21 12:00:00 2026",
        ui_lstart="Mon Dec 21 12:00:00 2026",
        listening_pids=frozenset({5002}),
        ready_ok=True,
    )
    recorded: list[smoke.RecordedProcess] = []
    smoke.record_home_processes(snap, avibe_home=home_a, recorded=recorded)
    assert len(recorded) == 2
    assert all(item.verified is False for item in recorded)

    refused, unverified = smoke.terminate_recorded_pids(recorded, sigterm_wait_seconds=0.0)
    assert killed == []
    assert refused == 0
    assert unverified == 2

    checks = _all_passing_checks()
    checks["cleanup_unverified_live_count"] = unverified
    evidence = smoke.evaluate_evidence(checks, platform_name="darwin")
    assert evidence["cleanup_unverified_live_count"] == 2
    assert evidence["ok"] is False

    # Already-exited PIDs at capture time return None instead of counting as unverified.
    monkeypatch.setattr(smoke, "ps_pid_alive", lambda _pid: False)
    assert smoke.record_live_process(5001, avibe_home=home_a) is None


@pytest.mark.parametrize(
    ("snap", "old_alive"),
    [
        # Old service PID still alive after settle timeout.
        (
            smoke.HomeSnapshot(
                service_pid=2001,
                ui_pid=2002,
                service_lstart="t2",
                ui_lstart="t2",
                listening_pids=frozenset({2002}),
                ready_ok=True,
            ),
            True,
        ),
        # New UI listener missing from lsof.
        (
            smoke.HomeSnapshot(
                service_pid=2001,
                ui_pid=2002,
                service_lstart="t2",
                ui_lstart="t2",
                listening_pids=frozenset(),
                ready_ok=True,
            ),
            False,
        ),
        # /ready probe never succeeded.
        (
            smoke.HomeSnapshot(
                service_pid=2001,
                ui_pid=2002,
                service_lstart="t2",
                ui_lstart="t2",
                listening_pids=frozenset({2002}),
                ready_ok=False,
            ),
            False,
        ),
    ],
)
def test_wait_for_restart_complete_fails_closed_when_settle_predicate_never_holds(
    monkeypatch,
    tmp_path: Path,
    snap: smoke.HomeSnapshot,
    old_alive: bool,
):
    home_b = tmp_path / "home-b"
    runtime_dir = home_b / "runtime"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "restart_status.json").write_text(
        json.dumps({"state": "succeeded", "ok": True}),
        encoding="utf-8",
    )

    monkeypatch.setattr(smoke, "snapshot_home", lambda _home, *, port: snap)
    monkeypatch.setattr(smoke, "ps_pid_alive", lambda pid: old_alive and pid == 1001)

    ok, returned_snap = smoke.wait_for_restart_complete(
        home_b,
        port=15432,
        old_service_pid=1001,
        old_ui_pid=1002,
        timeout=1.0,
        settle_timeout=0.0,
    )
    assert ok is False
    assert returned_snap == snap

    checks = _all_passing_checks()
    checks["step_2_restart_b_succeeded"] = ok
    evidence = smoke.evaluate_evidence(checks, platform_name="darwin")
    assert evidence["step_2_restart_b_succeeded"] is False
    assert evidence["step_2_restart_b_isolated"] is False
    assert evidence["ok"] is False
