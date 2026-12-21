"""Contract and unit checks for the hosted runtime home isolation smoke workflow."""

from __future__ import annotations

import json
from pathlib import Path
import re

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
