"""Contract tests for device startup failure/waiting sentences, CLI/supervisor wiring,
and Desktop receipt v1/v2 negotiation.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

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


def test_all_19_reasons_render_exact_single_sentences_without_internal_terms():
    db_path = "/Users/alex/.avibe/state/state.db"
    cases = [
        ({"reason": "partial_cut_waiting_for_recovery"}, "run `vibe stop`, then `vibe start` again"),
        (
            {"reason": "partial_cut_waiting_for_process", "pid": 4821, "label": "python main.py"},
            "waiting for python main.py (PID 4821) to exit",
        ),
        (
            {"reason": "registry_link_target_missing", "path": db_path},
            f"Avibe's database at {db_path} is a link to a file that is missing",
        ),
        (
            {"reason": "registry_unreadable", "path": db_path},
            f"Avibe could not read its database at {db_path}",
        ),
        (
            {"reason": "registry_recovery_files_present", "path": db_path},
            f"contact {device_start_messages.SUPPORT_EMAIL} if you have no copy of it.",
        ),
        ({"reason": "registry_busy"}, "in use by another program right now"),
        (
            {"reason": "registry_phase_unknown"},
            f"do not delete, move or replace any Avibe files, and contact {device_start_messages.SUPPORT_EMAIL}.",
        ),
        (
            {"reason": "partial_cut_record_conflict", "pid": 999, "label": "python main.py"},
            f"record of the processes it ran before does not match what is running on this computer",
        ),
        (
            {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py"},
            "python main.py (PID 4821).",
        ),
        ({"reason": "coverage_unknown"}, "run `vibe restart`, and if this stays, restart this computer."),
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
            {"reason": "record_conflict", "pid": 888, "label": "python main.py"},
            f"contact {device_start_messages.SUPPORT_EMAIL}.",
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
        if payload["reason"] in ("record_conflict", "partial_cut_record_conflict"):
            assert "PID" not in message and "999" not in message and "888" not in message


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

    # v2 drops invalid paths and bounds valid non-ASCII paths well under 4096 bytes.
    bad_path = desktop_startup.desktop_start_receipt_line(
        origin="http://127.0.0.1:5123",
        outcome="failed",
        reason="registry_unreadable",
        schema_version=2,
        path="relative/state.db",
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


def test_refused_start_result_requires_both_writer_pid_and_writer_start(monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    record = {
        "reason": "registry_link_target_missing",
        "code": "device_channel_not_ready",
        "writer_pid": 4242,
        "writer_start": "1700000000.5",
    }
    monkeypatch.setattr(device_cutover_handoff, "local_status", lambda: record)

    assert device_start_messages.refused_start_result(4242, "1700000000.5") is not None
    assert device_start_messages.refused_start_result(4242, "1700000099.9") is None
    assert device_start_messages.refused_start_result(9999, "1700000000.5") is None
    assert device_start_messages.refused_start_result(4242, None) is None

    # Switch off: returns None even with a matching record.
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    assert device_start_messages.refused_start_result(4242, "1700000000.5") is None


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
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "svc-birth-1" if pid == 1234 else None)

    def failing_start_service(*, start_info=None, **kwargs):
        if start_info is not None:
            start_info.capture(1234, reused=False)
        raise RuntimeError("Vibe service process pid=1234 exited with code 1 before acquiring the service lock")

    monkeypatch.setattr(runtime, "start_service", failing_start_service)
    monkeypatch.setattr(
        device_cutover_handoff,
        "local_status",
        lambda: {
            "reason": "registry_link_target_missing",
            "code": "device_channel_not_ready",
            "writer_pid": 1234,
            "writer_start": "svc-birth-1",
        },
    )

    # Switch OFF: unchanged RuntimeError and v1 receipt.
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    with pytest.raises(RuntimeError):
        cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=2)
    out = capsys.readouterr().out
    assert '"schema_version":1' in out
    assert '"reason":"runtime_not_ready"' in out

    # Switch ON, CLI (no receipt): prints one sentence to stderr, exits 1, no traceback.
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    assert cli.cmd_start(open_browser=False) == 1
    captured = capsys.readouterr()
    assert str(db_path) in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""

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


def test_restart_supervisor_maps_cut_state_exceptions_and_logs_technical_cause(monkeypatch, tmp_path):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(device_start_messages.paths, "get_sqlite_state_path", lambda: db_path)

    msg_link = device_start_messages.format_cut_state_exception(
        device_cutover_handoff._MissingRegistryTarget("missing link")
    )
    assert msg_link is not None and str(db_path) in msg_link

    busy_exc = sqlite3.OperationalError("database is locked")
    msg_busy = device_start_messages.format_cut_state_exception(busy_exc)
    assert msg_busy is not None and "in use by another program" in msg_busy

    msg_unreadable = device_start_messages.format_cut_state_exception(OSError("permission denied"))
    assert msg_unreadable is not None and str(db_path) in msg_unreadable

    msg_unknown = device_start_messages.format_cut_state_exception(
        device_cutover_handoff.InvalidCutoverState("malformed receipt")
    )
    assert msg_unknown is not None and device_start_messages.SUPPORT_EMAIL in msg_unknown

    # Exercise _run_restart_job end-to-end when cut_state() raises _MissingRegistryTarget:
    # records the sentence in restart_status.json and keeps the technical cause in the log.
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: tmp_path)
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "_restart_log_path", lambda job_id: tmp_path / f"{job_id}.log")
    recorded_statuses: list[dict] = []
    monkeypatch.setattr(restart_supervisor, "_write_status", lambda p: recorded_statuses.append(dict(p)))
    monkeypatch.setattr(restart_supervisor, "_read_recorded_pid", lambda: None)
    monkeypatch.setattr("storage.migrations.guard_source_checkout_default_state_bootstrap", lambda: None)
    monkeypatch.setattr(
        device_cutover_handoff,
        "cut_state",
        lambda: (_ for _ in ()).throw(device_cutover_handoff._MissingRegistryTarget("dangling symlink")),
    )

    rc = restart_supervisor._run_restart_job(
        job_id="job-cut-err",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="cli",
    )
    assert rc == 3
    assert recorded_statuses[-1]["error"] == msg_link
    log_text = (tmp_path / "job-cut-err.log").read_text(encoding="utf-8")
    assert "device storage startup check failed: dangling symlink" in log_text
    assert not (tmp_path / "device-handoff.json").exists()


def test_not_avibe_slot_only_applies_to_eligible_process_waits_and_never_from_master_adapter(monkeypatch):
    flag = device_start_messages.NOT_AVIBE_ELIGIBLE_FIELD
    eligible = {
        "reason": "coverage_unknown_process",
        "pid": 4821,
        "label": "python main.py",
        flag: True,
    }
    status_msg = device_start_messages.format_start_result_message(eligible)
    assert status_msg == (
        "Device features are waiting for another program to end before the update can finish: "
        "python main.py (PID 4821); if it is your own program and has to keep running, "
        "run `vibe device not-avibe 4821` in a terminal on this computer."
    )
    assert ".;" not in status_msg

    agent_extra = (
        "If the user says it is their own program and it must keep running, "
        "tell them to run `vibe device not-avibe 4821` themselves in a terminal on that computer; "
        "you cannot run it for them."
    )
    assert device_start_messages.format_agent_not_avibe_sentence(eligible) == agent_extra
    assert device_start_messages.format_start_result_message(eligible, surface="agent") == (
        "Device features are waiting for another program to end before the update can finish: "
        f"python main.py (PID 4821). {agent_extra}"
    )
    assert (
        device_start_messages.append_agent_not_avibe_sentence("Waiting for python main.py (PID 4821).", eligible)
        == f"Waiting for python main.py (PID 4821). {agent_extra}"
    )

    # Also works on waiting_for_previous_service / waiting_for_previous_ui when flagged.
    prev_wait = {
        "reason": "waiting_for_previous_service",
        "pid": 777,
        "label": "python main.py",
        flag: True,
    }
    prev_msg = device_start_messages.format_start_result_message(prev_wait)
    assert prev_msg is not None
    assert prev_msg.endswith(
        "once that has happened; if it is your own program and has to keep running, "
        "run `vibe device not-avibe 777` in a terminal on this computer."
    )

    # Non-True values, unreadable label, missing PID, refusals, and non-process waits never emit the clause.
    for ineligible in [
        {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py"},
        {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py", flag: False},
        {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py", flag: 1},
        {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py", flag: "true"},
        {"reason": "coverage_unknown_process", "pid": 4821, "label": "python command unreadable", flag: True},
        {"reason": "coverage_unknown_process", "label": "python main.py", flag: True},
        {"reason": "partial_cut_waiting_for_process", "pid": 4821, "label": "python main.py", flag: True},
        {"reason": "record_conflict", "pid": 4821, "label": "python main.py", flag: True},
        {"reason": "coverage_unknown", flag: True},
    ]:
        rendered = device_start_messages.format_start_result_message(ineligible)
        assert rendered is not None
        assert "not-avibe" not in rendered, f"unexpected not-avibe clause for {ineligible}: {rendered}"
        assert device_start_messages.format_agent_not_avibe_sentence(ineligible) is None
        assert device_start_messages.append_agent_not_avibe_sentence("Base.", ineligible) == "Base."

    # Refusal projection never carries or renders the wait-only clause.
    refusal = device_start_messages._start_refusal_from_result(
        {"reason": "partial_cut_waiting_for_process", "pid": 4821, "label": "python main.py", flag: True}
    )
    assert refusal is not None
    assert "not-avibe" not in refusal.message

    # On master (no embedded start_result), the adapter never sets the boolean.
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "tok-4821" if pid == 4821 else None)
    master_projected = device_start_messages.project_handoff_status(
        {
            "reason": "coverage_unknown",
            flag: True,
            "last_observed_blocker": {
                "pid": 4821,
                "start": "tok-4821",
                "label": "python main.py",
                "reason": "coverage_unknown",
            },
        }
    )
    assert master_projected == {"reason": "coverage_unknown_process", "pid": 4821, "label": "python main.py"}
    assert flag not in master_projected

    # Once #4700 provides embedded start_result with the flag, format_handoff_message passes it through.
    handoff_with_start_result = {"reason": "coverage_unknown", "start_result": eligible}
    assert device_start_messages.format_handoff_message(handoff_with_start_result) == status_msg
