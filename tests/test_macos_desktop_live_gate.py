"""Focused contract tests for the standing macOS Desktop live gate."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from unittest import mock
import pytest
import yaml

from scripts import run_macos_desktop_live_gate as gate

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/macos-desktop-live-gate.yml"


@pytest.mark.parametrize(("tag", "mode", "desktop_ver", "pkg_ver"), [("v3.2.14", "stable", "3.2.14", "3.2.14"), ("v3.2.15", "stable", "3.2.15", "3.2.15"), ("gh-v3.2.15rc12", "rc", "3.2.15-rc.12", "3.2.15rc12")])
def test_parse_release_tag_derives_canonical_macos_dmg_url(tag: str, mode: str, desktop_ver: str, pkg_ver: str) -> None:
    spec = gate.parse_release_tag(tag)
    assert (spec.mode, spec.desktop_version, spec.package_version) == (mode, desktop_ver, pkg_ver)
    assert spec.dmg_url == f"https://github.com/avibe-bot/avibe/releases/download/{tag}/Avibe_{desktop_ver}_aarch64-apple-darwin.dmg"


@pytest.mark.parametrize("bad_tag", ["", "3.2.14", "v3.2.14\n", "v3.2.14rc1", "gh-v3.2.15", "gh-v3.2.15rc0", "v3.2.14;id", "../v3.2.14"])
def test_parse_release_tag_rejects_non_canonical_tags(bad_tag: str) -> None:
    with pytest.raises(gate.GateError) as exc:
        gate.parse_release_tag(bad_tag, "invalid_target_tag")
    assert exc.value.code == "invalid_target_tag"


@pytest.mark.parametrize(("prev_tag", "target_tag", "expected_action"), [("v3.2.14", "gh-v3.2.15rc12", "prerelease_opt_in"), ("gh-v3.2.15rc11", "gh-v3.2.15rc12", "rc_explicit_check"), ("gh-v3.2.15rc12", "v3.2.15", "rc_explicit_check"), ("v3.2.14", "v3.2.15", "stable_explicit_check")])
def test_plan_self_update_selects_check_action(prev_tag: str, target_tag: str, expected_action: str) -> None:
    assert gate.plan_self_update(prev_tag, target_tag)["check_action"] == expected_action


@pytest.mark.parametrize(("prev_tag", "target_tag"), [("v3.2.15", "v3.2.15"), ("v3.2.15", "gh-v3.2.15rc12"), ("gh-v3.2.15rc12", "gh-v3.2.15rc11"), ("v3.2.15", "v3.2.14")])
def test_plan_self_update_rejects_non_forward_targets(prev_tag: str, target_tag: str) -> None:
    with pytest.raises(gate.GateError) as exc:
        gate.plan_self_update(prev_tag, target_tag)
    assert exc.value.code == "target_not_forward_from_previous"


def test_evaluate_single_runtime_and_zombie_reaping() -> None:
    good = [
        {"pid": 100, "role": "desktop_app", "runtime_slot": None},
        {"pid": 200, "role": "runtime_service", "runtime_slot": "3.2.15rc12/2ad7dd16279359c1"},
        {"pid": 201, "role": "runtime_ui", "runtime_slot": "3.2.15rc12/2ad7dd16279359c1"},
    ]
    assert gate.evaluate_single_runtime(good, "3.2.15rc12/2ad7dd16", 100) == {
        "app": 100, "service": 200, "ui": 201, "slots": ["3.2.15rc12/2ad7dd16279359c1"],
    }
    with pytest.raises(gate.GateError) as exc:
        gate.evaluate_single_runtime([*good, {"pid": 199, "role": "runtime_service", "runtime_slot": "3.2.14/39ab417e"}], "3.2.15rc12/2ad7dd16", 100)
    assert exc.value.code == "process_invariant_failed"
    exited = mock.Mock(pid=100)
    exited.poll.return_value = 0
    with mock.patch.object(gate.base, "pid_alive", return_value=True):
        assert gate._is_pid_running(100, exited) is False


def test_workflow_security_boundaries() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    on_block = doc.get("on", doc.get(True))
    assert set(on_block.keys()) == {"workflow_dispatch"}
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"previous_tag", "target_tag", "run_rollback", "rollback_row", "run_ipc_continuity"}
    assert inputs["run_ipc_continuity"]["type"] == "boolean"
    assert inputs["run_ipc_continuity"]["default"] is False
    assert inputs["run_ipc_continuity"]["required"] is False
    assert [(name, step["env"]["MACOS_GATE_IPC_CONTINUITY"]) for name, job in doc["jobs"].items()
            for step in job["steps"] if "MACOS_GATE_IPC_CONTINUITY" in step.get("env", {})] == [
                ("self-update", "${{ inputs.run_ipc_continuity }}")
            ]
    assert inputs["run_rollback"]["type"] == "boolean"
    assert inputs["run_rollback"]["default"] is False
    assert inputs["rollback_row"]["type"] == "choice"
    assert inputs["rollback_row"]["default"] == "all"
    assert inputs["rollback_row"]["options"] == ["all", "way_back_unapproved_exits_cleanly"]
    assert doc["permissions"] == {"contents": "read"}
    assert set(doc["jobs"].keys()) == {"relaunch", "self-update", "rollback"}
    assert "inputs.run_rollback == true" in doc["jobs"]["rollback"]["if"]
    assert not re.search(r"\bsecrets\.[A-Za-z0-9_]", raw)
    for job in doc["jobs"].values():
        assert job["runs-on"] == "macos-26"
        assert "refs/heads/master" in job["if"]
        assert "workflow_dispatch" in job["if"]


def test_cleanup_case_kills_only_recorded_runtime_pids(tmp_path: Path) -> None:
    rows = [{"pid": 101, "role": "desktop_app"}, {"pid": 202, "role": "runtime_service"}, {"pid": 303, "role": "other"}, {"pid": 404, "role": "desktop_app"}]
    killed: list[tuple[int, int]] = []
    with mock.patch.object(gate.intel_smoke, "stop_bundled_runtime") as stop_rt, mock.patch.object(gate, "_ps_case", return_value=rows), mock.patch.object(gate.os, "kill", side_effect=lambda p, s: killed.append((p, s))), mock.patch.object(gate.time, "sleep"):
        gate._cleanup_case(tmp_path, tmp_path, [{"runtime_version": "3.2.15rc12"}], {}, {101, 202, 303, 999})
    assert stop_rt.call_count == 1
    app, both = [(101, 15), (101, 9), (101, 9)], [(pid, sig) for sig in (15, 9, 9) for pid in (101, 202)]
    assert killed == app + both


def _open_app_world(root: Path, stops: list[str]) -> tuple[dict[int, dict[str, object]], dict[str, object]]:
    """A row's processes as on 2027-01-01: whoever stops the service under an open App gets
    a new one, and the start the App had begun goes on after the App has ended."""
    slot = "3.3.1rc4/44f1dc5243d9746b"
    world: dict[int, dict[str, object]] = {
        pid: {"pid": pid, "role": role, "runtime_slot": None if role == "desktop_app" else slot}
        for pid, role in ((1, "desktop_app"), (2, "runtime_service"), (3, "runtime_ui"))
    }

    def ps_case(_root: Path) -> list[dict[str, object]]:
        rows = list(world.values())
        if world.pop(4411, None):  # the start turns into what it starts
            world.update({pid: {"pid": pid, "role": role, "runtime_slot": slot} for pid, role in ((4413, "runtime_service"), (4416, "runtime_ui"))})
        return rows

    def stop(*_args: object) -> None:
        stops.append("app open" if 1 in world else "app closed")
        for pid in (2, 3):
            world.pop(pid, None)
        if 1 in world or stops[0] == "late start":
            world[4411] = {"pid": 4411, "role": "other", "runtime_slot": slot}

    return world, {"_ps_case": ps_case, "_kill_quiet": lambda pid, _sig: world.pop(pid, None), "stop": stop}


@pytest.mark.parametrize("late_start", [False, True])
def test_rollback_row_cleanup_closes_the_app_before_it_stops_the_service(tmp_path: Path, late_start: bool) -> None:
    stops = ["late start"] if late_start else []
    world, fakes = _open_app_world(tmp_path, stops)
    row_result: dict[str, object] = {"row": "x"}
    with (
        mock.patch.object(gate, "_ps_case", side_effect=fakes["_ps_case"]),
        mock.patch.object(gate, "_kill_quiet", side_effect=fakes["_kill_quiet"]),
        mock.patch.object(gate.intel_smoke, "stop_bundled_runtime", side_effect=fakes["stop"]),
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=[]),
        mock.patch.object(gate.intel_smoke, "occupied", return_value=False),
        mock.patch.object(gate.time, "sleep"),
    ):
        gate._cleanup_rollback_row("row_x", tmp_path, tmp_path / "h", [{}], {}, set(), row_result)
    assert stops[-1] == "app closed"
    assert world == {}
    # What was still running after the stop is ended, and the report says so.
    assert ("ended_after_stop" in row_result) is late_start


@pytest.mark.parametrize("row_error", [None, gate.GateError("x_workbench_not_hydrated", "product_failure"), ValueError("Smoke assertion failed")])
@pytest.mark.parametrize("cleanup_error", [gate.GateError("x_cleanup_timeout", "product_failure", {"step": "x_cleanup"}), OSError("ps")])
def test_a_failed_cleanup_stands_beside_the_rows_own_result(tmp_path: Path, row_error: Exception | None, cleanup_error: Exception) -> None:
    def row(*_args: object, **_kwargs: object) -> dict[str, object]:
        row_result: dict[str, object] = {}
        try:
            if row_error:
                raise row_error
            row_result.update({"row": "way_back", "hard_case_outcome": "hard_case_open_held"})
            return row_result
        finally:
            gate._cleanup_rollback_row("x", tmp_path, tmp_path / "h", [], {}, set(), row_result)

    ref = {"dmg_sha256": "a" * 64, "manifest": {"runtime_version": "3.3.1rc6", "archive_sha256": "b" * 64}}
    flushed: list[dict[str, object]] = []
    with (
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(gate, "_cleanup_rollback_row_processes", side_effect=cleanup_error),
        mock.patch.object(gate, "_lingering_row_open_pids", return_value=[]),
        mock.patch.object(gate, "_run_rollback_unapproved_exits_cleanly_row", side_effect=row),
        mock.patch.object(gate, "_run_rollback_way_back_row") as later,
        pytest.raises(gate.GateError) as top,
    ):
        gate.run_rollback("gh-v3.3.1rc4", "gh-v3.3.1rc6", tmp_path / "case", tmp_path / "dl", token=None, on_row_done=lambda s: flushed.append(dict(s)))
    name = "way_back_unapproved_exits_cleanly"
    shown = flushed[-1]["rows"][name]
    if row_error is None:
        assert shown["status"] == "pass" and shown["result"]["row"] == "way_back"
        assert top.value.code == "rollback_cleanup_failed" and top.value.detail["failed_rows"] == []
    else:
        assert shown["status"] == "fail"
        assert shown["error_code"] == getattr(row_error, "code", "ValueError")
        assert top.value.code == "rollback_rows_failed" and top.value.detail["failed_rows"] == [name]
    assert shown["cleanup"]["error_code"] == getattr(cleanup_error, "code", "OSError")
    assert top.value.detail["failed_cleanups"] == [name]
    assert later.call_count == 0 and len(flushed[-1]["aborted_remaining_rows"]) == 6


@pytest.mark.skipif(sys.platform != "darwin", reason="osacompile is macOS-only")
@pytest.mark.parametrize("name", ["_QUIT_TRIGGER_OSA", "_QUIT_CLICK_OSA", "_GATEKEEPER_OPEN_CLICK_OSA", "_WINDOW_DIAG_OSA"])
def test_embedded_applescripts_compile_cleanly_on_macos(tmp_path: Path, name: str) -> None:
    out_scpt = tmp_path / f"{name}.scpt"
    cp = subprocess.run(["/usr/bin/osacompile", "-o", str(out_scpt), "-"], input=getattr(gate, name).encode("utf-8"), capture_output=True, timeout=15, check=False)
    assert cp.returncode == 0, cp.stderr.decode("utf-8", errors="replace")


def test_osascript_fails_loudly_on_nonzero_returncode() -> None:
    fake = subprocess.CompletedProcess(["/usr/bin/osascript"], 1, b"", b"syntax error (-2741)")
    with mock.patch.object(gate.subprocess, "run", return_value=fake), pytest.raises(gate.GateError) as exc:
        gate._osascript("broken", "123", step="cycle_1_trigger")
    assert exc.value.code == "cycle_1_trigger_osascript_failed"
    assert exc.value.detail == {"step": "cycle_1_trigger", "returncode": 1, "stderr": "syntax error (-2741)", "stdout": ""}


@pytest.mark.parametrize("response_status", [403, 503])
def test_ipc_setup_keeps_http_status_without_echoing_a_failed_reply(response_status):
    csrf = mock.Mock(status=200)
    csrf.read.return_value = b'{"csrf_token":"csrf-placeholder"}'
    refused = mock.Mock(status=response_status)
    refused.read.return_value = b"not JSON: response-placeholder"
    with mock.patch.object(gate, "HTTPConnection") as connection:
        connection.return_value.getresponse.side_effect = [csrf, refused]
        with pytest.raises(gate.GateError) as exc:
            gate._local_request("POST", "/api/models/sources", {"key": "request-placeholder"}, ipc_setup=True)
    assert exc.value.code == "ipc_source_setup"
    assert exc.value.detail == {"method": "POST", "path": "/api/models/sources", "status": response_status, "reason": "http"}
    refused.read.assert_not_called()
    assert connection.return_value.request.call_count == 2  # CSRF, then exactly one write.


def test_ipc_setup_stops_at_csrf_failure_and_reports_only_that_request():
    with mock.patch.object(gate, "HTTPConnection") as connection:
        connection.return_value.getresponse.return_value.status = 401
        with pytest.raises(gate.GateError) as exc:
            gate._local_request("PUT", "/api/models/agents/vibey/models", {}, ipc_setup=True)
    assert exc.value.detail == {"method": "GET", "path": "/api/csrf-token", "status": 401, "reason": "http"}
    assert connection.return_value.request.call_count == 1


@pytest.mark.parametrize("status,reason", [(None, "timeout"), (200, "invalid_json")])
def test_ipc_setup_distinguishes_no_response_from_malformed_success(status, reason):
    with mock.patch.object(gate, "HTTPConnection") as connection:
        response = connection.return_value.getresponse
        if status is None:
            response.side_effect = TimeoutError("transport-placeholder")
        else:
            response.return_value.status = status
            response.return_value.read.return_value = b"response-placeholder"
        with pytest.raises(gate.GateError) as exc:
            gate._local_request("GET", "/api/models/sources", ipc_setup=True)
    assert exc.value.detail == {"method": "GET", "path": "/api/models/sources", "status": status, "reason": reason}


def test_ipc_setup_launches_with_writable_workbench_defaults(tmp_path, monkeypatch):
    import runpy
    from config.v2_config import AGENT_CREDENTIAL_SECTIONS, V2Config, config_recovery_refusal

    class BeforeLaunch(Exception):
        pass

    # Use the checkout as the installed package, without pip, a listener or an App.
    def run_seed(row, interpreter, flags, script, port):
        assert interpreter == tmp_path / "h/ipc-row/old/bin/python" and flags == "-IB"
        with monkeypatch.context() as patch:
            patch.setenv("AVIBE_HOME", row.env["AVIBE_HOME"])
            patch.setenv("HOME", row.env["HOME"])
            patch.setattr(sys, "argv", [str(script), port])
            patch.chdir(row.root)
            runpy.run_path(str(script), run_name="__main__")

    monkeypatch.setenv("MACOS_GATE_IPC_CONTINUITY", "true")
    with (
        mock.patch.object(gate.intel_smoke, "occupied", return_value=False),
        mock.patch.object(gate, "_extract_signed_app", return_value={"app": tmp_path, "manifest": {}}),
        mock.patch.object(gate.base, "verified_wheel"),
        mock.patch.object(gate.witness.Row, "install", lambda row, wheel: row.root.mkdir()),
        mock.patch.object(gate.witness.Row, "command", run_seed),
        mock.patch.object(gate, "_launch_and_hydrate", side_effect=BeforeLaunch),
        mock.patch.object(gate, "_cleanup_case"),
        pytest.raises(BeforeLaunch),
    ):
        gate.run_self_update("gh-v3.2.15rc22", "gh-v3.2.15rc24", tmp_path, tmp_path, token=None)

    config = V2Config.load(tmp_path / "h/.avibe/config/config.json")
    assert config_recovery_refusal(config, *AGENT_CREDENTIAL_SECTIONS) is None
    assert not config.load_warnings and config.setup_completed
    assert config.model_hub.enabled and not config.model_hub.sources
    assert not config.platforms.enabled and config.platforms.primary == "avibe"
    assert (config.ui.setup_host, config.ui.setup_port) == ("127.0.0.1", gate.PORT)


def test_ipc_setup_waits_for_both_startup_dependencies_before_configuring_the_source():
    helper = {"id": "avault", "installed": True, "status": "ready"}
    engine = {"id": "model-hub-engine", "installed": True, "status": "ready"}
    request = mock.Mock(side_effect=[(200, {"deps": deps}) for deps in ([helper], [engine], [engine, helper])])
    with mock.patch.object(gate, "time", wraps=gate.time) as clock:
        clock.sleep.return_value = None
        gate._wait_ipc_dependencies(request)
    assert request.call_args_list == [mock.call("GET", "/api/dependencies?id=avault&id=model-hub-engine")] * 3


def test_ipc_setup_cannot_continue_after_dependency_timeout():
    request = mock.Mock(return_value=(200, {"deps": [{"id": "avault", "installed": True, "status": "ready"}]}))
    with mock.patch.object(gate, "time") as clock, pytest.raises(gate.GateError) as exc:
        clock.monotonic.side_effect = [0, 999]
        gate._wait_ipc_dependencies(request)
    assert exc.value.detail == {"method": "GET", "path": "/api/dependencies", "status": 200, "reason": "engine_not_ready"}


def test_main_persists_error_detail_on_gate_error_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ev_dir = tmp_path / "ev"
    env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": gate.intel_smoke.REPO, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/master", "RUNNER_TEMP": str(tmp_path), "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc13"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "relaunch", "--evidence-dir", str(ev_dir)])
    with mock.patch.object(gate, "run_relaunch", side_effect=gate.GateError("cycle_1_keep_quit_dialog_not_found", "automation_click_failure", {"windows": "Avibe(12):[Avibe]", "processes": [{"pid": 12}]})):
        assert gate.main() == 1
    v1 = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert v1["error_detail"] == {"windows": "Avibe(12):[Avibe]", "processes": [{"pid": 12}]}
    with mock.patch.object(gate, "run_relaunch", side_effect=TimeoutError("port busy")):
        assert gate.main() == 1
    v2 = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert v2["error_detail"] == {"type": "TimeoutError", "message": "port busy"}


def test_rollback_helpers_plant_obstacle_cleanup_stamp_and_log_match(tmp_path: Path) -> None:
    import sqlite3

    home = tmp_path / "home"
    apps = tmp_path / "Applications"
    app_dest = apps / "Avibe.app"
    app_dest.mkdir(parents=True)

    # Obstacle planting creates a 0-byte file at trees.noindex/<target_runtime_version> and rejects traversal.
    obs = gate.plant_runtime_tree_obstacle(home, "3.2.15rc18")
    assert obs.is_file() and obs.read_bytes() == b""
    assert obs == home / gate.RUNTIME_TREES_REL / "3.2.15rc18"
    with pytest.raises(gate.GateError) as bad_obs:
        gate.plant_runtime_tree_obstacle(home, "../escape")
    assert bad_obs.value.code == "invalid_runtime_version_obstacle"

    # Cleanup check catches leftover backup / staging / record and passes once cleaned.
    backup = apps / gate.ROLLBACK_BACKUP_NAME
    backup.mkdir()
    with pytest.raises(gate.GateError) as leftover_err:
        gate.assert_rollback_cleanup(app_dest, home, expect_rolled_back=False, timeout=0.05)
    assert leftover_err.value.code == "rollback_leftovers_not_cleaned"
    backup.rmdir()
    clean = gate.assert_rollback_cleanup(app_dest, home, expect_rolled_back=False, timeout=0.1)
    assert clean == {"backup_exists": False, "staging_dirs": [], "record_exists": False, "record": None}

    rec_path = home / gate.UPDATE_ROLLBACK_REL
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(json.dumps({"state": "rolled_back", "from_version": "3.2.15-rc.17", "to_version": "3.2.15-rc.18"}), encoding="utf-8")
    rolled = gate.assert_rollback_cleanup(app_dest, home, expect_rolled_back=True, timeout=0.1)
    assert rolled["record"]["state"] == "rolled_back"

    # DB incompatible stamping bumps compatibility_epoch + alembic_version on a real WAL DB
    # and keeps vibe.sqlite byte-identical under read-only migration preflight.
    from storage import migrations

    avibe_home = tmp_path / "avibe"
    db = avibe_home / "state/vibe.sqlite"
    db.parent.mkdir(parents=True)
    migrations.run_migrations(db)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        before_epoch = int(json.loads(conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone()[0]))
    sha = gate.stamp_incompatible_database(avibe_home)
    assert len(sha) == 64
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20990101_0002",)
        assert conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone() == (str(before_epoch + 10),)
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        migrations.preflight_database(db, read_only=True)
    assert gate.base.sha256_file(db) == sha
    gate._assert_wal_missing_or_empty(avibe_home)
    wal = avibe_home / "state/vibe.sqlite-wal"
    wal.write_bytes(b"")
    gate._assert_wal_missing_or_empty(avibe_home)
    wal.write_bytes(b"dirty")
    with pytest.raises(gate.GateError) as wal_err:
        gate._assert_wal_missing_or_empty(avibe_home)
    assert wal_err.value.code == "refused_db_nonempty_wal_after_read_only_check"

    # Config port override + bootstrap log decision matching + dummy server.
    cfg = avibe_home / "config/config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"ui": {"setup_port": 5123}}), encoding="utf-8")
    with gate._DummyNonAvibeServer() as dummy:
        gate.set_config_setup_port(avibe_home, dummy.port)
        assert json.loads(cfg.read_text(encoding="utf-8"))["ui"]["setup_port"] == dummy.port
        conn_http = gate.HTTPConnection("127.0.0.1", dummy.port, timeout=3.0)
        try:
            conn_http.request("GET", "/ready")
            resp = conn_http.getresponse()
            assert resp.status == 200
            assert resp.read() == b"not-avibe\n"
        finally:
            conn_http.close()

    log_path = home / gate.BOOTSTRAP_LOG_REL
    log_path.write_text('2026-12-24T13:00:00Z update.rollback app="3.2.15-rc.18" decision="RefusedOccupied"\n', encoding="utf-8")
    assert gate.bootstrap_log_has_rollback_decision(home, "RefusedOccupied") is True
    assert gate.bootstrap_log_has_rollback_decision(home, "RolledBack") is False


def test_main_dispatches_rollback_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ev_dir = tmp_path / "ev"
    env = {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": gate.intel_smoke.REPO,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "RUNNER_TEMP": str(tmp_path),
        "MACOS_GATE_PREVIOUS_TAG": "gh-v3.2.15rc17",
        "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc18",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_dir)])
    with mock.patch.object(gate, "run_rollback", return_value={"case": "c_rollback", "rows": {}}) as run_rb:
        assert gate.main() == 0
    assert run_rb.call_count == 1
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["status"] == "pass"
    assert verdict["result"]["case"] == "c_rollback"


def test_select_restored_app_pid_never_mistakes_quitting_target_app() -> None:
    rows_quitting_target = [{"pid": 200, "role": "desktop_app", "runtime_slot": None}]
    assert gate._select_restored_app_pid(rows_quitting_target, 100, {200}, is_pid_running=lambda pid: pid == 200) is None
    rows_both = [
        {"pid": 200, "role": "desktop_app", "runtime_slot": None},
        {"pid": 300, "role": "desktop_app", "runtime_slot": None},
    ]
    assert gate._select_restored_app_pid(rows_both, 100, {200}, is_pid_running=lambda pid: pid == 200) is None
    rows_restored = [{"pid": 300, "role": "desktop_app", "runtime_slot": None}]
    assert gate._select_restored_app_pid(rows_restored, 100, {200}, is_pid_running=lambda _: False) == 300


def test_run_rollback_runs_every_row_flushes_verdict_incrementally_and_fails_at_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev_dir = tmp_path / "ev"
    ref = {"dmg_sha256": "deadbeef", "manifest": {"runtime_version": "3.2.15rc18"}}
    flushed_snapshots: list[tuple[str, int]] = []
    observed_order: list[str] = []
    real_write = gate._write_verdict

    def spy_write(evidence_dir: Path, verdict: dict[str, object]) -> str:
        res = verdict.get("result")
        rows = res["rows"] if isinstance(res, dict) and isinstance(res.get("rows"), dict) else {}
        flushed_snapshots.append((str(verdict.get("status")), len(rows)))
        observed_order[:] = list(rows.keys())
        return real_write(evidence_dir, verdict)

    env = {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": gate.intel_smoke.REPO,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "RUNNER_TEMP": str(tmp_path),
        "MACOS_GATE_PREVIOUS_TAG": "gh-v3.2.15rc17",
        "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc18",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_dir)])

    assert gate.ROLLBACK_DIAGNOSTIC_ONLY_WAY_BACK is False
    with (
        mock.patch.object(gate, "_write_verdict", side_effect=spy_write),
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=[]),
        mock.patch.object(
            gate,
            "_run_rollback_way_back_row",
            side_effect=[
                {"row": "none_ok"},
                {"row": "approved_ok"},
                {"row": "row4_ok"},
            ],
        ),
        mock.patch.object(
            gate,
            "_run_rollback_unapproved_exits_cleanly_row",
            side_effect=gate.GateError("row3_boom", "product_failure"),
        ),
        mock.patch.object(gate, "_run_rollback_refused_db_row", return_value={"row": "row5_ok"}),
        mock.patch.object(gate, "_run_rollback_refused_occupied_row", side_effect=RuntimeError("row6_boom")),
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row", return_value={"row": "row7_ok"}),
    ):
        assert gate.main() == 1

    assert flushed_snapshots == [
        ("in_progress", 1),
        ("in_progress", 2),
        ("in_progress", 3),
        ("in_progress", 4),
        ("in_progress", 5),
        ("in_progress", 6),
        ("in_progress", 7),
        ("fail", 7),
    ]
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["status"] == "fail"
    assert verdict["error_code"] == "rollback_rows_failed"
    assert verdict["error_detail"] == {"failed_rows": ["way_back_unapproved_exits_cleanly", "refused_port_occupied"]}
    assert observed_order == [
        "way_back_unapproved_exits_cleanly",
        "way_back_complete_no_quarantine",
        "way_back_complete_approved",
        "way_back_launched_service_stopped",
        "refused_database_incompatible",
        "refused_port_occupied",
        "quit_during_30s_wait",
    ]
    assert "omitted_rows" not in verdict["result"]
    assert verdict["result"]["rows"]["way_back_unapproved_exits_cleanly"]["error_code"] == "row3_boom"
    assert verdict["result"]["rows"]["refused_port_occupied"]["error_code"] == "RuntimeError"
    assert verdict["result"]["rows"]["quit_during_30s_wait"]["status"] == "pass"


def test_run_rollback_diagnostic_subset_orders_quarantine_controls_and_records_omissions(tmp_path: Path) -> None:
    ref = {"dmg_sha256": "deadbeef", "manifest": {"runtime_version": "3.2.15rc19"}}
    seen: list[tuple[str, bool, str]] = []

    def fake_way_back(
        row_name: str,
        _plan: dict[str, object],
        _ref: dict[str, object],
        _sub_root: Path,
        _dl_dir: Path,
        *,
        token: str | None,
        kill_target_service: bool,
        quarantine_mode: str = "unapproved",
    ) -> dict[str, object]:
        seen.append((row_name, kill_target_service, quarantine_mode))
        return {"row": row_name, "quarantine_mode": quarantine_mode}

    with (
        mock.patch.object(gate, "ROLLBACK_DIAGNOSTIC_ONLY_WAY_BACK", True),
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(gate, "_run_rollback_way_back_row", side_effect=fake_way_back),
        mock.patch.object(gate, "_run_rollback_unapproved_exits_cleanly_row", return_value={"row": "way_back_unapproved_exits_cleanly"}) as unapp_row,
        mock.patch.object(gate, "_run_rollback_refused_db_row") as db_row,
        mock.patch.object(gate, "_run_rollback_refused_occupied_row") as occ_row,
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row") as quit_row,
    ):
        summary = gate.run_rollback("gh-v3.2.15rc17", "gh-v3.2.15rc19", tmp_path / "case", tmp_path / "dl", token=None)

    assert seen == [
        ("way_back_complete_no_quarantine", False, "none"),
        ("way_back_complete_approved", False, "approved"),
        ("way_back_launched_service_stopped", True, "none"),
    ]
    assert unapp_row.call_count == 1
    assert list(summary["rows"].keys()) == [
        "way_back_unapproved_exits_cleanly",
        "way_back_complete_no_quarantine",
        "way_back_complete_approved",
        "way_back_launched_service_stopped",
    ]
    assert summary["diagnostic_only_way_back"] is True
    assert summary["omitted_rows"] == ["refused_database_incompatible", "refused_port_occupied", "quit_during_30s_wait"]
    assert db_row.call_count == occ_row.call_count == quit_row.call_count == 0


def test_extract_signed_app_supports_none_approved_and_unapproved_quarantine_modes(tmp_path: Path) -> None:
    spec = gate.parse_release_tag("gh-v3.2.15rc17")
    dmg = tmp_path / "Avibe.dmg"
    dmg.write_bytes(b"dmg")
    manifest = {"runtime_version": "3.2.15rc17", "archive_sha256": "a" * 64}
    seen_attrs: list[str] = []

    def fake_verify(_dmg: Path, _ver: str, attr: str, root: Path, _ev: object) -> tuple[Path, Path, dict[str, str]]:
        seen_attrs.append(attr)
        app = root / "Avibe.app"
        binary = app / "Contents/MacOS/avibe-desktop"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"bin")
        return app, binary, manifest

    def fake_clean_extract(_dmg: Path, root: Path) -> Path:
        app = root / "Avibe.app"
        binary = app / "Contents/MacOS/avibe-desktop"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"bin")
        return app

    with (
        mock.patch.object(gate.base, "signed_digest_for_tag", return_value="d" * 64),
        mock.patch.object(gate.intel_smoke, "verified_dmg", return_value=dmg),
        mock.patch.object(gate.base, "_verify_extracted_app", side_effect=fake_verify),
        mock.patch.object(gate, "_extract_unquarantined_app_from_verified_dmg", side_effect=fake_clean_extract),
        mock.patch.object(gate, "_read_quarantine_xattr", side_effect=["0081;1;Safari;", "01c1;1;Safari;", None]),
    ):
        unapp = gate._extract_signed_app(spec, tmp_path / "dl", tmp_path / "u", token=None, quarantine_mode="unapproved")
        app_ok = gate._extract_signed_app(spec, tmp_path / "dl", tmp_path / "a", token=None, quarantine_mode="approved")
        clean = gate._extract_signed_app(spec, tmp_path / "dl", tmp_path / "n", token=None, quarantine_mode="none")

    assert seen_attrs[0].startswith("0081;")
    assert seen_attrs[1].startswith("01c1;")
    assert seen_attrs[2].startswith("0081;")
    assert unapp["quarantine_mode"] == "unapproved" and unapp["initial_app_quarantine"] == "0081;1;Safari;"
    assert app_ok["quarantine_mode"] == "approved" and app_ok["initial_app_quarantine"] == "01c1;1;Safari;"
    assert clean["quarantine_mode"] == "none" and clean["initial_app_quarantine"] is None
    assert not (tmp_path / ".verify-n").exists()

    with pytest.raises(gate.GateError) as bad_mode:
        gate._extract_signed_app(spec, tmp_path / "dl", tmp_path / "bad", token=None, quarantine_mode="bogus")
    assert bad_mode.value.code == "invalid_quarantine_mode"


def test_rollback_timeout_diagnostics_parse_ps_log_tail_and_quarantine(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-launched-stop"
    app_dest = sub_root / "Applications/Avibe.app"
    app_dest.mkdir(parents=True)
    home = sub_root / "h"
    log_path = home / gate.BOOTSTRAP_LOG_REL
    log_path.parent.mkdir(parents=True)
    log_lines = [f"line-{i} {sub_root}/Applications/Avibe.app" for i in range(58)]
    log_lines.append('2026-12-25T11:15:16Z update.restart app="0.1.0" outcome="spawned"')
    log_lines.append(f"line-59 {sub_root}/Applications/Avibe.app")
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    ps_stdout = (
        f"13645 1 13645 S 0:02.45 05:10 Fri Dec 25 06:34:20 2026 {sub_root}/Applications/Avibe.app/Contents/MacOS/avibe-desktop\n"
        f"15503 13645 13645 S 0:00.01 04:40 Fri Dec 25 06:35:03 2026 /usr/bin/open -n -g {sub_root}/Applications/Avibe.app --args\n"
        f"5165 1 5165 T 0:00.00 00:30 Fri Dec 25 06:35:04 2026 /private/var/folders/aa/bb/T/AppTranslocation/UUID/d/Avibe.app/Contents/MacOS/avibe-desktop\n"
        f"99999 1 99999 S 0:00.01 00:01 Fri Dec 25 06:35:04 2026 /usr/bin/unrelated\n"
    ).encode("utf-8")
    ps_env_stdout = (
        f"5165 /private/var/folders/aa/bb/T/AppTranslocation/UUID/d/Avibe.app/Contents/MacOS/avibe-desktop SECRET_TOKEN=redact AVIBE_HOME={sub_root}/h/.avibe HOME={sub_root}/h\n"
        "8888 /private/var/folders/aa/bb/T/AppTranslocation/OTHER/d/Avibe.app/Contents/MacOS/avibe-desktop HOME=/other/row/h\n"
    ).encode("utf-8")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if cmd[0] == "/bin/ps" and "-axE" in cmd:
            return subprocess.CompletedProcess(cmd, 0, ps_env_stdout, b"")
        if cmd[0] == "/bin/ps":
            return subprocess.CompletedProcess(cmd, 0, ps_stdout, b"")
        if cmd[0] == "/usr/bin/xattr":
            return subprocess.CompletedProcess(cmd, 0, b"0081;694c8a10;Safari;\n", b"")
        if cmd[0] == "/usr/bin/sample":
            return subprocess.CompletedProcess(cmd, 0, b"Header\nCall graph:\n  1000 main\n", b"")
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        mock.patch.object(gate.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe]; Finder(200,front=false):[];"),
    ):
        diag = gate._rollback_timeout_diag(sub_root, app_dest, home)

    assert len(diag["process_details"]) == 3
    app_row, open_row, translocated_row = diag["process_details"]
    assert app_row == {
        "pid": 13645,
        "ppid": 1,
        "stat": "S",
        "cputime": "0:02.45",
        "cputime_seconds": 2.45,
        "etime": "05:10",
        "lstart": "Fri Dec 25 06:34:20 2026",
        "role": "desktop_app",
        "runtime_slot": None,
        "translocated": False,
        "command": "<case_root>/Applications/Avibe.app/Contents/MacOS/avibe-desktop",
    }
    assert open_row["pid"] == 15503
    assert open_row["ppid"] == 13645
    assert open_row["stat"] == "S"
    assert open_row["cputime"] == "0:00.01"
    assert open_row["cputime_seconds"] == 0.01
    assert open_row["role"] == "other"
    assert open_row["runtime_slot"] is None
    assert open_row["translocated"] is False
    assert open_row["command"] == "/usr/bin/open -n -g <case_root>/Applications/Avibe.app --args"
    assert translocated_row["pid"] == 5165
    assert translocated_row["stat"] == "T"
    assert translocated_row["cputime"] == "0:00.00"
    assert translocated_row["cputime_seconds"] == 0.0
    assert translocated_row["role"] == "desktop_app"
    assert translocated_row["translocated"] is True
    assert "SECRET_TOKEN" not in translocated_row["command"]
    assert "/AppTranslocation/" in translocated_row["command"]
    assert len(diag["bootstrap_log_tail"]) == 40
    assert diag["bootstrap_log_tail"][0] == "line-20 <case_root>/Applications/Avibe.app"
    assert diag["bootstrap_log_tail"][-1] == "line-59 <case_root>/Applications/Avibe.app"
    assert diag["post_spawn_log_lines"] == ["line-59 <case_root>/Applications/Avibe.app"]
    assert diag["windows"] == "CoreServicesUIAgent(500,front=true):[Avibe]; Finder(200,front=false):[];"
    assert diag["core_services_ui_agent_windows"] == ["CoreServicesUIAgent(500,front=true):[Avibe]"]
    assert diag["app_quarantine"] == "0081;694c8a10;Safari;"
    assert diag["backup_quarantine"] is None
    assert diag["desktop_samples"]["13645"] == "Call graph:\n  1000 main"
    assert diag["desktop_samples"]["5165"] == "Call graph:\n  1000 main"


def test_cleanup_rollback_row_reaps_translocated_app_and_hung_open_children(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-cleanup"
    home = sub_root / "h"
    owned: set[int] = {100}
    killed: list[tuple[int, int]] = []
    ps_case_rows = [{"pid": 5165, "role": "desktop_app", "runtime_slot": None}]
    ps_diag_rounds = [
        [{"pid": 15503, "ppid": 100, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"}],
        [],
    ]

    with (
        mock.patch.object(gate, "_ps_case", side_effect=[ps_case_rows, []]),
        mock.patch.object(gate, "_cleanup_case") as cleanup_case,
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=ps_diag_rounds),
        mock.patch.object(gate, "_kill_quiet", side_effect=lambda p, s: killed.append((p, s))),
        mock.patch.object(gate.time, "sleep"),
        mock.patch.object(gate, "_wait_zero_case_processes") as wait_zero,
        mock.patch.object(gate, "_wait_step") as wait_step,
    ):
        gate._cleanup_rollback_row("row_x", sub_root, home, [], {}, owned, {})

    assert 5165 in owned
    assert cleanup_case.call_count == 1
    assert killed == [(15503, 15)]
    assert wait_zero.call_count == 1
    assert [call.args[2] for call in wait_step.call_args_list] == ["row_x_open_cleanup", "row_x_port_release"]


def test_cleanup_rollback_row_fails_on_persistent_open_or_ps_timeout_and_aborts_later_rows(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-stuck-open"
    home = sub_root / "h"
    stuck_open = [{"pid": 15503, "ppid": 1, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"}]
    killed: list[tuple[int, int]] = []

    def real_wait_step_immediate(pred: object, timeout: float, step: str, case_root: Path) -> None:
        if not pred():  # type: ignore[operator]
            raise gate.GateError(f"{step}_timeout", "product_failure", {"step": step, "timeout_seconds": timeout})

    with (
        mock.patch.object(gate, "_ps_case", return_value=[]),
        mock.patch.object(gate, "_cleanup_case"),
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=stuck_open),
        mock.patch.object(gate, "_kill_quiet", side_effect=lambda p, s: killed.append((p, s))),
        mock.patch.object(gate.time, "sleep"),
        mock.patch.object(gate, "_wait_zero_case_processes"),
        mock.patch.object(gate, "_wait_step", side_effect=real_wait_step_immediate),
        pytest.raises(gate.GateError) as cleanup_err,
    ):
        gate._cleanup_rollback_row("way_back_unapproved_exits_cleanly", sub_root, home, [], {}, set(), {})

    assert killed == [(15503, 15), (15503, 9)]
    assert cleanup_err.value.code == "way_back_unapproved_exits_cleanly_open_cleanup_timeout"

    # P2: open visible for TERM/KILL, then confirmation `ps` times out -> MUST NOT return success.
    ps_stdout_open = f"15503 1 15503 S 0:00.01 00:05 Fri Dec 25 06:35:03 2026 /usr/bin/open -n -g {sub_root}/Applications/Avibe.app\n".encode("utf-8")
    ps_calls = 0

    def fake_ps_timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal ps_calls
        if "-axE" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        ps_calls += 1
        if ps_calls <= 2:
            return subprocess.CompletedProcess(cmd, 0, ps_stdout_open, b"")
        raise subprocess.TimeoutExpired(cmd, 15)

    killed_timeout: list[tuple[int, int]] = []
    with (
        mock.patch.object(gate, "_ps_case", return_value=[]),
        mock.patch.object(gate, "_cleanup_case"),
        mock.patch.object(gate.subprocess, "run", side_effect=fake_ps_timeout),
        mock.patch.object(gate, "_kill_quiet", side_effect=lambda p, s: killed_timeout.append((p, s))),
        mock.patch.object(gate.time, "sleep"),
        mock.patch.object(gate, "_wait_zero_case_processes"),
        mock.patch.object(gate, "_wait_step", side_effect=real_wait_step_immediate),
        pytest.raises(gate.GateError) as ps_timeout_err,
    ):
        gate._cleanup_rollback_row("way_back_unapproved_exits_cleanly", sub_root, home, [], {}, set(), {})
    assert killed_timeout == [(15503, 15), (15503, 9)]
    assert ps_timeout_err.value.code == "way_back_unapproved_exits_cleanly_open_cleanup_timeout"

    # When row 1 fails with a lingering held `/usr/bin/open` OR an unavailable `ps` snapshot in the
    # exception fallback, run_rollback must NOT start later rows.
    ref = {"dmg_sha256": "a" * 64, "manifest": {"runtime_version": "3.2.15rc21", "archive_sha256": "b" * 64}}
    for row_exc, ps_snap in (
        (gate.GateError("way_back_unapproved_exits_cleanly_open_cleanup_timeout", "product_failure"), []),
        (RuntimeError("unexpected_crash"), None),
    ):
        flushed: list[dict[str, object]] = []
        with (
            mock.patch.object(gate, "_extract_signed_app", return_value=ref),
            mock.patch.object(gate, "_ps_diag_snapshot", return_value=ps_snap),
            mock.patch.object(gate, "_run_rollback_unapproved_exits_cleanly_row", side_effect=row_exc),
            mock.patch.object(gate, "_run_rollback_way_back_row") as later_wb,
            mock.patch.object(gate, "_run_rollback_refused_db_row") as later_db,
            mock.patch.object(gate, "_run_rollback_refused_occupied_row") as later_occ,
            mock.patch.object(gate, "_run_rollback_quit_during_wait_row") as later_quit,
            pytest.raises(gate.GateError) as top_err,
        ):
            gate.run_rollback(
                "gh-v3.2.15rc19",
                "gh-v3.2.15rc21",
                tmp_path / "case",
                tmp_path / "dl",
                token=None,
                on_row_done=lambda s: flushed.append(dict(s)),
            )
        assert top_err.value.code == "rollback_rows_failed"
        assert later_wb.call_count == later_db.call_count == later_occ.call_count == later_quit.call_count == 0
        assert flushed[-1]["aborted_remaining_rows"] == [
            "way_back_complete_no_quarantine",
            "way_back_complete_approved",
            "way_back_launched_service_stopped",
            "refused_database_incompatible",
            "refused_port_occupied",
            "quit_during_30s_wait",
        ]


def test_unapproved_outcome_hard_case_open_held_passes_and_summary_marks_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sub_root = tmp_path / "row-held"
    diag_held = [{"pid": 15503, "ppid": 1, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"}]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=diag_held),
        mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe];"),
        mock.patch.object(gate.time, "sleep"),
    ):
        obs = gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=0.0, poll_interval=0.01
        )
    assert obs == {
        "hard_case_outcome": "hard_case_open_held",
        "hard_case_observed": True,
        "observed_seconds": 0.0,
        "auto_restored_app_detected": False,
        "restored_app_pid": None,
        "held_process_pid": None,
        "open_still_running": True,
        "open_pids_observed": [15503],
        "post_spawn_log_lines": None,
        "windows": "CoreServicesUIAgent(500,front=true):[Avibe];",
        "core_services_ui_agent_windows": ["CoreServicesUIAgent(500,front=true):[Avibe]"],
    }

    ev_dir = tmp_path / "ev-held"
    ref = {"dmg_sha256": "a" * 64, "manifest": {"runtime_version": "3.2.15rc19", "archive_sha256": "b" * 64}}
    for k, v in {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": gate.intel_smoke.REPO,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "RUNNER_TEMP": str(tmp_path),
        "MACOS_GATE_PREVIOUS_TAG": "gh-v3.2.15rc17",
        "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc19",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_dir)])
    with (
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(
            gate,
            "_run_rollback_unapproved_exits_cleanly_row",
            return_value={"row": "way_back_unapproved_exits_cleanly", "hard_case_outcome": "hard_case_open_held", "hard_case_observed": True},
        ),
        mock.patch.object(gate, "_run_rollback_way_back_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_refused_db_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_refused_occupied_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row", return_value={"ok": True}),
    ):
        assert gate.main() == 0
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["result"]["hard_case_outcome"] == "hard_case_open_held"
    assert verdict["result"]["hard_case_observed"] is True
    assert verdict["result"]["hard_case_summary"] == "hard case: SEEN (open held)"
    last_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert "hard case: SEEN (open held)" in last_line


def test_unapproved_outcome_started_by_itself_proves_single_ready_app_and_prints_hard_case_not_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sub_root = tmp_path / "row-auto"
    app_dest = sub_root / "Applications/Avibe.app"
    app_dest.mkdir(parents=True)
    orig_spec = gate.parse_release_tag("gh-v3.2.15rc19")
    orig = {"app": app_dest, "slot_prefix": "3.2.15rc19/abc", "runtime_id": "abc", "spec": orig_spec}
    diag_auto = [
        {"pid": 15503, "ppid": 1, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"},
        {"pid": 9001, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "/private/var/folders/.../AppTranslocation/.../Avibe.app/Contents/MacOS/avibe-desktop"},
    ]
    ps_auto = [
        {"pid": 9001, "role": "desktop_app", "runtime_slot": None},
        {"pid": 9002, "role": "runtime_service", "runtime_slot": "3.2.15rc19/abc"},
        {"pid": 9003, "role": "runtime_ui", "runtime_slot": "3.2.15rc19/abc"},
    ]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=diag_auto),
        mock.patch.object(gate, "_window_snapshot", return_value="avibe-desktop(9001,front=false):[Avibe];"),
        mock.patch.object(gate.time, "sleep"),
    ):
        obs = gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=0.0, poll_interval=0.01
        )
    assert obs["hard_case_outcome"] == "started_by_itself_hard_case_not_seen"
    assert obs["hard_case_observed"] is False
    assert obs["restored_app_pid"] == 9001

    owned: set[int] = set()
    fake_nodes = [mock.Mock(in_web_area=True) for _ in range(gate.rc8.MIN_WORKBENCH_WEB_NODES)]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=ps_auto),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate.rc8, "_probe_ready_status", return_value=(200, {"ready": True, "desktop_runtime_id": "abc"})),
        mock.patch.object(
            gate.intel_smoke,
            "local_json",
            side_effect=[{"managed_by": "desktop", "current": orig_spec.package_version}, {"status": "ok"}],
        ),
        mock.patch.object(gate.rc8, "_wait_for_workbench_ax", return_value=fake_nodes),
    ):
        ps_after = gate._wait_auto_restored_ready(
            "way_back_unapproved_exits_cleanly", orig, orig_spec, sub_root, app_dest, 100, {200}, 9001, owned, timeout=5.0, poll_interval=0.01
        )
    assert ps_after == {"app": 9001, "service": 9002, "ui": 9003, "slots": ["3.2.15rc19/abc"]}
    assert owned == {9001, 9002, 9003}

    ev_dir = tmp_path / "ev-not-seen"
    ref = {"dmg_sha256": "a" * 64, "manifest": {"runtime_version": "3.2.15rc21", "archive_sha256": "b" * 64}}
    for k, v in {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": gate.intel_smoke.REPO,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "RUNNER_TEMP": str(tmp_path),
        "MACOS_GATE_PREVIOUS_TAG": "gh-v3.2.15rc19",
        "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc21",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_dir)])
    with (
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(
            gate,
            "_run_rollback_unapproved_exits_cleanly_row",
            return_value={
                "row": "way_back_unapproved_exits_cleanly",
                "hard_case_outcome": "started_by_itself_hard_case_not_seen",
                "hard_case_observed": False,
            },
        ),
        mock.patch.object(gate, "_run_rollback_way_back_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_refused_db_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_refused_occupied_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row", return_value={"ok": True}),
    ):
        assert gate.main() == 0
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["result"]["hard_case_outcome"] == "started_by_itself_hard_case_not_seen"
    assert verdict["result"]["hard_case_observed"] is False
    assert verdict["result"]["hard_case_summary"] == "hard case: NOT SEEN"
    last_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert "hard case: NOT SEEN" in last_line


@pytest.mark.parametrize(
    ("outcome", "expected_reopened_via", "expected_observed"),
    [
        ("hard_case_open_held", "program file", True),
        ("started_by_itself_hard_case_not_seen", "started_by_itself", False),
    ],
)
def test_unapproved_row_multi_sample_enforces_full_lifecycle_without_stubbing_checks(
    tmp_path: Path, outcome: str, expected_reopened_via: str, expected_observed: bool
) -> None:
    sub_root = tmp_path / f"row-{outcome}"
    home = sub_root / "h"
    avibe_home = home / ".avibe"
    app_dest = sub_root / "Applications/Avibe.app"
    bin_path = app_dest / "Contents/MacOS/avibe-desktop"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_bytes(b"signed-rc19-binary")
    bin_sha = gate.base.sha256_file(bin_path)
    (home / gate.UPDATE_ROLLBACK_REL).parent.mkdir(parents=True, exist_ok=True)
    (home / gate.UPDATE_ROLLBACK_REL).write_text(json.dumps({"state": "rolled_back"}), encoding="utf-8")
    (home / gate.UPDATE_SKIPPED_REL).write_text(json.dumps("3.2.15-rc.21"), encoding="utf-8")
    prev_spec = gate.parse_release_tag("gh-v3.2.15rc19")
    target_spec = gate.parse_release_tag("gh-v3.2.15rc21")
    plan = {"previous": prev_spec, "target": target_spec, "check_action": "rc_explicit_check"}
    ref = {"manifest": {"runtime_version": "3.2.15rc21"}}
    orig = {
        "app": app_dest,
        "binary": bin_path,
        "binary_sha256": bin_sha,
        "manifest": {"runtime_version": "3.2.15rc19"},
        "slot_prefix": "3.2.15rc19/abc",
        "runtime_id": "abc",
        "initial_app_quarantine": "0081;1;Safari;",
        "spec": prev_spec,
    }
    ps_pre = [
        {"pid": 100, "role": "desktop_app", "runtime_slot": None},
        {"pid": 101, "role": "runtime_service", "runtime_slot": "3.2.15rc19/abc"},
        {"pid": 102, "role": "runtime_ui", "runtime_slot": "3.2.15rc19/abc"},
    ]
    diag_target = [{"pid": 200, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}]
    diag_open_only = [{"pid": 15503, "ppid": 1, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"}]
    diag_reopened = [
        {"pid": 9001, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
        {"pid": 9002, "ppid": 1, "role": "runtime_service", "runtime_slot": "3.2.15rc19/abc", "command": "service"},
        {"pid": 9003, "ppid": 1, "role": "runtime_ui", "runtime_slot": "3.2.15rc19/abc", "command": "ui"},
    ]
    reopened_started = False
    phase_idx = 0
    popen_calls = 0

    def next_diag(_sub_root: Path, *, require_env: bool = True) -> list[dict[str, object]]:
        nonlocal phase_idx
        phase_idx += 1
        if phase_idx == 1:
            return diag_target
        if phase_idx == 2:
            return diag_open_only
        if outcome == "hard_case_open_held":
            return diag_reopened if reopened_started else diag_open_only
        return diag_reopened

    fake_nodes = [mock.Mock(in_web_area=True) for _ in range(gate.rc8.MIN_WORKBENCH_WEB_NODES)]

    def fake_popen(*_args: object, **_kwargs: object) -> mock.Mock:
        nonlocal popen_calls, reopened_started
        popen_calls += 1
        proc = mock.Mock(pid=100 if popen_calls == 1 else 9001, returncode=None)
        proc.poll.return_value = None
        if popen_calls > 1:
            reopened_started = True
        return proc

    real_observe = gate._observe_unapproved_post_exit

    def fast_observe(*args: object, **kwargs: object) -> dict[str, object]:
        kwargs["observe_seconds"] = 0.0
        return real_observe(*args, **kwargs)  # type: ignore[arg-type]

    with (
        mock.patch.object(gate, "_observe_unapproved_post_exit", side_effect=fast_observe),
        mock.patch.object(gate, "_prepare_env", return_value=(home, avibe_home, {})),
        mock.patch.object(gate, "_extract_signed_app", return_value=orig),
        mock.patch.object(gate.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(gate, "_ps_case", return_value=ps_pre),
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=next_diag),
        mock.patch.object(gate.base, "pid_alive", side_effect=lambda p: p == 9001),
        mock.patch.object(gate, "_create_sentinel", return_value={"session_id": "s1"}),
        mock.patch.object(gate, "plant_runtime_tree_obstacle", return_value=home / "obstacle"),
        mock.patch.object(gate, "_trigger_self_update_install", return_value=["menu"]),
        mock.patch.object(gate, "_bundle_short_version", side_effect=[target_spec.desktop_version, prev_spec.desktop_version, prev_spec.desktop_version]),
        mock.patch.object(gate, "bootstrap_log_has_rollback_decision", return_value=True),
        mock.patch.object(gate, "bootstrap_log_has_event", return_value=True),
        mock.patch.object(gate.intel_smoke, "command") as cmd_mock,
        mock.patch.object(gate.rc8, "_probe_ready_status", return_value=(200, {"ready": True, "desktop_runtime_id": "abc"})),
        mock.patch.object(
            gate.intel_smoke,
            "local_json",
            side_effect=lambda path: {"managed_by": "desktop", "current": prev_spec.package_version} if path == "/api/version" else {"status": "ok"},
        ),
        mock.patch.object(gate.rc8, "_wait_for_workbench_ax", return_value=fake_nodes),
        mock.patch.object(gate, "_verify_sentinel", return_value={"file_ok": True, "api_ok": True, "sqlite_ok": True}) as sentinel_mock,
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate, "_cleanup_rollback_row"),
        mock.patch.object(gate.time, "sleep"),
    ):
        res = gate._run_rollback_unapproved_exits_cleanly_row(plan, ref, sub_root, tmp_path / "dl", token=None)

    assert res["hard_case_outcome"] == outcome
    assert res["hard_case_observed"] is expected_observed
    assert res["reopened_via"] == expected_reopened_via
    assert res["reopened_app_pid"] == 9001
    assert res["skipped_version"] == target_spec.desktop_version
    assert res["backup_deleted"] is True
    assert res["runtime_slots"] == ["3.2.15rc19/abc"]
    assert cmd_mock.call_count == 1
    assert sentinel_mock.call_count == 1
    assert popen_calls == (2 if outcome == "hard_case_open_held" else 1)


def test_unapproved_target_exit_deadline_rejects_slow_probe_crossing_30s(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-deadline"
    # P1 #1 (round 2): target alive until t=31s, last ps runs from t=30s to t=32s -> MUST timeout, never pass.
    clock = [0.0]

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(dt: float) -> None:
        clock[0] += dt

    def fake_alive(_pid: int) -> bool:
        return clock[0] < 31.0

    def slow_ps(_root: Path, *, require_env: bool = True) -> list[dict[str, object]]:
        if clock[0] >= 29.75:
            clock[0] = 32.0
        return []

    with (
        mock.patch.object(gate.time, "monotonic", side_effect=fake_monotonic),
        mock.patch.object(gate.time, "sleep", side_effect=fake_sleep),
        mock.patch.object(gate.base, "pid_alive", side_effect=fake_alive),
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=slow_ps),
        pytest.raises(gate.GateError) as err,
    ):
        gate._wait_target_exit_within_deadline(
            "way_back_unapproved_exits_cleanly", sub_root, {200}, {100, 200}, set(), set(), timeout=30.0, poll_interval=5.0
        )
    assert err.value.code == "way_back_unapproved_exits_cleanly_target_exit_within_30s_timeout"
    assert err.value.classification == "product_failure"

    # Exit genuinely observed at t=29.5 <= 30.0 passes and still carries pre_seen_restored.
    clock[0] = 0.0
    pre_seen: set[int] = set()
    with (
        mock.patch.object(gate.time, "monotonic", side_effect=fake_monotonic),
        mock.patch.object(gate.time, "sleep", side_effect=fake_sleep),
        mock.patch.object(gate.base, "pid_alive", side_effect=lambda _pid: clock[0] < 29.0),
        mock.patch.object(
            gate,
            "_ps_diag_snapshot",
            return_value=[{"pid": 50, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}],
        ),
    ):
        gate._wait_target_exit_within_deadline(
            "way_back_unapproved_exits_cleanly", sub_root, {200}, {100, 200}, set(), pre_seen, timeout=30.0, poll_interval=10.0
        )
    assert pre_seen == {50}


def test_unapproved_red_started_twice_fails_during_observe_handoff_manual_ready_and_hydration(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-twice"
    # P1 #1a: single authoritative `_ps_diag_snapshot` sees 50 + 51 -> started_twice.
    diag_twice = [
        {"pid": 50, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
        {"pid": 51, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
    ]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=diag_twice),
        pytest.raises(gate.GateError) as obs_err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=0.0, poll_interval=0.01
        )
    assert obs_err.value.code == "way_back_unapproved_exits_cleanly_started_twice"
    assert obs_err.value.classification == "product_failure"

    # P1 #1b: restored PID 40 already observed before handoff, then observe sees PID 50 alone -> started_twice.
    diag_fifty = [{"pid": 50, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=diag_fifty),
        pytest.raises(gate.GateError) as handoff_err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly",
            sub_root,
            100,
            {200},
            initial_restored_pids={40},
            observe_seconds=0.0,
            poll_interval=0.01,
        )
    assert handoff_err.value.code == "way_back_unapproved_exits_cleanly_started_twice"
    assert handoff_err.value.detail["restored_app_pids"] == [40, 50]

    # P1 #2 (round 2): delayed held open starts PID 51 alongside manual reopen PID 50 during HTTP Ready
    # retries (polls 2-8) and exits before poll 10 becomes Ready -> real `_launch_and_hydrate` catches it.
    manual_proc = mock.Mock(pid=50, returncode=None)
    manual_proc.poll.return_value = None
    probe_count = 0

    def flaky_probe(*_args: object, **_kwargs: object) -> tuple[int, dict[str, object]]:
        nonlocal probe_count
        probe_count += 1
        if probe_count >= 10:
            return (200, {"ready": True, "desktop_runtime_id": "abc"})
        return (503, {})

    def diag_with_transient_second(_root: Path, *, require_env: bool = True) -> list[dict[str, object]]:
        if 2 <= probe_count <= 8:
            return diag_twice
        return diag_fifty

    orig_spec = gate.parse_release_tag("gh-v3.2.15rc19")
    bundle = {"binary": sub_root / "Avibe.app/Contents/MacOS/avibe-desktop", "runtime_id": "abc", "spec": orig_spec}
    with (
        mock.patch.object(gate.subprocess, "Popen", return_value=manual_proc),
        mock.patch.object(gate.rc8, "_probe_ready_status", side_effect=flaky_probe),
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=diag_with_transient_second),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as manual_ready_err,
    ):
        gate._launch_and_hydrate(
            bundle,
            {},
            sub_root,
            set(),
            "_way_back_unapproved_exits_cleanly_reopen",
            on_poll=lambda pid: gate._assert_exact_restored_app(
                "way_back_unapproved_exits_cleanly", sub_root, pid, {100, 200}, set()
            ),
        )
    assert manual_ready_err.value.code == "way_back_unapproved_exits_cleanly_started_twice"
    assert probe_count == 2

    # P1 #2a: second desktop app appears during AX hydration slice and vanishes before Ready finishes -> started_twice.
    diag_one = [{"pid": 9001, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}]
    diag_two = [
        {"pid": 9001, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
        {"pid": 9002, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
    ]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=[diag_one, diag_two]),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate.rc8, "_wait_for_workbench_ax", return_value=[]),
        pytest.raises(gate.GateError) as ax_err,
    ):
        gate._wait_workbench_hydrated_monitored(
            "way_back_unapproved_exits_cleanly", sub_root, 9001, {100, 200}, set(), timeout=10.0, slice_seconds=1.0
        )
    assert ax_err.value.code == "way_back_unapproved_exits_cleanly_started_twice"
    assert ax_err.value.classification == "product_failure"


def test_unapproved_red_started_and_gone_fails_across_observe_handoff_and_cleanup(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-gone"
    open_row = {"pid": 15503, "ppid": 1, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"}
    app_fifty = {"pid": 50, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}
    # P1 #1c: `_ps_diag_snapshot` sees open+50 then open alone -> MUST fail started_and_gone, NEVER hard_case_open_held.
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=[[open_row, app_fifty], [open_row]]),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.2, 0.4]),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as obs_err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=1.0, poll_interval=0.2
        )
    assert obs_err.value.code == "way_back_unapproved_exits_cleanly_started_and_gone"
    assert obs_err.value.classification == "product_failure"

    # P1 #1d: pre-handoff saw PID 40, then observe sees open alone -> started_and_gone, NEVER hard_case_open_held.
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=[open_row]),
        pytest.raises(gate.GateError) as handoff_gone_err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly",
            sub_root,
            100,
            {200},
            initial_restored_pids={40},
            observe_seconds=0.0,
            poll_interval=0.01,
        )
    assert handoff_gone_err.value.code == "way_back_unapproved_exits_cleanly_started_and_gone"

    # P1 #2b: app exits during assert_rollback_cleanup while backup finishes deleting and service/UI survive -> started_and_gone.
    app_dest = sub_root / "Applications/Avibe.app"
    backup = app_dest.parent / gate.ROLLBACK_BACKUP_NAME
    app_dest.mkdir(parents=True)
    backup.mkdir(parents=True)
    home = sub_root / "h"
    (home / gate.UPDATE_ROLLBACK_REL).parent.mkdir(parents=True, exist_ok=True)
    (home / gate.UPDATE_ROLLBACK_REL).write_text(json.dumps({"state": "rolled_back"}), encoding="utf-8")
    diag_alive = [
        {"pid": 9001, "ppid": 1, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"},
        {"pid": 9002, "ppid": 1, "role": "runtime_service", "runtime_slot": "3.2.15rc19/abc", "command": "service"},
    ]
    diag_dead = [
        {"pid": 9002, "ppid": 1, "role": "runtime_service", "runtime_slot": "3.2.15rc19/abc", "command": "service"},
    ]
    polls = 0

    def diag_and_delete_backup(_root: Path, *, require_env: bool = True) -> list[dict[str, object]]:
        nonlocal polls
        polls += 1
        if polls == 1:
            return diag_alive
        if backup.exists():
            backup.rmdir()
        return diag_dead

    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=diag_and_delete_backup),
        mock.patch.object(gate.base, "pid_alive", side_effect=lambda p: polls == 1 and p == 9001),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as cleanup_gone_err,
    ):
        gate.assert_rollback_cleanup(
            app_dest,
            home,
            expect_rolled_back=True,
            timeout=5.0,
            on_poll=lambda: gate._assert_exact_restored_app("way_back_unapproved_exits_cleanly", sub_root, 9001, {100, 200}, set()),
        )
    assert cleanup_gone_err.value.code == "way_back_unapproved_exits_cleanly_started_and_gone"
    assert cleanup_gone_err.value.classification == "product_failure"


def test_unapproved_red_neither_started_nor_held_and_unavailable_ps_fail(tmp_path: Path) -> None:
    sub_root = tmp_path / "row-neither"
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=[]),
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=0.0, poll_interval=0.01
        )
    assert err.value.code == "way_back_unapproved_exits_cleanly_neither_started_nor_held"
    assert err.value.classification == "product_failure"

    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=None),
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as unavail_err,
    ):
        gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, observe_seconds=0.0, poll_interval=0.01
        )
    assert unavail_err.value.code == "way_back_unapproved_exits_cleanly_ps_snapshot_unavailable"
    assert unavail_err.value.classification == "product_failure"


def test_unapproved_distinguishes_held_suspended_process_from_running_and_records_timeout_diag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sub_root = tmp_path / "row-held-proc"
    home = sub_root / "h"
    log_path = home / gate.BOOTSTRAP_LOG_REL
    log_path.parent.mkdir(parents=True)
    log_path.write_text('2026-12-25T11:15:16Z update.restart app="0.1.0" outcome="spawned"\n', encoding="utf-8")

    # 1. open running + restored PID CPU time stays 0:00.00 across 2 samples + zero log lines after spawn -> hard_case_open_held.
    held_snap = [
        {"pid": 2794, "ppid": 1, "stat": "S", "cputime": "0:00.01", "cputime_seconds": 0.01, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"},
        {"pid": 2799, "ppid": 1, "stat": "T", "cputime": "0:00.00", "cputime_seconds": 0.0, "role": "desktop_app", "runtime_slot": None, "translocated": True, "command": "/private/var/folders/.../AppTranslocation/.../Avibe.app/Contents/MacOS/avibe-desktop"},
    ]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=[held_snap, held_snap]),
        mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe];"),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.5, 1.0]),
        mock.patch.object(gate.time, "sleep"),
    ):
        obs_held = gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, home=home, observe_seconds=1.0, poll_interval=0.5
        )
    assert obs_held["hard_case_outcome"] == "hard_case_open_held"
    assert obs_held["hard_case_observed"] is True
    assert obs_held["held_process_pid"] == 2799
    assert obs_held["cputime_grew"] is False
    assert obs_held["post_spawn_log_lines"] == []
    assert obs_held["core_services_ui_agent_windows"] == ["CoreServicesUIAgent(500,front=true):[Avibe]"]

    # 1b. Incomplete/invalid CPU evidence (`["-", "0:00.00"]` or `["0:00.00", "-", "0:00.00"]`) must NEVER classify as held.
    bad_cpu_snap = [held_snap[0], {**held_snap[1], "cputime": "-", "cputime_seconds": None}]
    for seq, mono in (
        ([bad_cpu_snap, held_snap], [0.0, 0.5, 1.0]),
        ([held_snap, bad_cpu_snap, held_snap], [0.0, 0.4, 0.8, 1.2]),
    ):
        with (
            mock.patch.object(gate, "_ps_diag_snapshot", side_effect=seq),
            mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe];"),
            mock.patch.object(gate.time, "monotonic", side_effect=mono),
            mock.patch.object(gate.time, "sleep"),
        ):
            obs_incomplete = gate._observe_unapproved_post_exit(
                "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, home=home, observe_seconds=1.0, poll_interval=0.4
            )
        assert obs_incomplete["hard_case_outcome"] == "started_by_itself_hard_case_not_seen"
        assert obs_incomplete["hard_case_observed"] is False
        assert obs_incomplete["saw_invalid_cputime"] is True

    # 2. If CPU time grows across samples, classify as started_by_itself_hard_case_not_seen (never held).
    running_snap = [
        held_snap[0],
        {**held_snap[1], "stat": "S", "cputime": "0:00.12", "cputime_seconds": 0.12},
    ]
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=[held_snap, running_snap]),
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.5, 1.0]),
        mock.patch.object(gate.time, "sleep"),
    ):
        obs_cpu = gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, home=home, observe_seconds=1.0, poll_interval=0.5
        )
    assert obs_cpu["hard_case_outcome"] == "started_by_itself_hard_case_not_seen"
    assert obs_cpu["hard_case_observed"] is False
    assert obs_cpu["cputime_grew"] is True
    assert obs_cpu["restored_app_pid"] == 2799

    # 3. Even with flat 0:00.00 CPU time, a bootstrap.log line after spawn proves the app ran -> NOT held.
    log_path.write_text(
        '2026-12-25T11:15:16Z update.restart app="0.1.0" outcome="spawned"\n'
        '2026-12-25T11:15:17Z runtime.prepare app="0.1.0" outcome="reused"\n',
        encoding="utf-8",
    )
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", side_effect=[held_snap, held_snap]),
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.5, 1.0]),
        mock.patch.object(gate.time, "sleep"),
    ):
        obs_log = gate._observe_unapproved_post_exit(
            "way_back_unapproved_exits_cleanly", sub_root, 100, {200}, home=home, observe_seconds=1.0, poll_interval=0.5
        )
    assert obs_log["hard_case_outcome"] == "started_by_itself_hard_case_not_seen"
    assert obs_log["post_spawn_log_lines"] == ['2026-12-25T11:15:17Z runtime.prepare app="0.1.0" outcome="reused"']

    # 4. _wait_auto_restored_ready timeout persists full diagnostics (bootstrap log, windows, samples, probes, backup).
    app_dest = sub_root / "Applications/Avibe.app"
    app_dest.mkdir(parents=True)
    (app_dest.parent / gate.ROLLBACK_BACKUP_NAME).mkdir()
    orig_spec = gate.parse_release_tag("gh-v3.2.15rc21")
    orig = {"app": app_dest, "slot_prefix": "3.2.15rc21/abc", "runtime_id": "abc", "spec": orig_spec}
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=running_snap),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate.rc8, "_probe_ready_status", return_value=(200, {"ready": True, "desktop_runtime_id": "abc"})),
        mock.patch.object(
            gate.intel_smoke,
            "local_json",
            side_effect=lambda p: {"managed_by": "desktop", "current": orig_spec.package_version} if p == "/api/version" else {"status": "ok"},
        ),
        mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe];"),
        mock.patch.object(gate, "_read_quarantine_xattr", return_value="0081;1;Safari;"),
        mock.patch.object(gate, "_sample_pid_head", return_value="Call graph:\n  1000 start"),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.5, 2.0]),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as timeout_err,
    ):
        gate._wait_auto_restored_ready(
            "way_back_unapproved_exits_cleanly", orig, orig_spec, sub_root, app_dest, 100, {200}, 2799, set(), home=home, timeout=1.0, poll_interval=0.5
        )
    assert timeout_err.value.code == "way_back_unapproved_exits_cleanly_auto_restored_ready_timeout"
    assert timeout_err.value.detail["backup_exists"] is True
    assert timeout_err.value.detail["last_ready_probe"] == {"http_status": 200, "ready": True, "desktop_runtime_id": "abc"}
    assert timeout_err.value.detail["core_services_ui_agent_windows"] == ["CoreServicesUIAgent(500,front=true):[Avibe]"]
    assert timeout_err.value.detail["post_spawn_log_lines"] == ['2026-12-25T11:15:17Z runtime.prepare app="0.1.0" outcome="reused"']
    assert timeout_err.value.detail["desktop_samples"] == {"2799": "Call graph:\n  1000 start"}

    # 4b. When /ready stays 503 throughout, timeout diagnostics still collect /health and /api/version probes.
    with (
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=running_snap),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate.rc8, "_probe_ready_status", return_value=(503, {})),
        mock.patch.object(
            gate.intel_smoke,
            "local_json",
            side_effect=lambda p: {"managed_by": "desktop", "current": orig_spec.package_version} if p == "/api/version" else {"status": "ok"},
        ),
        mock.patch.object(gate, "_window_snapshot", return_value=""),
        mock.patch.object(gate, "_read_quarantine_xattr", return_value="0081;1;Safari;"),
        mock.patch.object(gate, "_sample_pid_head", return_value="Call graph:\n  1000 start"),
        mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 0.5, 2.0]),
        mock.patch.object(gate.time, "sleep"),
        pytest.raises(gate.GateError) as err_503,
    ):
        gate._wait_auto_restored_ready(
            "way_back_unapproved_exits_cleanly", orig, orig_spec, sub_root, app_dest, 100, {200}, 2799, set(), home=home, timeout=1.0, poll_interval=0.5
        )
    assert err_503.value.code == "way_back_unapproved_exits_cleanly_auto_restored_ready_timeout"
    assert err_503.value.detail["last_ready_probe"] == {"http_status": 503, "ready": None, "desktop_runtime_id": None}
    assert err_503.value.detail["last_health_probe"] == {"status": "ok"}
    assert err_503.value.detail["last_version_probe"] == {"managed_by": "desktop", "current": orig_spec.package_version}

    # 5. Single-row selection runs only way_back_unapproved_exits_cleanly, marks omissions, and rejects invalid rows.
    with pytest.raises(gate.GateError) as bad_row:
        gate.run_rollback("gh-v3.2.15rc21", "gh-v3.2.15rc22", tmp_path / "bad", tmp_path / "dl", token=None, rollback_row="bogus")
    assert bad_row.value.code == "invalid_rollback_row"

    ev_dir = tmp_path / "ev-single"
    ref = {"dmg_sha256": "a" * 64, "manifest": {"runtime_version": "3.2.15rc22", "archive_sha256": "b" * 64}}
    for k, v in {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_REPOSITORY": gate.intel_smoke.REPO,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "RUNNER_TEMP": str(tmp_path),
        "MACOS_GATE_PREVIOUS_TAG": "gh-v3.2.15rc21",
        "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc22",
        "MACOS_GATE_ROLLBACK_ROW": "way_back_unapproved_exits_cleanly",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_dir)])
    with (
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(
            gate,
            "_run_rollback_unapproved_exits_cleanly_row",
            return_value={"row": "way_back_unapproved_exits_cleanly", "hard_case_outcome": "hard_case_open_held", "hard_case_observed": True},
        ) as unapp_only,
        mock.patch.object(gate, "_run_rollback_way_back_row") as other_wb,
        mock.patch.object(gate, "_run_rollback_refused_db_row") as other_db,
        mock.patch.object(gate, "_run_rollback_refused_occupied_row") as other_occ,
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row") as other_quit,
    ):
        assert gate.main() == 0
    assert unapp_only.call_count == 1
    assert other_wb.call_count == other_db.call_count == other_occ.call_count == other_quit.call_count == 0
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["result"]["selected_row"] == "way_back_unapproved_exits_cleanly"
    assert len(verdict["result"]["omitted_rows"]) == 6
    last_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert "single row only: way_back_unapproved_exits_cleanly; 6 rows omitted" in last_line

    # 5b. Failing single-row run AND pre-row failure both preserve selected_row/omitted_rows in JSON and last stdout line.
    for ev_name, extract_side_effect, row_side_effect, expected_err in (
        ("ev-single-fail", None, gate.GateError("way_back_unapproved_exits_cleanly_gatekeeper_open_click_failed", "product_failure"), "rollback_rows_failed"),
        ("ev-single-prerow-fail", gate.GateError("dmg_download_failed", "product_failure"), None, "dmg_download_failed"),
    ):
        ev_fail = tmp_path / ev_name
        monkeypatch.setattr(sys, "argv", ["prog", "--case", "rollback", "--evidence-dir", str(ev_fail)])
        with (
            mock.patch.object(gate, "_extract_signed_app", return_value=ref, side_effect=extract_side_effect),
            mock.patch.object(gate, "_ps_diag_snapshot", return_value=[]),
            mock.patch.object(gate, "_run_rollback_unapproved_exits_cleanly_row", side_effect=row_side_effect),
            mock.patch.object(gate, "_run_rollback_way_back_row") as other_wb_f,
        ):
            assert gate.main() == 1
        assert other_wb_f.call_count == 0
        v_fail = json.loads((ev_fail / "verdict.json").read_text(encoding="utf-8"))
        assert v_fail["status"] == "fail"
        assert v_fail["error_code"] == expected_err
        assert v_fail["result"]["selected_row"] == "way_back_unapproved_exits_cleanly"
        assert len(v_fail["result"]["omitted_rows"]) == 6
        fail_last_line = capsys.readouterr().out.strip().splitlines()[-1]
        assert f"rollback gate fail ({expected_err}): single row only: way_back_unapproved_exits_cleanly; 6 rows omitted" == fail_last_line

    # 6. Strict CPU token parser + Gatekeeper click pass/fail paths.
    assert gate._parse_ps_cputime_seconds("0:00.00") == 0.0
    assert gate._parse_ps_cputime_seconds("1:02.34") == 62.34
    assert gate._parse_ps_cputime_seconds("187:31.25") == 11251.25
    assert gate._parse_ps_cputime_seconds("01:02:03") == 3723.0
    assert gate._parse_ps_cputime_seconds("2-01:02:03") == 176523.0
    for malformed in ("bad", "-", "", "0:00e2", "0:NaN", "0:inf", "0:60.00", "-1:00.00", "1-00:00", "1-25:00:00", "01:60:00", "0:1.00"):
        assert gate._parse_ps_cputime_seconds(malformed) is None, malformed

    with (
        mock.patch.object(gate, "_osascript", return_value="clicked_window:Open"),
    ):
        assert gate._click_gatekeeper_open_dialog(timeout=0.0, poll_interval=0.01) == "clicked_window:Open"
    with (
        mock.patch.object(gate, "_osascript", return_value="no_open_button:[Avibe:Cancel,]"),
    ):
        assert gate._click_gatekeeper_open_dialog(timeout=0.0, poll_interval=0.01) == "no_open_button:[Avibe:Cancel,]"

    # Full row-level check for held process: successful Gatekeeper click wakes held PID -> Ready; failed click fails loudly with diag.
    row_root = tmp_path / "row-held-click"
    row_home = row_root / "h"
    row_avibe = row_home / ".avibe"
    row_app = row_root / "Applications/Avibe.app"
    row_bin = row_app / "Contents/MacOS/avibe-desktop"
    row_bin.parent.mkdir(parents=True)
    row_bin.write_bytes(b"signed-rc21")
    row_sha = gate.base.sha256_file(row_bin)
    (row_home / gate.UPDATE_ROLLBACK_REL).parent.mkdir(parents=True, exist_ok=True)
    (row_home / gate.UPDATE_ROLLBACK_REL).write_text(json.dumps({"state": "rolled_back"}), encoding="utf-8")
    (row_home / gate.UPDATE_SKIPPED_REL).write_text(json.dumps("3.2.15-rc.22"), encoding="utf-8")
    (row_home / gate.BOOTSTRAP_LOG_REL).write_text('2026-12-25T11:15:16Z update.restart app="0.1.0" outcome="spawned"\n', encoding="utf-8")
    prev_s, tgt_s = gate.parse_release_tag("gh-v3.2.15rc21"), gate.parse_release_tag("gh-v3.2.15rc22")
    row_plan = {"previous": prev_s, "target": tgt_s, "check_action": "rc_explicit_check"}
    row_ref = {"manifest": {"runtime_version": "3.2.15rc22"}}
    row_orig = {
        "app": row_app,
        "binary": row_bin,
        "binary_sha256": row_sha,
        "manifest": {"runtime_version": "3.2.15rc21"},
        "slot_prefix": "3.2.15rc21/abc",
        "runtime_id": "abc",
        "initial_app_quarantine": "0081;1;Safari;",
        "spec": prev_s,
    }
    ps_pre = [
        {"pid": 100, "role": "desktop_app", "runtime_slot": None},
        {"pid": 101, "role": "runtime_service", "runtime_slot": "3.2.15rc21/abc"},
        {"pid": 102, "role": "runtime_ui", "runtime_slot": "3.2.15rc21/abc"},
    ]
    diag_target = [{"pid": 200, "ppid": 1, "stat": "S", "cputime": "0:01.00", "cputime_seconds": 1.0, "role": "desktop_app", "runtime_slot": None, "command": "avibe-desktop"}]
    diag_held_proc = [
        {"pid": 2794, "ppid": 1, "stat": "S", "cputime": "0:00.01", "cputime_seconds": 0.01, "role": "other", "runtime_slot": None, "command": "/usr/bin/open -n -g <case_root>/Applications/Avibe.app"},
        {"pid": 2799, "ppid": 1, "stat": "T", "cputime": "0:00.00", "cputime_seconds": 0.0, "role": "desktop_app", "runtime_slot": None, "translocated": True, "command": "/private/var/folders/.../AppTranslocation/.../Avibe.app/Contents/MacOS/avibe-desktop"},
        {"pid": 101, "ppid": 1, "stat": "S", "cputime": "0:01.00", "cputime_seconds": 1.0, "role": "runtime_service", "runtime_slot": "3.2.15rc21/abc", "command": "service"},
        {"pid": 102, "ppid": 1, "stat": "S", "cputime": "0:01.00", "cputime_seconds": 1.0, "role": "runtime_ui", "runtime_slot": "3.2.15rc21/abc", "command": "ui"},
    ]
    fake_nodes = [mock.Mock(in_web_area=True) for _ in range(gate.rc8.MIN_WORKBENCH_WEB_NODES)]
    for click_reply, expect_ok in (("clicked_window:Open", True), ("no_open_button:[Avibe:Cancel,]", False)):
        calls = 0

        def next_snap(_r: Path, *, require_env: bool = True) -> list[dict[str, object]]:
            nonlocal calls
            calls += 1
            return diag_target if calls == 1 else diag_held_proc

        real_obs = gate._observe_unapproved_post_exit

        def zero_obs(*args: object, **kwargs: object) -> dict[str, object]:
            kwargs["observe_seconds"] = 0.0
            return real_obs(*args, **kwargs)  # type: ignore[arg-type]

        from contextlib import ExitStack

        patches = [
            mock.patch.object(gate, "_observe_unapproved_post_exit", side_effect=zero_obs),
            mock.patch.object(gate, "_prepare_env", return_value=(row_home, row_avibe, {})),
            mock.patch.object(gate, "_extract_signed_app", return_value=row_orig),
            mock.patch.object(gate, "_launch_and_hydrate", return_value=mock.Mock(pid=100)),
            mock.patch.object(gate, "_ps_case", return_value=ps_pre),
            mock.patch.object(gate, "_ps_diag_snapshot", side_effect=next_snap),
            mock.patch.object(gate.base, "pid_alive", side_effect=lambda p: p == 2799),
            mock.patch.object(gate, "_create_sentinel", return_value={"session_id": "s1"}),
            mock.patch.object(gate, "plant_runtime_tree_obstacle", return_value=row_home / "obs"),
            mock.patch.object(gate, "_trigger_self_update_install", return_value={"open": "ax"}),
            mock.patch.object(gate, "_bundle_short_version", side_effect=[tgt_s.desktop_version, prev_s.desktop_version, prev_s.desktop_version]),
            mock.patch.object(gate, "bootstrap_log_has_rollback_decision", return_value=True),
            mock.patch.object(gate, "bootstrap_log_has_event", return_value=True),
            mock.patch.object(gate.intel_smoke, "command"),
            mock.patch.object(gate, "_click_gatekeeper_open_dialog", return_value=click_reply),
            mock.patch.object(gate.rc8, "_probe_ready_status", return_value=(200, {"ready": True, "desktop_runtime_id": "abc"})),
            mock.patch.object(
                gate.intel_smoke,
                "local_json",
                side_effect=lambda p: {"managed_by": "desktop", "current": prev_s.package_version} if p == "/api/version" else {"status": "ok"},
            ),
            mock.patch.object(gate.rc8, "_wait_for_workbench_ax", return_value=fake_nodes),
            mock.patch.object(gate, "_verify_sentinel", return_value={"file_ok": True, "api_ok": True, "sqlite_ok": True}),
            mock.patch.object(gate, "_window_snapshot", return_value="CoreServicesUIAgent(500,front=true):[Avibe];"),
            mock.patch.object(gate, "_read_quarantine_xattr", return_value="0081;1;Safari;"),
            mock.patch.object(gate, "_sample_pid_head", return_value="Call graph:\n  1000 _dyld_start"),
            mock.patch.object(gate, "_cleanup_rollback_row"),
            mock.patch.object(gate.time, "sleep"),
        ]
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            if expect_ok:
                out = gate._run_rollback_unapproved_exits_cleanly_row(row_plan, row_ref, row_root, tmp_path / "dl", token=None)
                assert out["hard_case_outcome"] == "hard_case_open_held"
                assert out["reopened_via"] == "gatekeeper_click:clicked_window:Open"
                assert out["reopened_app_pid"] == 2799
            else:
                with pytest.raises(gate.GateError) as click_err:
                    gate._run_rollback_unapproved_exits_cleanly_row(row_plan, row_ref, row_root, tmp_path / "dl", token=None)
                assert click_err.value.code == "way_back_unapproved_exits_cleanly_gatekeeper_open_click_failed"
                assert click_err.value.detail["click_result"] == "no_open_button:[Avibe:Cancel,]"
                assert click_err.value.detail["desktop_samples"] == {"2799": "Call graph:\n  1000 _dyld_start"}


def test_probe_manual_recovery_after_hang_records_normal_forced_quit_and_reopen(tmp_path: Path) -> None:
    sub_root = tmp_path / "row"
    app_dest = sub_root / "Applications/Avibe.app"
    app_dest.mkdir(parents=True)
    home = sub_root / "h"
    avibe_home = home / ".avibe"
    orig = {"app": app_dest, "binary": app_dest / "Contents/MacOS/avibe-desktop", "slot_prefix": "3.2.15rc17/abc", "runtime_id": "abc", "spec": gate.parse_release_tag("gh-v3.2.15rc17")}
    details = [
        {"pid": 13645, "ppid": 1, "role": "desktop_app", "runtime_slot": None},
        {"pid": 15503, "ppid": 13645, "role": "other", "runtime_slot": None},
    ]
    alive = {13645, 15503}
    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        if sig == 9:
            alive.discard(pid)

    rec_proc = mock.Mock(pid=20001)
    owned: set[int] = set()
    with (
        mock.patch.object(gate, "_osascript", return_value="keystroke_cmd_q"),
        mock.patch.object(gate, "_kill_quiet", side_effect=fake_kill),
        mock.patch.object(gate.base, "pid_alive", side_effect=lambda p: p in alive),
        mock.patch.object(gate, "_wait_pid_exit", side_effect=lambda p, _t: p not in alive),
        mock.patch.object(gate.time, "sleep"),
        mock.patch.object(gate, "_probe_open_once", return_value={"result": "timeout", "windows_during_open": "CoreServicesUIAgent"}),
        mock.patch.object(gate, "_ps_case", side_effect=[[], [{"pid": 20001, "role": "desktop_app", "runtime_slot": None}, {"pid": 20002, "role": "runtime_service", "runtime_slot": "3.2.15rc17/abc"}, {"pid": 20003, "role": "runtime_ui", "runtime_slot": "3.2.15rc17/abc"}]]),
        mock.patch.object(gate, "_launch_and_hydrate", return_value=rec_proc),
        mock.patch.object(gate, "assert_rollback_cleanup", return_value={"backup_exists": False, "staging_dirs": [], "record_exists": True, "record": {"state": "rolled_back"}}),
        mock.patch.object(gate, "_verify_sentinel", return_value={"file_ok": True, "api_ok": True, "sqlite_ok": True}),
    ):
        probe = gate._probe_manual_recovery_after_hang(orig, sub_root, home, avibe_home, {}, {"session_id": "s1", "title": "t1", "file_sha256": "00"}, owned, details)

    assert probe["normal_quit_exited"] is False
    assert probe["sigterm_exited"] is False
    assert probe["sigkill_exited"] is True
    assert probe["child_other_still_alive_after_app_kill"] == [15503]
    assert probe["open_untouched"]["result"] == "timeout"
    assert probe["reopen_method"] == "direct_binary"
    assert probe["reopen_rc17_ok"] is True
    assert probe["service_running"] is True
    assert probe["sentinel_preserved"] == {"file_ok": True, "api_ok": True, "sqlite_ok": True}
    assert killed == [(13645, 15), (13645, 9), (15503, 9)]
    assert owned == {20001, 20002, 20003}

    # If SIGKILL somehow fails to terminate the hung PID, abort without misidentifying it as rc17.
    with (
        mock.patch.object(gate, "_osascript", return_value="keystroke_cmd_q"),
        mock.patch.object(gate, "_kill_quiet"),
        mock.patch.object(gate.base, "pid_alive", return_value=True),
        mock.patch.object(gate, "_wait_pid_exit", return_value=False),
        mock.patch.object(gate, "_probe_open_once") as open_mock,
    ):
        stuck = gate._probe_manual_recovery_after_hang(orig, sub_root, home, avibe_home, {}, {"session_id": "s1", "title": "t1", "file_sha256": "00"}, set(), details)
    assert stuck["hung_pid_survived_sigkill"] is True
    assert stuck["reopen_rc17_ok"] is False
    assert open_mock.call_count == 0


def test_refused_occupied_waits_480s_records_decision_seconds_and_red_bootstrap_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert gate.ROLLBACK_REFUSED_OCCUPIED_WAIT_SECONDS == 480.0

    prev_spec = gate.parse_release_tag("gh-v3.2.15rc29")
    target_spec = gate.parse_release_tag("gh-v3.2.15rc30")
    plan = {"previous": prev_spec, "target": target_spec, "check_action": "rc_explicit_check"}
    ref = {"manifest": {"runtime_version": "3.2.15rc30"}, "dmg_sha256": "deadbeef"}

    class _FakeDummy:
        port = 5199

        def __enter__(self) -> "_FakeDummy":
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    # 1. Green path: decision logged at +287.5 s (< 480 s) is recorded as decision_seconds.
    sub_ok = tmp_path / "row-ok"
    home_ok = sub_ok / "h"
    avibe_ok = home_ok / ".avibe"
    avibe_ok.mkdir(parents=True)
    orig_ok = {
        "app": sub_ok / "Applications/Avibe.app",
        "slot_prefix": "3.2.15rc29/",
        "manifest": {"runtime_version": "3.2.15rc29"},
    }
    monotonic_ok = iter([1000.0, 1000.0, 1287.5, 1287.5])
    with (
        mock.patch.object(gate, "_prepare_env", return_value=(home_ok, avibe_ok, {})),
        mock.patch.object(gate, "_extract_signed_app", return_value=orig_ok),
        mock.patch.object(gate, "_launch_and_hydrate", return_value=mock.Mock(pid=1001)),
        mock.patch.object(gate, "_ps_case", return_value=[]),
        mock.patch.object(gate, "evaluate_single_runtime", return_value={"app": 1001, "service": 1002, "ui": 1003}),
        mock.patch.object(gate, "_create_sentinel"),
        mock.patch.object(gate, "_DummyNonAvibeServer", _FakeDummy),
        mock.patch.object(gate, "set_config_setup_port"),
        mock.patch.object(gate, "_trigger_self_update_install", return_value=["menu"]),
        mock.patch.object(gate, "bootstrap_log_has_rollback_decision", side_effect=[False, True]),
        mock.patch.object(gate, "_assert_refused_occupied_state", return_value={"state": "pending_verification"}),
        mock.patch.object(gate, "_cleanup_rollback_row"),
        mock.patch.object(gate.time, "monotonic", side_effect=lambda: next(monotonic_ok)),
        mock.patch.object(gate.time, "sleep"),
    ):
        res = gate._run_rollback_refused_occupied_row(plan, ref, sub_ok, tmp_path / "dl", token=None)
    assert res["decision_seconds"] == 287.5
    assert res["logged_refused_occupied"] is True

    # 2. Timeout path: after 480 s, GateError carries decision_wait_seconds and sanitized bootstrap_log_tail.
    sub_to = tmp_path / "row-timeout"
    home_to = sub_to / "h"
    avibe_to = home_to / ".avibe"
    avibe_to.mkdir(parents=True)
    boot_to = home_to / gate.BOOTSTRAP_LOG_REL
    boot_to.parent.mkdir(parents=True, exist_ok=True)
    boot_to.write_text(f"line1 {sub_to}\nline2 still_waiting\n", encoding="utf-8")
    orig_to = {
        "app": sub_to / "Applications/Avibe.app",
        "slot_prefix": "3.2.15rc29/",
        "manifest": {"runtime_version": "3.2.15rc29"},
    }
    monotonic_to = iter([2000.0, 2480.5, 2480.5])
    with (
        mock.patch.object(gate, "_prepare_env", return_value=(home_to, avibe_to, {})),
        mock.patch.object(gate, "_extract_signed_app", return_value=orig_to),
        mock.patch.object(gate, "_launch_and_hydrate", return_value=mock.Mock(pid=2001)),
        mock.patch.object(gate, "_ps_case", return_value=[]),
        mock.patch.object(gate, "evaluate_single_runtime", return_value={"app": 2001, "service": 2002, "ui": 2003}),
        mock.patch.object(gate, "_create_sentinel"),
        mock.patch.object(gate, "_DummyNonAvibeServer", _FakeDummy),
        mock.patch.object(gate, "set_config_setup_port"),
        mock.patch.object(gate, "_trigger_self_update_install", return_value=["menu"]),
        mock.patch.object(gate, "bootstrap_log_has_rollback_decision", return_value=False),
        mock.patch.object(gate, "_bundle_short_version", return_value="3.2.15-rc.30"),
        mock.patch.object(gate, "_cleanup_rollback_row"),
        mock.patch.object(gate.time, "monotonic", side_effect=lambda: next(monotonic_to)),
        mock.patch.object(gate.time, "sleep"),
    ):
        with pytest.raises(gate.GateError) as exc_info:
            gate._run_rollback_refused_occupied_row(plan, ref, sub_to, tmp_path / "dl", token=None)
    assert exc_info.value.code == "refused_occupied_decision_not_logged"
    assert exc_info.value.detail["wait_timeout_seconds"] == 480.0
    assert exc_info.value.detail["decision_wait_seconds"] == 480.5
    assert exc_info.value.detail["bootstrap_log_tail"] == ["line1 <case_root>", "line2 still_waiting"]

    # 3. Every red rollback row (GateError or unexpected Exception) attaches its bootstrap_log_tail.
    case_root = tmp_path / "case-red"
    for row_dirname, text in (
        ("row-refused-db", "boot-a\nboot-b\n"),
        ("row-quit-wait", "quit-a\nquit-b\n"),
    ):
        row_boot = case_root / row_dirname / "h" / gate.BOOTSTRAP_LOG_REL
        row_boot.parent.mkdir(parents=True, exist_ok=True)
        row_boot.write_text(text, encoding="utf-8")
    captured: list[dict[str, object]] = []
    with (
        mock.patch.object(gate, "_extract_signed_app", return_value=ref),
        mock.patch.object(gate, "_ps_diag_snapshot", return_value=[]),
        mock.patch.object(gate, "_run_rollback_unapproved_exits_cleanly_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_way_back_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_refused_db_row", side_effect=gate.GateError("db_boom", "product_failure", {"stage": "initial"})),
        mock.patch.object(gate, "_run_rollback_refused_occupied_row", return_value={"ok": True}),
        mock.patch.object(gate, "_run_rollback_quit_during_wait_row", side_effect=RuntimeError("quit_boom")),
    ):
        with pytest.raises(gate.GateError) as rb_exc:
            gate.run_rollback(
                "gh-v3.2.15rc29",
                "gh-v3.2.15rc30",
                case_root,
                tmp_path / "dl",
                token=None,
                rollback_row="all",
                on_row_done=lambda partial: captured.append(json.loads(json.dumps(partial))),
            )
    assert rb_exc.value.code == "rollback_rows_failed"
    failed_db = captured[-1]["rows"]["refused_database_incompatible"]
    assert failed_db["status"] == "fail"
    assert failed_db["error_detail"]["stage"] == "initial"
    assert failed_db["error_detail"]["bootstrap_log_tail"] == ["boot-a", "boot-b"]
    failed_quit = captured[-1]["rows"]["quit_during_30s_wait"]
    assert failed_quit["status"] == "fail"
    assert failed_quit["error_detail"]["type"] == "RuntimeError"
    assert failed_quit["error_detail"]["bootstrap_log_tail"] == ["quit-a", "quit-b"]

    # 4. Top-level red in main() (e.g. relaunch) also attaches bootstrap_log_tail.
    ev_dir = tmp_path / "ev-relaunch-red"
    runner_tmp = tmp_path / "runner-tmp"
    runner_tmp.mkdir()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("GITHUB_REPOSITORY", gate.intel_smoke.REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    monkeypatch.setenv("RUNNER_TEMP", str(runner_tmp))
    monkeypatch.setenv("MACOS_GATE_TARGET_TAG", "gh-v3.2.15rc30")
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "relaunch", "--evidence-dir", str(ev_dir)])

    def _fail_relaunch(_tag: str, cr: Path, _dl: Path, *, token: str | None) -> dict[str, object]:
        bl = cr / "h" / gate.BOOTSTRAP_LOG_REL
        bl.parent.mkdir(parents=True, exist_ok=True)
        bl.write_text("relaunch-tail-1\nrelaunch-tail-2\n", encoding="utf-8")
        raise gate.GateError("relaunch_boom", "product_failure", {"step": "ready"})

    with mock.patch.object(gate, "run_relaunch", side_effect=_fail_relaunch):
        assert gate.main() == 1
    verdict = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["status"] == "fail"
    assert verdict["error_detail"]["step"] == "ready"
    assert verdict["error_detail"]["bootstrap_log_tail"] == ["relaunch-tail-1", "relaunch-tail-2"]
