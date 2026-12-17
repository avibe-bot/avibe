"""Contract tests for device startup status, CLI/supervisor wiring,
and Desktop receipt v1/v2 validation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import device_channel_release
from tests.fake_pid_helpers import fake_pid
from vibe import cli, desktop_startup, device_cutover_processes, device_start_messages
from vibe import device_storage_state, restart_supervisor, runtime

pytestmark = pytest.mark.reap_processes


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_support_email_matches_ui_source_of_truth():
    support_ts = (REPO_ROOT / "ui" / "src" / "lib" / "support.ts").read_text(encoding="utf-8")
    match = re.search(r"export const SUPPORT_EMAIL\s*=\s*'([^']+)'", support_ts)
    assert match is not None, "SUPPORT_EMAIL declaration not found in ui/src/lib/support.ts"
    assert device_start_messages.SUPPORT_EMAIL == match.group(1)

    desktop_lib_rs = (REPO_ROOT / "desktop" / "src-tauri" / "src" / "lib.rs").read_text(encoding="utf-8")
    rust_match = re.search(r'const SUPPORT_MAIL_URL:\s*&str\s*=\s*"mailto:([^"]+)"', desktop_lib_rs)
    assert rust_match is not None, "SUPPORT_MAIL_URL declaration not found in desktop/src-tauri/src/lib.rs"
    assert rust_match.group(1) == match.group(1)


def test_allowed_blocker_labels_match_handoff_vocabulary_excluding_unreadable():
    expected = {
        label
        for label in device_cutover_processes._LABELS
        if not label.endswith("command unreadable")
    }
    assert device_start_messages.ALLOWED_BLOCKER_LABELS == expected
    assert "python command unreadable" not in device_start_messages.ALLOWED_BLOCKER_LABELS
    assert "process command unreadable" not in device_start_messages.ALLOWED_BLOCKER_LABELS


def test_desktop_startup_receipt_v1_rejects_v2_and_v2_validates_fields():
    # v1 rejects every v2 reason and every v2 field.
    with pytest.raises(ValueError):
        desktop_startup.desktop_start_receipt_line(
            origin="http://127.0.0.1:5123",
            outcome="failed",
            reason="registry_link_target_missing",
            schema_version=1,
        )
    with pytest.raises(ValueError):
        desktop_startup.desktop_start_receipt_line(
            origin="http://127.0.0.1:5123",
            outcome="failed",
            reason="runtime_not_ready",
            schema_version=1,
            path="/tmp/state.db",
        )
    with pytest.raises(ValueError):
        desktop_startup.desktop_start_receipt_line(
            origin="http://127.0.0.1:5123",
            outcome="ready",
            schema_version=2,
            path="/tmp/state.db",
        )

    # v2 reason-only device recovery refusals reject v1 and strip any detail fields in v2.
    for recovery_reason in ("device_recovery_failed", "device_recovery_busy"):
        with pytest.raises(ValueError):
            desktop_startup.desktop_start_receipt_line(
                origin="http://127.0.0.1:5123",
                outcome="failed",
                reason=recovery_reason,
                schema_version=1,
            )
        recovery_frame = desktop_startup.desktop_start_receipt_line(
            origin="http://127.0.0.1:5123",
            outcome="failed",
            reason=recovery_reason,
            schema_version=2,
            pid=4821,
            label="python main.py",
            path="/Users/alex/.avibe/state/vibe.sqlite",
        )
        assert json.loads(recovery_frame.removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX)) == {
            "schema_version": 2,
            "outcome": "failed",
            "origin": "http://127.0.0.1:5123",
            "reason": recovery_reason,
        }

    # v2 downgrades unreadable/invalid process label to partial_cut_waiting_for_recovery.
    downgraded = desktop_startup.desktop_start_receipt_line(
        origin="http://127.0.0.1:5123",
        outcome="failed",
        reason="partial_cut_waiting_for_process",
        schema_version=2,
        pid=42,
        label="process command unreadable",
    )
    payload = json.loads(downgraded.removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
    assert payload == {
        "schema_version": 2,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "partial_cut_waiting_for_recovery",
    }

    # v2 drops invalid paths (relative, control chars, bidi format chars) and bounds valid non-ASCII paths.
    for invalid_path in (
        "relative/vibe.sqlite",
        "/tmp/bad\npath",
        "/Users/a\u202eb/vibe.sqlite",
        "/Users/a\u2066b/vibe.sqlite",
        "/Users/a\u200fb/vibe.sqlite",
    ):
        assert device_start_messages.valid_path(invalid_path) is None
        bad_path = desktop_startup.desktop_start_receipt_line(
            origin="http://127.0.0.1:5123",
            outcome="failed",
            reason="registry_unreadable",
            schema_version=2,
            path=invalid_path,
        )
        assert "path" not in json.loads(bad_path.removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))

    # Worst-case 2-byte UTF-8 characters up to MAX_RECEIPT_PATH_BYTES still fit under 4096 bytes.
    max_non_ascii_path = "/" + ("é" * ((device_start_messages.MAX_RECEIPT_PATH_BYTES - 1) // 2))
    frame = desktop_startup.desktop_start_receipt_line(
        origin="http://[::1]:5123",
        outcome="failed",
        reason="registry_recovery_files_present",
        schema_version=2,
        path=max_non_ascii_path,
    )
    assert len(frame.encode("utf-8")) <= desktop_startup.DESKTOP_START_RECEIPT_MAX_BYTES


@pytest.mark.parametrize("shipping", [False, True], ids=["switch-off", "switch-on"])
def test_cmd_start_ordinary_exit_rolls_back_and_emits_v1_receipt(monkeypatch, capsys, tmp_path, shipping):
    db_path = tmp_path / "state.db"
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli.paths, "get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(cli.paths, "get_runtime_pid_path", lambda: tmp_path / "vibe.pid")
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(runtime, "offline_maintenance_holds_service_lock", lambda: False)
    monkeypatch.setattr(runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    rollback_calls: list[tuple] = []
    monkeypatch.setattr(runtime, "roll_back_start", lambda *args: rollback_calls.append(args))
    monkeypatch.setattr(runtime, "service_start_failure", lambda **kwargs: None)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda: [])
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: [])
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(runtime, "_record_service_pid_reservation", lambda pid: None)
    monkeypatch.setattr(runtime, "wait_for_service_pid", lambda pid, timeout: False)
    monkeypatch.setattr(runtime, "_SERVICE_START_PROCESSES", {})
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", shipping)

    child_pid = fake_pid()

    def failing_spawn(*args, hand_over, **kwargs):
        child = SimpleNamespace(pid=child_pid, poll=lambda: 1)
        hand_over(child)
        return child

    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "child")
    monkeypatch.setattr(runtime, "spawn_service_background_process", failing_spawn)

    with pytest.raises(RuntimeError, match=f"Vibe service process pid={child_pid} exited"):
        cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=2)
    assert len(rollback_calls) == 1
    frame = json.loads(capsys.readouterr().out.strip().removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
    assert frame == {
        "schema_version": 1,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "runtime_not_ready",
    }

    with pytest.raises(RuntimeError, match=f"Vibe service process pid={child_pid} exited"):
        cli.cmd_start(open_browser=False)
    assert len(rollback_calls) == 2


def test_cmd_status_adds_message_only_when_switch_on(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "render_status", lambda: json.dumps({"state": "running"}))
    monkeypatch.setattr("vibe.upgrade.blocked_upgrade_for_cli", lambda _v: None)

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    monkeypatch.setattr(
        device_storage_state,
        "current_state",
        lambda: pytest.fail("switch OFF queried device storage state"),
    )
    assert cli.cmd_status() == 0
    off_payload = json.loads(capsys.readouterr().out)
    assert "device_storage" not in off_payload

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    for observed, expected in (
        (
            device_storage_state.WAITING,
            {"state": "waiting", "message": "Restart Avibe once to use phone features."},
        ),
        (
            device_storage_state.QUIET,
            {"state": "waiting", "message": "Restart Avibe once to use phone features."},
        ),
        (
            device_storage_state.LOW_SPACE,
            {
                "state": "waiting",
                "message": "Not enough disk space for phone features. Free up space, then restart Avibe once.",
            },
        ),
        (
            device_storage_state.UNCLASSIFIED_WAITING,
            None,
        ),
        (
            device_storage_state.UNUSABLE,
            {
                "state": "unusable",
                "message": "The device data on this Avibe can't be used. Clear it, then link your phone again.",
            },
        ),
        (device_storage_state.READY, None),
    ):
        monkeypatch.setattr(device_storage_state, "current_state", lambda _s=observed: _s)
        assert cli.cmd_status() == 0
        on_payload = json.loads(capsys.readouterr().out)
        if expected is None:
            assert "device_storage" not in on_payload
        else:
            assert on_payload["device_storage"] == expected


def test_start_parser_routes_desktop_receipt_version(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "_generation_downgrade_blocks", lambda *args, **kwargs: False)
    monkeypatch.setattr(cli, "cmd_start", lambda **kwargs: calls.append(kwargs) or 0)

    monkeypatch.setattr(
        cli.sys,
        "argv",
        ["vibe", "start", "--no-open-browser", "--desktop-receipt", "--desktop-receipt-version", "2"],
    )
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 0
    assert calls == [{"open_browser": False, "hand_over": False, "desktop_receipt": True, "desktop_receipt_version": 2}]

    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["start", "--desktop-receipt", "--desktop-receipt-version", "0"])


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize("protected", [False, True], ids=["unused-home", "protected-health"])
def test_cut_state_error_keeps_ordinary_restart_plan(tmp_path, monkeypatch, request, protected):
    from config import paths

    home = tmp_path / "instance"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    if protected:
        shutil.copytree(request.getfixturevalue("tagged_device_seed")("pair"), home)
        store = paths.get_sqlite_state_path().parent / "mobile/mobile.sqlite3"
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT count(*) FROM health_days").fetchone()[0] > 0
        before_health = store.read_bytes()
    else:
        home.mkdir(mode=0o700)
        before_health = None
    reg = paths.get_sqlite_state_path()
    reg.parent.mkdir(parents=True, exist_ok=True)
    if reg.exists() or reg.is_symlink():
        reg.unlink()
    reg.symlink_to(tmp_path / "absent.sqlite")

    operations, statuses = [], []
    monkeypatch.setattr(restart_supervisor, "_write_status", lambda p: statuses.append(dict(p)))
    monkeypatch.setattr(
        restart_supervisor,
        "_stop_runtime_for_restart",
        lambda *, stop_ui, **kw: operations.append(("stop", stop_ui)) or (True, {}, 0, None, True, 0),
    )
    monkeypatch.setattr(
        restart_supervisor,
        "_start_runtime_processes",
        lambda *, start_ui, **kw: operations.append(("start", start_ui))
        or restart_supervisor.StartedRuntime(os.getpid(), None),
    )
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kw: pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda *a, **kw: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "fixture")
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **_: None)
    result = restart_supervisor._run_restart_job(
        job_id="job-cut-err",
        delay_seconds=0,
        vibe_path=None,
        trigger="cli",
        scope="service",
    )
    assert result == 0
    assert operations == [("stop", False), ("start", False)]
    assert statuses and all(status.get("error") is None for status in statuses)
    assert reg.is_symlink() and not reg.exists()
    if protected:
        assert store.read_bytes() == before_health
