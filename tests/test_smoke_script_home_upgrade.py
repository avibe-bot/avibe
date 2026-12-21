"""Contract and unit checks for the hosted 3.2.14 script-home upgrade smoke workflow."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest
import yaml

from scripts import ci_manifest_guard
from scripts import smoke_script_home_upgrade as smoke

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/script-home-upgrade-smoke.yml"
SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

EXPECTED_ACTION_PINS = {
    "actions/checkout": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    "astral-sh/setup-uv": "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
    "actions/upload-artifact": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
}


def _all_passing_checks() -> dict[str, object]:
    return {
        "install_3_2_14_rc": 0,
        "install_3_2_14_ok": True,
        "start_3_2_14_rc": 0,
        "start_3_2_14_ready": True,
        "version_before_is_3_2_14": True,
        "db_seeded_ok": True,
        "db_message_count_before": 1,
        "upgrade_rc": 0,
        "restart_completed": True,
        "old_service_stopped": True,
        "no_leftover_old_process": True,
        "new_service_running": True,
        "new_version_matches_candidate": True,
        "new_service_version_matches_candidate": True,
        "candidate_cli_version_matches": True,
        "upgrade_restart_supervisor": "candidate",
        "same_home_db_intact": True,
        "db_message_count_after": 1,
        "restart_from_candidate_rc": 0,
        "restart_from_candidate_ok": True,
        "stop_from_candidate_rc": 0,
        "stop_from_candidate_ok": True,
        "second_home_untouched": True,
        "cleanup_stopped": True,
        "cleanup_signal_refused_count": 0,
        "cleanup_unverified_live_count": 0,
        "cleanup_verified_survivor_count": 0,
    }


def test_workflow_is_dispatch_only_pinned_minimal_and_actionlint_guarded():
    assert "script-home-upgrade-smoke.yml" in ci_manifest_guard.WORKFLOW_NAMES

    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"wheel_url"}
    assert inputs["wheel_url"]["required"] is False
    assert inputs["wheel_url"]["default"] == smoke.DEFAULT_CANDIDATE_WHEEL_SPEC

    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    assert list(wf["jobs"]) == ["upgrade-smoke"]
    job = wf["jobs"]["upgrade-smoke"]
    assert job["if"] == "github.repository == 'avibe-bot/avibe'"
    assert job["runs-on"] == "${{ matrix.os }}"
    assert job["timeout-minutes"] == 35
    assert smoke.INTERNAL_TIMEOUT_BUDGET_SECONDS < job["timeout-minutes"] * 60
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["os"] == ["macos-26", "ubuntu-latest", "windows-latest"]
    assert "environment" not in job

    neighbour_wf = yaml.safe_load(
        (ROOT / ".github/workflows/runtime-home-isolation-smoke.yml").read_text(encoding="utf-8")
    )
    neighbour_pins = {
        step["uses"].split("@", 1)[0]: step["uses"]
        for step in neighbour_wf["jobs"]["isolation-smoke"]["steps"]
        if "uses" in step
    }

    seen_actions: set[str] = set()
    for step in job["steps"]:
        if "uses" in step:
            uses = step["uses"]
            assert SHA_PIN_RE.fullmatch(uses), uses
            action = uses.split("@", 1)[0]
            seen_actions.add(action)
            assert uses == EXPECTED_ACTION_PINS[action]
            assert uses == neighbour_pins[action]
        run_cmd = step.get("run", "")
        assert "inputs." not in run_cmd, "workflow inputs must pass through env, not shell interpolation"

    assert seen_actions == set(EXPECTED_ACTION_PINS)

    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}

    run_step = next(step for step in job["steps"] if "smoke_script_home_upgrade.py" in step.get("run", ""))
    assert run_step["env"] == {
        "CANDIDATE_WHEEL_URL": "${{ inputs.wheel_url }}",
        "EVIDENCE_PATH": "${{ runner.temp }}/script-home-upgrade-${{ matrix.os }}.json",
    }

    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "${{ runner.temp }}/script-home-upgrade-${{ matrix.os }}.json"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == 7


@pytest.mark.parametrize(
    ("spec", "expected_version"),
    [
        (smoke.DEFAULT_CANDIDATE_WHEEL_SPEC, "3.2.15rc8"),
        (
            "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc9/"
            "avibe_os-3.2.15rc9-py3-none-any.whl#sha256=" + "a" * 64,
            "3.2.15rc9",
        ),
        (
            "https://github.com/avibe-bot/avibe/releases/download/v3.2.15/"
            "avibe_os-3.2.15-py3-none-any.whl#sha256=" + "b" * 64,
            "3.2.15",
        ),
    ],
)
def test_parse_candidate_wheel_spec_accepts_pinned_release_wheels(spec: str, expected_version: str):
    url, digest, filename, version = smoke.parse_candidate_wheel_spec(spec)
    assert url.startswith("https://github.com/avibe-bot/avibe/releases/download/")
    assert len(digest) == 64
    assert filename == f"avibe_os-{expected_version}-py3-none-any.whl"
    assert version == expected_version


@pytest.mark.parametrize(
    "bad_spec",
    [
        "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc8/avibe_os-3.2.15rc8-py3-none-any.whl",
        "https://evil.example/avibe_os-3.2.15rc8-py3-none-any.whl#sha256=" + "a" * 64,
        "http://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc8/avibe_os-3.2.15rc8-py3-none-any.whl#sha256="
        + "a" * 64,
        "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc8/avibe_os-3.2.15rc8-py3-none-any.whl#sha256=deadbeef",
        "https://github.com/avibe-bot/avibe/releases/download/../evil/avibe_os-3.2.15rc8-py3-none-any.whl#sha256="
        + "a" * 64,
        "https://github.com/avibe-bot/avibe/releases/download/./avibe_os-3.2.15rc8-py3-none-any.whl#sha256="
        + "a" * 64,
        "https://github.com/avibe-bot/avibe/releases/download/../avibe_os-3.2.15rc8-py3-none-any.whl#sha256="
        + "a" * 64,
        "https://github.com/avibe-bot/avibe/releases/download/v3..15/avibe_os-3.2.15rc8-py3-none-any.whl#sha256="
        + "a" * 64,
    ],
)
def test_parse_candidate_wheel_spec_rejects_unpinned_or_foreign_urls(bad_spec: str):
    with pytest.raises(ValueError):
        smoke.parse_candidate_wheel_spec(bad_spec)


@pytest.mark.parametrize("platform_name", ["darwin", "linux", "win32"])
def test_evaluate_evidence_passes_and_validates_closed_fields(platform_name: str):
    evidence = smoke.evaluate_evidence(_all_passing_checks(), platform_name=platform_name)
    assert evidence["ok"] is True
    assert evidence["verdict"] == "PASS"
    assert evidence["platform"] == platform_name
    assert evidence["upgrade_invoked_by"] == "old-cli"
    assert evidence["upgrade_restart_supervisor"] == "candidate"
    assert evidence["candidate_cli_version_matches"] is True
    assert evidence["restart_from_candidate_ok"] is True
    assert evidence["stop_from_candidate_ok"] is True
    smoke.validate_closed_evidence(evidence)


@pytest.mark.parametrize(
    ("mutated_key", "mutated_value"),
    [
        ("install_3_2_14_rc", 1),
        ("start_3_2_14_rc", 1),
        ("version_before_is_3_2_14", False),
        ("db_message_count_before", 0),
        ("upgrade_rc", 1),
        ("restart_completed", False),
        ("old_service_stopped", False),
        ("no_leftover_old_process", False),
        ("new_service_running", False),
        ("new_version_matches_candidate", False),
        ("new_service_version_matches_candidate", False),
        ("candidate_cli_version_matches", False),
        ("upgrade_restart_supervisor", "old"),
        ("upgrade_restart_supervisor", "unknown"),
        ("same_home_db_intact", False),
        ("db_message_count_after", 0),
        ("restart_from_candidate_rc", 1),
        ("restart_from_candidate_ok", False),
        ("stop_from_candidate_rc", 1),
        ("stop_from_candidate_ok", False),
        ("second_home_untouched", False),
        ("cleanup_stopped", False),
        ("cleanup_unverified_live_count", 1),
        ("cleanup_verified_survivor_count", 1),
    ],
)
def test_evaluate_evidence_fails_closed_on_any_broken_assertion(mutated_key: str, mutated_value: object):
    checks = _all_passing_checks()
    checks[mutated_key] = mutated_value
    evidence = smoke.evaluate_evidence(checks, platform_name="darwin")
    assert evidence["ok"] is False
    assert evidence["verdict"] == "FAIL"


def test_validate_closed_evidence_rejects_extra_keys_and_bad_types():
    valid = smoke.evaluate_evidence(_all_passing_checks(), platform_name="win32")

    with pytest.raises(ValueError, match="key mismatch"):
        smoke.validate_closed_evidence({**valid, "extra": "leak"})
    with pytest.raises(ValueError, match="unsupported platform"):
        smoke.validate_closed_evidence({**valid, "platform": "freebsd"})
    with pytest.raises(ValueError, match="unsupported verdict"):
        smoke.validate_closed_evidence({**valid, "verdict": "MAYBE"})
    with pytest.raises(ValueError, match="unsupported upgrade_invoked_by"):
        smoke.validate_closed_evidence({**valid, "upgrade_invoked_by": "new-cli"})
    with pytest.raises(ValueError, match="unsupported upgrade_restart_supervisor"):
        smoke.validate_closed_evidence({**valid, "upgrade_restart_supervisor": "other"})
    with pytest.raises(ValueError, match="must be bool"):
        smoke.validate_closed_evidence({**valid, "ok": 1})
    with pytest.raises(ValueError, match="must be int"):
        smoke.validate_closed_evidence({**valid, "upgrade_rc": False})


def test_build_isolated_env_disables_background_installers_and_strips_tokens(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "abc")
    env_posix = smoke.build_isolated_env(
        avibe_home=tmp_path / "home",
        iso_profile=tmp_path / "profile",
        bin_dir=tmp_path / "bin",
        tmp_dir=tmp_path / "tmp",
        platform_name="darwin",
    )
    assert "GITHUB_TOKEN" not in env_posix
    assert "AVIBE_DESKTOP_RUNTIME_ID" not in env_posix
    assert env_posix["AVIBE_HOME"] == str(tmp_path / "home")
    assert env_posix["VIBE_STARTUP_DEPENDENCY_RECONCILE"] == "0"
    assert env_posix["VIBE_ASKILL_AUTO_UPDATE"] == "0"
    assert env_posix["VIBE_INSTALL_SKIP_ASKILL"] == "1"

    env_win = smoke.build_isolated_env(
        avibe_home=tmp_path / "home",
        iso_profile=tmp_path / "profile",
        bin_dir=tmp_path / "bin",
        tmp_dir=tmp_path / "tmp",
        platform_name="win32",
    )
    assert env_win["USERPROFILE"] == str(tmp_path / "profile")
    assert env_win["UV_TOOL_BIN_DIR"] == str(tmp_path / "bin")


def test_seed_home_config_writes_isolated_config_without_avibe_home_env(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    target_home = tmp_path / "home-primary"
    iso_profile = tmp_path / "profile"
    bin_dir = tmp_path / "bin"
    tmp_dir = tmp_path / "tmp"
    for directory in (target_home, iso_profile, bin_dir, tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    smoke.seed_home_config(
        target_home,
        port=16543,
        iso_profile=iso_profile,
        bin_dir=bin_dir,
        tmp_dir=tmp_dir,
    )
    payload = json.loads((target_home / "config" / "config.json").read_text(encoding="utf-8"))
    assert payload["ui"]["setup_port"] == 16543
    assert payload["ui"]["open_browser"] is False
    assert payload["model_hub"]["enabled"] is False
    assert payload["update"]["auto_update"] is False


def test_terminate_recorded_pids_refuses_recycled_and_unverified_pids(monkeypatch, tmp_path: Path):
    home_a = (tmp_path / "home-a").resolve()
    home_a.mkdir()
    signalled: list[tuple[int, str]] = []

    class RecycledProc:
        def __init__(self, pid: int):
            self.pid = pid

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return smoke.psutil.STATUS_RUNNING

        def create_time(self) -> float:
            return 2000.0

        def cmdline(self) -> list[str]:
            return ["/usr/bin/unrelated"]

        def environ(self) -> dict[str, str]:
            return {}

        def terminate(self) -> None:
            signalled.append((self.pid, "terminate"))

        def kill(self) -> None:
            signalled.append((self.pid, "kill"))

    monkeypatch.setattr(smoke, "pid_alive", lambda pid: pid in {4001, 4002})
    monkeypatch.setattr(smoke.psutil, "Process", RecycledProc)

    recycled = smoke.RecordedProcess(
        pid=4001,
        create_time=1000.0,
        cmdline=("python3", "main.py"),
        avibe_home=home_a,
        verified=True,
    )
    unverified = smoke.RecordedProcess(
        pid=4002,
        create_time=1000.0,
        cmdline=None,
        avibe_home=home_a,
        verified=False,
    )
    refused, unverified_count, survivors = smoke.terminate_recorded_pids(
        [recycled, unverified],
        terminate_wait_seconds=0.0,
    )
    assert signalled == []
    assert refused == 1
    assert unverified_count == 1
    assert survivors == 0


def test_terminate_recorded_pids_counts_verified_survivor_and_fails_closed(monkeypatch, tmp_path: Path):
    home_a = (tmp_path / "home-a").resolve()
    home_a.mkdir()
    signalled: list[tuple[int, str]] = []

    class ImmortalProc:
        def __init__(self, pid: int):
            self.pid = pid

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return smoke.psutil.STATUS_RUNNING

        def create_time(self) -> float:
            return 1000.0

        def cmdline(self) -> list[str]:
            return ["python3", "main.py"]

        def environ(self) -> dict[str, str]:
            return {"AVIBE_HOME": str(home_a)}

        def terminate(self) -> None:
            signalled.append((self.pid, "terminate"))

        def kill(self) -> None:
            signalled.append((self.pid, "kill"))

        def wait(self, timeout: float | None = None) -> int | None:
            return None

    monkeypatch.setattr(smoke, "pid_alive", lambda pid: pid == 4100)
    monkeypatch.setattr(smoke.psutil, "Process", ImmortalProc)

    rec = smoke.RecordedProcess(
        pid=4100,
        create_time=1000.0,
        cmdline=("python3", "main.py"),
        avibe_home=home_a,
        verified=True,
    )
    refused, unverified_count, survivors = smoke.terminate_recorded_pids([rec], terminate_wait_seconds=0.0)
    assert signalled == [(4100, "terminate"), (4100, "kill")]
    assert refused == 0
    assert unverified_count == 0
    assert survivors == 1

    checks = _all_passing_checks()
    checks["cleanup_verified_survivor_count"] = survivors
    evidence = smoke.evaluate_evidence(checks, platform_name="linux")
    assert evidence["ok"] is False
    assert evidence["verdict"] == "FAIL"


def test_read_service_lock_version_requires_matching_pid_and_running_phase(tmp_path: Path):
    home = tmp_path / "home"
    (home / "runtime").mkdir(parents=True)
    lock_path = home / "runtime" / "service.lock"
    lock_path.write_text(
        json.dumps({"pid": 3001, "phase": "running", "avibe_version": "3.2.15rc8"}),
        encoding="utf-8",
    )
    assert smoke.read_service_lock_version(home, expected_pid=3001) == "3.2.15rc8"
    assert smoke.read_service_lock_version(home, expected_pid=9999) is None

    lock_path.write_text(
        json.dumps({"pid": 3001, "phase": "starting", "avibe_version": "3.2.15rc8"}),
        encoding="utf-8",
    )
    assert smoke.read_service_lock_version(home, expected_pid=3001) is None


def test_wait_for_restart_complete_fails_closed_when_settle_predicate_never_holds(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    runtime_dir = home / "runtime"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "restart_status.json").write_text(
        json.dumps({"job_id": "job-1", "state": "succeeded", "ok": True}),
        encoding="utf-8",
    )
    stale_snap = smoke.HomeSnapshot(
        service_pid=2001,
        ui_pid=2002,
        service_create_time=2000.0,
        ui_create_time=2000.0,
        ready_ok=True,
        api_version="3.2.14",
        service_lock_version="3.2.14",
    )
    monkeypatch.setattr(smoke, "snapshot_home", lambda _home, *, port: stale_snap)
    monkeypatch.setattr(smoke, "pid_alive", lambda _pid: False)

    ok, snap, job_id, _sup = smoke.wait_for_restart_complete(
        home,
        port=16543,
        old_service_pid=1001,
        old_ui_pid=1002,
        expected_version="3.2.15rc8",
        timeout=1.0,
        settle_timeout=0.0,
    )
    assert ok is False
    assert snap == stale_snap
    assert job_id == "job-1"

    # A stale succeeded record with previous_job_id must NOT satisfy a subsequent restart wait,
    # even when polling executes against an otherwise-valid settled candidate snapshot.
    valid_settled_snap = smoke.HomeSnapshot(
        service_pid=2001,
        ui_pid=2002,
        service_create_time=2000.0,
        ui_create_time=2000.0,
        ready_ok=True,
        api_version="3.2.15rc8",
        service_lock_version="3.2.15rc8",
    )
    monkeypatch.setattr(smoke, "snapshot_home", lambda _home, *, port: valid_settled_snap)
    ok_prev, _snap_prev, prev_job_id, _sup2 = smoke.wait_for_restart_complete(
        home,
        port=16543,
        old_service_pid=1001,
        old_ui_pid=1002,
        expected_version="3.2.15rc8",
        previous_job_id="job-1",
        timeout=0.05,
        settle_timeout=0.05,
    )
    assert ok_prev is False
    assert prev_job_id is None


def test_classify_restart_supervisor():
    assert (
        smoke.extract_install_generation_id(
            r"C:\tmp\home\runtime\install-generations\gen-new\uv\tools\avibe-os\Scripts\python.exe"
        )
        == "gen-new"
    )
    assert (
        smoke.extract_install_generation_id(
            "/private/var/folders/x/home/runtime/install-generations/gen-old/uv/tools/avibe-os/bin/python"
        )
        == "gen-old"
    )
    assert smoke.classify_restart_supervisor("gen-new", old_service_gen="gen-old", new_service_gen="gen-new") == "candidate"
    assert smoke.classify_restart_supervisor("gen-old", old_service_gen="gen-old", new_service_gen="gen-new") == "old"
    assert smoke.classify_restart_supervisor("gen-other", old_service_gen="gen-old", new_service_gen="gen-new") == "unknown"
    assert smoke.classify_restart_supervisor(None, old_service_gen="gen-old", new_service_gen="gen-new") == "unknown"
    assert smoke.classify_restart_supervisor("gen-new", old_service_gen="gen-new", new_service_gen="gen-new") == "unknown"


def test_wait_for_no_leftover_old_processes_tracks_pre_upgrade_identities_and_fails_closed(
    monkeypatch,
    tmp_path: Path,
):
    home = tmp_path / "home"
    home.mkdir()
    polls = iter([1000.0, None])
    monkeypatch.setattr(smoke, "pid_create_time", lambda pid: next(polls) if pid == 1001 else None)
    monkeypatch.setattr(smoke.time, "sleep", lambda _s: None)

    assert smoke.wait_for_no_leftover_old_processes(old_identities={1001: 1000.0}, timeout=5.0) is True

    # Recycled PID with a newer create_time is not a leftover old process.
    monkeypatch.setattr(smoke, "pid_create_time", lambda pid: 2000.0 if pid == 1001 else None)
    assert smoke.wait_for_no_leftover_old_processes(old_identities={1001: 1000.0}, timeout=0.0) is True

    # Still-alive old process identity fails closed.
    monkeypatch.setattr(smoke, "pid_create_time", lambda pid: 1000.0 if pid == 1001 else None)
    assert smoke.wait_for_no_leftover_old_processes(old_identities={1001: 1000.0}, timeout=0.0) is False

    # wait_for_home_fully_stopped fails closed if any home PID remains live after stop.
    monkeypatch.setattr(smoke, "pid_create_time", lambda _pid: None)
    monkeypatch.setattr(smoke, "find_home_live_pids", lambda _home: {3001})
    assert smoke.wait_for_home_fully_stopped(home, old_identities={1001: 1000.0}, timeout=0.0) is False
    monkeypatch.setattr(smoke, "find_home_live_pids", lambda _home: set())
    assert smoke.wait_for_home_fully_stopped(home, old_identities={1001: 1000.0}, timeout=0.0) is True


def test_run_smoke_writes_evidence_and_runs_fallback_cleanup_when_stop_times_out(monkeypatch, tmp_path: Path):
    import subprocess

    evidence_path = tmp_path / "evidence.json"
    work_root = tmp_path / "work"
    work_root.mkdir()
    vibe_name = "vibe.exe" if smoke.sys.platform == "win32" else "vibe"
    bin_dir = work_root / "isolated-profile" / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / vibe_name).write_text("stub\n", encoding="utf-8")

    fallback_called = {"count": 0}

    def fake_download(_url, dest, _sha256, **_kwargs):
        dest.write_bytes(b"wheel")
        return dest

    def fake_install(**_kwargs):
        return subprocess.CompletedProcess(["install"], 1, stdout="", stderr="boom")

    def fake_stop(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["vibe", "stop"], timeout=120)

    def fake_terminate(_recorded, **_kwargs):
        fallback_called["count"] += 1
        return 0, 0, 0

    monkeypatch.setattr(smoke, "download_verified", fake_download)
    monkeypatch.setattr(smoke, "_install_v3_2_14_script_home", fake_install)
    monkeypatch.setattr(smoke.subprocess, "run", fake_stop)
    monkeypatch.setattr(smoke, "terminate_recorded_pids", fake_terminate)

    with pytest.raises(RuntimeError, match="3.2.14 install failed"):
        smoke.run_smoke(work_root, evidence_path, candidate_wheel_spec=smoke.DEFAULT_CANDIDATE_WHEEL_SPEC)

    assert fallback_called["count"] == 1
    loaded = json.loads(evidence_path.read_text(encoding="utf-8"))
    smoke.validate_closed_evidence(loaded)
    assert loaded["ok"] is False
    assert loaded["verdict"] == "FAIL"
    assert loaded["cleanup_stopped"] is False
