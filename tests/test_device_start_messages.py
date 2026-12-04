"""Contract tests for device startup failure/waiting sentences, CLI/supervisor wiring,
and Desktop receipt v1/v2 negotiation.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import device_channel_release
from vibe import cli, desktop_startup, device_cutover_handoff, device_cutover_processes, device_start_messages
from vibe import restart_supervisor, runtime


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


def test_all_21_reasons_render_exact_messages_without_internal_terms():
    db_path = "/Users/alex/.avibe/state/vibe.sqlite"
    cases = [
        (
            {"reason": "partial_cut_waiting_for_recovery"},
            "Run `vibe stop`, then `vibe start`; if that doesn't help, restart this computer.\n",
        ),
        (
            {"reason": "partial_cut_waiting_for_process", "pid": 4821, "label": "python main.py"},
            "\npython main.py (PID 4821)",
        ),
        (
            {"reason": "registry_link_target_missing", "path": db_path},
            f"Put the database file back (for example reconnect the drive it is on), then run `vibe start` again.\n"
            f"Avibe's database is a link to a file that can't be found. Nothing was changed. "
            f"To start fresh instead, remove the link.\n{db_path}",
        ),
        (
            {"reason": "registry_unreadable", "path": db_path},
            f"Check that the drive holding the database is connected and the file can be read, then run `vibe start` again.\n"
            f"Avibe couldn't read its database. Nothing was changed.\n{db_path}",
        ),
        (
            {"reason": "registry_recovery_files_present", "path": db_path},
            f"send the output of vibe status and the newest log file to {device_start_messages.SUPPORT_EMAIL}.\n{db_path}",
        ),
        ({"reason": "registry_busy"}, "Another program is using Avibe's database."),
        (
            {"reason": "registry_phase_unknown"},
            f"If it still happens after the restart, don't delete, move or replace any Avibe files, "
            f"and send the output of vibe status and the newest log file to {device_start_messages.SUPPORT_EMAIL}.",
        ),
        (
            {"reason": "partial_cut_record_conflict", "pid": 999, "label": "python main.py"},
            "Avibe's record of its earlier processes doesn't match what is running.",
        ),
        (
            {"reason": "device_recovery_failed", "pid": 999, "label": "python main.py", "path": db_path},
            "Restart this computer, then run `vibe start` again.\n"
            "Avibe couldn't finish its update, so it didn't start. "
            "If it still happens after the restart, don't delete, move or replace any Avibe files, "
            f"and send the output of vibe status and the newest log file to {device_start_messages.SUPPORT_EMAIL}.",
        ),
        (
            {"reason": "device_recovery_busy", "pid": 999, "label": "python main.py", "path": db_path},
            "Wait a moment and run `vibe start` again; if it still doesn't start, restart this computer.\n"
            "Avibe's data is in use right now, so the update couldn't finish.",
        ),
        (
            {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py"},
            "python main.py (PID 4821).",
        ),
        ({"reason": "coverage_unknown"}, "Device features are not ready: Avibe could not confirm"),
        (
            {"reason": "waiting_for_previous_service", "pid": 777, "label": "python main.py"},
            "previous Avibe (PID 777) to exit",
        ),
        (
            {"reason": "waiting_for_previous_ui", "pid": 778, "label": "python page server"},
            "previous Avibe (PID 778) to exit",
        ),
        ({"reason": "waiting_for_admission"}, "device features start by themselves when it is done."),
        ({"reason": "sealing"}, "device features start by themselves when it is done."),
        ({"reason": "waiting_for_new_listener"}, "device features start by themselves when it is done."),
        ({"reason": "installer_busy"}, "An Avibe install or update is running"),
        ({"reason": "private_store_unavailable"}, "Clear Health data in Settings › Devices"),
        (
            {"reason": "device_cut_space_short"},
            "Device features are not ready: a disk Avibe stores its data on has less than 256 MB free. "
            "Free some space, then restart Avibe; until then Avibe installs no updates, and "
            "everything else works.",
        ),
        (
            {"reason": "record_conflict", "pid": 888, "label": "python main.py"},
            f"Device features are not ready: Avibe's record of its earlier processes does not match "
            f"what is running on this computer; restart this computer, and if this stays, do not "
            f"delete, move or replace any Avibe files, and send the output of vibe status and the "
            f"newest log file to {device_start_messages.SUPPORT_EMAIL}.",
        ),
        ({"reason": "registry_uninitialized"}, "will restart once by itself"),
    ]
    assert {item[0]["reason"] for item in cases} == device_start_messages.ALL_START_REASONS
    forbidden = re.compile(r"\b(?:seal|epoch|registry|cut|guard|census|generation)\b", re.IGNORECASE)
    for payload, expected_substring in cases:
        message = device_start_messages.format_start_result_message(payload)
        assert message is not None, f"missing message for {payload}"
        assert expected_substring in message, f"{payload}: {message}"
        assert forbidden.search(message) is None, f"internal term leaked in {payload}: {message}"
        if payload["reason"] in (
            "record_conflict",
            "partial_cut_record_conflict",
            "device_recovery_failed",
            "device_recovery_busy",
        ):
            assert "PID" not in message and "999" not in message and "888" not in message and db_path not in message
        if payload["reason"] in device_start_messages.REFUSAL_REASONS:
            lines = message.splitlines()
            expected_lines = (
                3
                if payload["reason"] in device_start_messages.PATH_REASONS
                or payload["reason"] == "partial_cut_waiting_for_process"
                else 2
            )
            assert len(lines) == expected_lines, f"{payload} expected {expected_lines} lines, got {lines}"


def test_process_display_rule_drops_unreadable_invalid_or_reused_pid(monkeypatch):
    # Direct result with command unreadable or invalid pid/label falls back to no-process copy.
    a1_no_proc = device_start_messages.format_start_result_message({"reason": "partial_cut_waiting_for_recovery"})
    b2 = device_start_messages.format_start_result_message({"reason": "coverage_unknown"})
    b3_no_pid = device_start_messages.format_start_result_message({"reason": "waiting_for_previous_service"})
    assert b3_no_pid is not None and "PID" not in b3_no_pid

    for bad_label in ("process command unreadable", "python command unreadable", "bash", ""):
        assert (
            device_start_messages.format_start_result_message(
                {"reason": "partial_cut_waiting_for_process", "pid": 123, "label": bad_label}
            )
            == a1_no_proc
        )
        assert (
            device_start_messages.format_start_result_message(
                {"reason": "coverage_unknown_process", "pid": 123, "label": bad_label}
            )
            == b2
        )
        assert (
            device_start_messages.format_start_result_message(
                {"reason": "waiting_for_previous_service", "pid": 123, "label": bad_label}
            )
            == b3_no_pid
        )

    # Master adapter checks live process_start_token(pid) == blocker["start"] to prevent reused PID display.
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "live-token-2" if pid == 500 else None)
    reused_handoff = {
        "reason": "partial_cut_waiting_for_recovery",
        "code": "device_channel_not_ready",
        "writer_pid": 100,
        "writer_start": "writer-1",
        "last_observed_blocker": {
            "pid": 500,
            "start": "old-token-1",
            "label": "python main.py",
            "reason": "awaiting_exit",
        },
    }
    assert device_start_messages.project_handoff_status(reused_handoff) == {
        "reason": "partial_cut_waiting_for_recovery"
    }

    live_handoff = {
        **reused_handoff,
        "last_observed_blocker": {
            "pid": 500,
            "start": "live-token-2",
            "label": "python main.py",
            "reason": "awaiting_exit",
        },
    }
    assert device_start_messages.project_handoff_status(live_handoff) == {
        "reason": "partial_cut_waiting_for_process",
        "pid": 500,
        "label": "python main.py",
    }

    # record_conflict maps to A7/B7 without exposing pid/label.
    conflict_handoff = {
        **live_handoff,
        "last_observed_blocker": {
            "pid": 500,
            "start": "live-token-2",
            "label": "process command unreadable",
            "reason": "record_conflict",
        },
    }
    assert device_start_messages.project_handoff_status(conflict_handoff) == {
        "reason": "partial_cut_record_conflict"
    }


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


def test_refused_start_result_delegates_to_the_launch_reader(monkeypatch, tmp_path):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.delattr(device_cutover_handoff, "refused_start_result", raising=False)
    monkeypatch.setattr(device_cutover_handoff, "local_status", lambda: pytest.fail("unbound status read"))
    launch = {"pid": 4242, "writer_start": "child", "since": 1700000000.5}
    read = device_start_messages.refused_start_result
    assert read(**launch) is None  # master has no launch-specific reader

    path = str(tmp_path / "state.db")
    monkeypatch.setattr(device_start_messages.paths, "get_sqlite_state_path", lambda: Path(path))
    reader = Mock(return_value={"reason": "registry_link_target_missing", "path": path})
    monkeypatch.setattr(device_cutover_handoff, "refused_start_result", reader, raising=False)
    assert read(**launch).message.splitlines() == [
        "Put the database file back (for example reconnect the drive it is on), then run `vibe start` again.",
        "Avibe's database is a link to a file that can't be found. Nothing was changed. To start fresh instead, remove the link.",
        path,
    ]
    reader.assert_called_once_with(pid=4242, writer_start="child", since=1700000000.5)
    reader.reset_mock()
    for missing in ({"pid": None}, {"writer_start": None}, {"writer_start": ""}):
        assert read(**(launch | missing)) is None
    for invalid in (None, True, "123", 0, -1, float("nan"), float("inf")):
        assert read(**(launch | {"since": invalid})) is None
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    assert read(**launch) is None
    reader.assert_not_called()


def test_cmd_start_prints_single_sentence_and_negotiates_receipt_version(monkeypatch, capsys, tmp_path):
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
    monkeypatch.setattr(runtime, "roll_back_start", lambda *args: None)
    monkeypatch.setattr(runtime, "service_start_failure", lambda **kwargs: None)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda: [])
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: [])
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(runtime, "_record_service_pid_reservation", lambda pid: None)
    monkeypatch.setattr(runtime, "wait_for_service_pid", lambda pid, timeout: False)
    monkeypatch.setattr(runtime, "_SERVICE_START_PROCESSES", {})
    before = time.time()
    spawned_at = None
    reader = Mock(return_value={"reason": "registry_link_target_missing", "path": str(db_path)})
    monkeypatch.setattr(device_cutover_handoff, "refused_start_result", reader, raising=False)
    observed = []
    live_token = None

    def observe(pid):
        observed.append((pid, live_token))
        return live_token

    def failing_spawn(*args, hand_over, **kwargs):
        nonlocal live_token, spawned_at
        live_token = "child"
        spawned_at = time.time()
        child = SimpleNamespace(pid=1234, poll=lambda: 1)
        hand_over(child)
        live_token = "replacement"  # same pid belongs to someone else by the time the CLI handles failure
        return child

    monkeypatch.setattr(runtime, "process_start_token", observe)
    monkeypatch.setattr(runtime, "spawn_service_background_process", failing_spawn)

    # Switch OFF: unchanged RuntimeError and v1 receipt.
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    with pytest.raises(RuntimeError):
        cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=2)
    out = capsys.readouterr().out
    assert '"schema_version":1' in out
    assert '"reason":"runtime_not_ready"' in out
    assert observed == []  # no new process inspection in ordinary builds
    reader.assert_not_called()

    # Switch ON, CLI (no receipt): prints one sentence to stderr, exits 1, no traceback.
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    assert cli.cmd_start(open_browser=False) == 1
    captured = capsys.readouterr()
    assert str(db_path) in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""
    assert observed == [(1234, "child")]

    # Even after PID reuse, only the child's observed birth and pre-spawn wall time travel to the reader.
    since = reader.call_args.kwargs["since"]
    assert before <= since <= spawned_at
    reader.assert_called_once_with(pid=1234, writer_start="child", since=since)

    # Switch ON, older Desktop (version 1): emits v1 frame only (never v2 reason or path).
    assert cli.cmd_start(open_browser=False, desktop_receipt=True) == 1
    captured = capsys.readouterr()
    frame_v1 = json.loads(captured.out.strip().removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
    assert frame_v1 == {
        "schema_version": 1,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "runtime_not_ready",
    }

    # Switch ON, newer Desktop (version 2): emits v2 frame with reason and validated path.
    assert cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=2) == 1
    captured = capsys.readouterr()
    frame_v2 = json.loads(captured.out.strip().removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX))
    assert frame_v2 == {
        "schema_version": 2,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "registry_link_target_missing",
        "path": str(db_path),
    }

    # If the refusal lookup itself raises, rollback and the v1 Desktop receipt still run.
    rollback_calls: list[tuple] = []
    monkeypatch.setattr(runtime, "roll_back_start", lambda *args: rollback_calls.append(args))
    monkeypatch.setattr(
        device_start_messages,
        "refused_start_result",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("handoff read boom")),
    )
    with pytest.raises(RuntimeError, match="Vibe service process pid=1234 exited"):
        cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=2)
    assert len(rollback_calls) == 1
    fallback_out = capsys.readouterr().out.strip()
    assert json.loads(fallback_out.removeprefix(desktop_startup.DESKTOP_START_RECEIPT_PREFIX)) == {
        "schema_version": 1,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "runtime_not_ready",
    }


def test_cmd_status_adds_message_only_when_switch_on(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_render_status", lambda: json.dumps({"state": "running"}))
    monkeypatch.setattr("vibe.upgrade.blocked_upgrade_for_cli", lambda _v: None)
    monkeypatch.setattr(
        device_cutover_handoff,
        "local_status",
        lambda: {
            "reason": "installer_busy",
            "code": "device_channel_not_ready",
            "writer_pid": 10,
            "writer_start": "100.0",
        },
    )

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    assert cli.cmd_status() == 0
    off_payload = json.loads(capsys.readouterr().out)
    assert "device_upgrade" not in off_payload

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    assert cli.cmd_status() == 0
    on_payload = json.loads(capsys.readouterr().out)
    assert on_payload["device_upgrade"]["reason"] == "installer_busy"
    assert on_payload["device_upgrade"]["message"] == (
        "An Avibe install or update is running; device features start by themselves once it has finished."
    )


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


def test_cut_state_exception_messages(monkeypatch, tmp_path):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(device_start_messages.paths, "get_sqlite_state_path", lambda: db_path)

    msg_link = device_start_messages.format_cut_state_exception(
        device_cutover_handoff._MissingRegistryTarget("missing link")
    )
    assert msg_link is not None and str(db_path) in msg_link

    busy_exc = sqlite3.OperationalError("database is locked")
    msg_busy = device_start_messages.format_cut_state_exception(busy_exc)
    assert msg_busy is not None and "Another program is using Avibe's database." in msg_busy

    msg_unreadable = device_start_messages.format_cut_state_exception(OSError("permission denied"))
    assert msg_unreadable is not None and str(db_path) in msg_unreadable

    msg_recovery = device_start_messages.format_cut_state_exception(
        device_cutover_handoff.InvalidCutoverState("Main registry missing with SQLite recovery files present")
    )
    assert msg_recovery is not None
    assert "missing or empty" in msg_recovery
    assert str(db_path) in msg_recovery
    assert device_start_messages.SUPPORT_EMAIL in msg_recovery

    msg_unknown = device_start_messages.format_cut_state_exception(
        device_cutover_handoff.InvalidCutoverState("malformed receipt")
    )
    assert msg_unknown is not None and device_start_messages.SUPPORT_EMAIL in msg_unknown


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('protected', [False, True], ids=['unused-home', 'protected-health'])
def test_cut_state_error_keeps_ordinary_restart_plan(tmp_path, monkeypatch, request, protected):
    import os
    import shutil
    from contextlib import closing

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    if protected:
        shutil.copytree(request.getfixturevalue('tagged_device_seed')('pair'), home)
        store = device_cutover_handoff.paths.get_sqlite_state_path().parent / 'mobile/mobile.sqlite3'
        with closing(sqlite3.connect(store.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
    else:
        home.mkdir(mode=0o700)
    assert device_cutover_handoff._has_device_data() is protected
    budgets, operations, statuses = [], [], []
    def missing(*, budget_seconds):
        budgets.append(budget_seconds)
        raise device_cutover_handoff._MissingRegistryTarget('dangling symlink')
    monkeypatch.setattr(device_cutover_handoff, 'cut_state', missing)
    monkeypatch.setattr(restart_supervisor, '_write_status', lambda p: statuses.append(dict(p)))
    monkeypatch.setattr(restart_supervisor, '_stop_runtime_for_restart', lambda *, stop_ui, **kw:
                        operations.append(('stop', stop_ui)) or (True, {}, 0, None, True, 0))
    monkeypatch.setattr(restart_supervisor, '_start_runtime_processes', lambda *, start_ui, **kw:
                        operations.append(('start', start_ui)) or restart_supervisor.StartedRuntime(os.getpid(), None))
    monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **kw: pid)
    monkeypatch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
    monkeypatch.setattr(restart_supervisor, '_carry_desktop_identity', lambda: 'fixture')
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
    result = restart_supervisor._run_restart_job(job_id='job-cut-err', delay_seconds=0, vibe_path=None,
                                                  trigger='cli', scope='service')
    assert result == 0 and budgets == [0]
    assert operations == [('stop', False), ('start', False)]
    assert statuses and all(status.get('error') is None for status in statuses)
    assert not device_cutover_handoff._status_path().exists()
