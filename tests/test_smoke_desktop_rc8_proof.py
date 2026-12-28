"""Unit tests for the signed-DMG RC8 migration proof evaluators and helpers."""
from __future__ import annotations

import io
import json
import os
import shutil
from pathlib import Path
import urllib.error

import pytest

from scripts import smoke_desktop_first_open_attach as attach
from scripts import smoke_desktop_rc8_proof as rc8


def test_load_rc8_i18n_contract_reads_all_required_keys_from_repo_catalogs():
    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    assert copy["dialog_title"]
    assert copy["dialog_accept"]
    assert copy["dialog_decline"]
    assert copy["toast_finished"]
    assert copy["settings_title"]
    assert copy["settings_action"]
    assert copy["settings_managed"]
    assert copy["unrecovered_cli_do"]
    assert copy["unrecovered_cli_why"]
    assert copy["bootstrap_database_migrating"]
    assert len(copy["forbidden_takeover_labels"]) >= 10


def test_contains_label_matches_split_webkit_ax_static_text_fragments():
    from scripts import macos_ax_helper as ax_helper

    def _node(label: str, *, in_web_area: bool = True) -> ax_helper.AXNode:
        return ax_helper.AXNode(
            role="AXStaticText",
            subrole="",
            depth=2,
            in_web_area=in_web_area,
            dom_id="",
            identifier="",
            labels=(label,),
            frame=None,
            actions=(),
        )

    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    # bootstrapView.ts splits `vibe start` into a separate command <span>, producing
    # three sibling AXStaticText nodes inside AXWebArea.
    split_nodes = [
        _node("Run "),
        _node("vibe start"),
        _node(" in a terminal, then press Try again."),
    ]
    assert rc8._contains_label(split_nodes, copy["unrecovered_cli_do"]) is True
    assert rc8._contains_label(split_nodes, copy["unrecovered_cli_why"]) is False

    # Punctuation immediately after a nowrap span (e.g. `Settings › General` + `.`) also matches.
    punct_nodes = [
        _node("You can switch later in"),
        _node("Settings › General"),
        _node("."),
    ]
    assert rc8._contains_label(punct_nodes, "You can switch later in Settings › General.") is True

    # Non-web-area chrome nodes are still ignored.
    outside_nodes = [_node(copy["unrecovered_cli_do"], in_web_area=False)]
    assert rc8._contains_label(outside_nodes, copy["unrecovered_cli_do"]) is False


def test_bootstrap_migration_steps_parser_checks_all_three_steps_and_completed():
    log = (
        '2026-12-21T00:00:01.000Z migration.precheck app="3.2.15-rc.8" outcome="ok"\n'
        '2026-12-21T00:00:02.000Z migration.step app="3.2.15-rc.8" step="stop_script" outcome="ok"\n'
        '2026-12-21T00:00:05.000Z migration.step app="3.2.15-rc.8" step="start_bundled" outcome="ok"\n'
        '2026-12-21T00:00:06.000Z migration.step app="3.2.15-rc.8" step="install_trampoline" outcome="ok"\n'
        '2026-12-21T00:00:06.500Z migration.completed app="3.2.15-rc.8" runtime_id="abc"\n'
    )
    steps = rc8._bootstrap_migration_steps_ok(log)
    assert all(steps.values())


def test_probe_ready_status_parses_503_database_migrating_json(monkeypatch):
    payload = json.dumps({"schema_version": 1, "product": "avibe", "ready": False, "code": "database_migrating"}).encode("utf-8")

    def fake_urlopen(_req, timeout=2.0):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:5123/ready",
            503,
            "Service Unavailable",
            hdrs=None,
            fp=io.BytesIO(payload),
        )

    monkeypatch.setattr(rc8.urllib.request, "urlopen", fake_urlopen)
    status, body = rc8._probe_ready_status()
    assert status == 503
    assert body["code"] == "database_migrating"
    assert body["ready"] is False


def test_evaluate_r1a_script_accept_passes_and_fails_closed():
    rid = "a" * 64
    base_kw = dict(
        ask_seen=True,
        pre_accept_destructive_events=[],
        accept_clicked=True,
        accept_click_method="ax_press",
        bootstrap_steps={
            "precheck_ok": True,
            "stop_script_ok": True,
            "start_bundled_ok": True,
            "install_trampoline_ok": True,
            "completed_logged": True,
        },
        ax_progress_notices_seen=["takeover_stopping", "takeover_starting"],
        toast_seen=True,
        ready_payload={"ready": True, "desktop_runtime_id": rid},
        expected_runtime_id=rid,
        version_payload={"managed_by": "desktop", "current": "3.2.15rc8"},
        expected_version="3.2.15rc8",
        home_record={"migrated_at": "2026-12-21T00:00:07Z", "in_progress": None, "autostart_was_on": True},
        trampoline_version_ok=True,
        trampoline_stop_summary={
            "plain_refused_code": True,
            "agent_refused_code": True,
            "plain_refusal_text_ok": True,
            "agent_refusal_text_ok": True,
            "pids_and_starts_unchanged": True,
        },
        settings_managed_visible=True,
        settings_offer_action_absent=True,
        relaunch_ask_absent=True,
        cli_autostart_enabled_before=True,
        login_agent_state={
            "old_plist_absent": True,
            "old_agent_unloaded": True,
            "desktop_plist_present": True,
            "desktop_plist_valid": True,
        },
    )
    ok = rc8.evaluate_r1a_script_accept(**base_kw)
    assert ok["toast_seen"] is True
    assert ok["autostart_was_on_recorded"] is True
    assert ok["desktop_autostart_pending_cleared"] is True
    assert ok["failures"] == []

    for override, expected_reason in (
        ({"toast_seen": False}, "r1a_completion_toast_not_observed"),
        ({"cli_autostart_enabled_before": False}, "r1a_cli_autostart_not_enabled_before"),
        (
            {"home_record": {"migrated_at": "2026-12-21T00:00:07Z", "in_progress": None, "autostart_was_on": True, "desktop_autostart_pending": True}},
            "r1a_autostart_handoff_state_invalid",
        ),
        (
            {"login_agent_state": {"old_plist_absent": False, "old_agent_unloaded": True, "desktop_plist_present": True, "desktop_plist_valid": True}},
            "r1a_old_login_agent_still_present",
        ),
        (
            {"login_agent_state": {"old_plist_absent": True, "old_agent_unloaded": True, "desktop_plist_present": False, "desktop_plist_valid": False}},
            "r1a_desktop_login_agent_missing_or_invalid",
        ),
    ):
        with pytest.raises(attach.AttachAssertionError) as exc:
            rc8.evaluate_r1a_script_accept(**{**base_kw, **override})
        assert exc.value.reason == expected_reason


def test_evaluate_r1b_decline_and_settings_passes_and_fails_closed():
    base_kw = dict(
        ask_seen=True,
        decline_clicked=True,
        decline_click_method="ax_press",
        dialog_closed_after_decline=True,
        home_record={"offer_dismissed": True, "in_progress": None, "migrated_at": None},
        service_pids_unchanged=True,
        version_payload={"current": "3.2.15rc8", "managed_by": None},
        expected_version="3.2.15rc8",
        relaunch_ask_absent=True,
        settings_hydrated=True,
        settings_row_visible=True,
        settings_action_clicked=True,
        settings_action_click_method="ax_press",
        reopened_dialog_visible=True,
        second_decline_clicked=True,
        final_service_pids_unchanged=True,
    )
    ok = rc8.evaluate_r1b_decline_and_settings(**base_kw)
    assert ok["offer_dismissed"] is True
    assert ok["reopened_dialog_visible"] is True

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r1b_decline_and_settings(**{**base_kw, "relaunch_ask_absent": False})
    assert exc.value.reason == "r1b_ask_reappeared_after_decline"


def test_evaluate_r2_desktop_only_rejects_migration_journal_and_takeover_hits():
    rid = "b" * 64
    base_kw = dict(
        ax_trusted=True,
        ready_payload={"ready": True, "desktop_runtime_id": rid},
        expected_runtime_id=rid,
        version_payload={"managed_by": "desktop", "current": "3.2.15rc8"},
        expected_version="3.2.15rc8",
        home_web_area_nodes=40,
        home_takeover_hits=[],
        settings_state={"hydrated": True, "desktop_shell_setting_visible": True},
        settings_takeover_hits=[],
        migration_state_file_exists=False,
    )
    ok = rc8.evaluate_r2_desktop_only(**base_kw)
    assert ok["migration_journal_absent"] is True

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r2_desktop_only(**{**base_kw, "migration_state_file_exists": True})
    assert exc.value.reason == "r2_unexpected_migration_journal_created"


def test_evaluate_r3_unrecovered_fault_and_literal_recovery_passes_and_fails_closed():
    base_kw = dict(
        ask_seen=True,
        accept_clicked=True,
        rollback_incomplete_logged=True,
        unrecovered_card_do_seen=True,
        unrecovered_card_why_seen=True,
        unrecovered_retry_visible=True,
        journal_preserved_while_unrecovered=True,
        vibe_start_exit_code=0,
        retry_clicked=True,
        retry_click_method="ax_press",
        journal_recovery_rolled_back_logged=True,
        journal_cleared_after_recovery=True,
        recovered_workbench_nodes=42,
        recovered_unrecovered_card_absent=True,
        recovered_ready_unmanaged=True,
        relaunch_workbench_nodes=40,
        relaunch_unrecovered_card_absent=True,
        relaunch_settings_hydrated=True,
        relaunch_settings_row_visible=True,
        relaunch_settings_action_clicked=True,
        relaunch_settings_action_click_method="ax_press",
        relaunch_settings_reopened_dialog_visible=True,
        relaunch_settings_reopened_dialog_dismissed=True,
    )
    ok = rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw)
    assert ok["expected_state_table_card"] == "takeover_unrecovered_cli"
    assert ok["journal_cleared_after_recovery"] is True
    assert ok["relaunch_no_ask_enforced"] is True

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_unrecovered_card_absent": False})
    assert exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    with pytest.raises(attach.AttachAssertionError) as ask_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_ask_dialog_visible": True})
    assert ask_exc.value.reason == "r3_relaunch_unexpected_ask_dialog"

    with pytest.raises(attach.AttachAssertionError) as row_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_settings_row_visible": False})
    assert row_exc.value.reason == "r3_relaunch_settings_takeover_row_missing"

    with pytest.raises(attach.AttachAssertionError) as reopen_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_settings_reopened_dialog_visible": False})
    assert reopen_exc.value.reason == "r3_relaunch_settings_row_did_not_reopen_dialog"

    with pytest.raises(attach.AttachAssertionError) as dismiss_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_settings_reopened_dialog_dismissed": False})
    assert dismiss_exc.value.reason == "r3_relaunch_settings_reopened_dialog_not_dismissed"


def test_evaluate_r5_desktop_upgrade_from_prev_rejects_migration_journal():
    rid = "d" * 64
    base_kw = dict(
        prev_version="3.2.15rc7",
        prev_ready_ok=True,
        prev_migration_journal_absent=True,
        new_version="3.2.15rc8",
        new_ready_payload={"ready": True, "desktop_runtime_id": rid},
        expected_new_runtime_id=rid,
        new_version_payload={"managed_by": "desktop", "current": "3.2.15rc8"},
        home_web_area_nodes=45,
        home_takeover_hits=[],
        settings_state={"hydrated": True, "desktop_shell_setting_visible": True},
        settings_takeover_hits=[],
        new_migration_state_file_exists=False,
    )
    ok = rc8.evaluate_r5_desktop_upgrade_from_prev(**base_kw)
    assert ok["migration_journal_absent"] is True

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r5_desktop_upgrade_from_prev(**{**base_kw, "new_migration_state_file_exists": True})
    assert exc.value.reason == "r5_unexpected_migration_journal_created"


def test_evaluate_r6_lock_30s_migrating_card_checks_duration_second_line_and_auto_open():
    base_kw = dict(
        ready_503_database_migrating_seen=True,
        lock_held_seconds=31.2,
        first_line_starting_seen=True,
        second_line_migrating_seen=True,
        retry_absent_while_migrating=True,
        auto_opened_ready_ok=True,
        workbench_web_area_nodes=45,
        migrating_line_gone_after_open=True,
        migration_state_file_exists=False,
    )
    ok = rc8.evaluate_r6_lock_30s_migrating_card(**base_kw)
    assert ok["second_line_migrating_seen"] is True
    assert ok["migration_journal_absent"] is True

    with pytest.raises(attach.AttachAssertionError) as short_exc:
        rc8.evaluate_r6_lock_30s_migrating_card(**{**base_kw, "lock_held_seconds": 12.0})
    assert short_exc.value.reason == "r6_lock_held_less_than_30s"

    with pytest.raises(attach.AttachAssertionError) as line_exc:
        rc8.evaluate_r6_lock_30s_migrating_card(**{**base_kw, "second_line_migrating_seen": False})
    assert line_exc.value.reason == "r6_database_migrating_second_line_not_seen"

    md = rc8.render_rc8_proof_markdown(
        "gh-v3.2.15rc8",
        "gh-v3.2.15rc7",
        [{"id": "R6", "status": "pass", "what_a_user_gets": "Lock held 30s showed second line and auto-opened."}],
    )
    assert "Signed-DMG RC8 migration proof (gh-v3.2.15rc8, prior Desktop gh-v3.2.15rc7)" in md
    assert "| R6 | PASS |" in md


def _ax_text(label: str) -> object:
    from scripts import macos_ax_helper as ax_helper

    return ax_helper.AXNode(
        role="AXStaticText",
        subrole="",
        depth=2,
        in_web_area=True,
        dom_id="",
        identifier="",
        labels=(label,),
        frame=None,
        actions=(),
    )


def _ax_retry_button(label: str) -> object:
    from scripts import macos_ax_helper as ax_helper

    return ax_helper.AXNode(
        role="AXButton",
        subrole="",
        depth=2,
        in_web_area=True,
        dom_id="retry",
        identifier="",
        labels=(label,),
        frame=(100, 100, 80, 30),
        actions=("AXPress",),
    )


def test_r6_window_rejects_startup_only_labels_when_post_503_hold_is_blank():
    """[P1] Startup-only labels before 503 at t=75s with blank post-503 hold scans must FAIL closed."""
    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    clock = [0.0]

    def now_fn() -> float:
        return clock[0]

    def sleep_fn(dt: float) -> None:
        clock[0] += dt

    def probe_ready(timeout: float = 1.5) -> tuple[int | None, dict[str, object]]:
        if clock[0] >= 75.0:
            return 503, {"schema_version": 1, "product": "avibe", "ready": False, "code": "database_migrating"}
        return None, {}

    def walk_ax(_pid: int) -> list[object]:
        # Both labels appear ONLY during cold startup (before the first 503 at t=75s);
        # every scan inside the post-503 hold window is blank.
        if clock[0] < 75.0:
            return [_ax_text(copy["bootstrap_starting"]), _ax_text(copy["bootstrap_database_migrating"])]
        return []

    obs = rc8._observe_r6_migrating_window(
        pid=1234,
        poll_exited=lambda: None,
        copy=copy,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
        walk_ax_fn=walk_ax,
        activate_fn=lambda _pid: True,
        probe_ready_fn=probe_ready,
    )
    assert obs["ready_503_seen"] is True
    assert obs["lock_held_seconds"] >= rc8.LOCK_HOLD_SECONDS
    assert obs["first_line_seen"] is False
    assert obs["second_line_seen"] is False

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r6_lock_30s_migrating_card(
            ready_503_database_migrating_seen=obs["ready_503_seen"],
            lock_held_seconds=obs["lock_held_seconds"],
            first_line_starting_seen=obs["first_line_seen"],
            second_line_migrating_seen=obs["second_line_seen"],
            retry_absent_while_migrating=not obs["retry_seen_while_migrating"],
            auto_opened_ready_ok=True,
            workbench_web_area_nodes=40,
            migrating_line_gone_after_open=True,
            migration_state_file_exists=False,
        )
    assert exc.value.reason == "r6_starting_first_line_not_seen"

    # Positive control: cold startup takes 75s, then post-503 hold shows both lines
    # without #retry -> passes with elapsed measured from migrating_started_at.
    clock[0] = 0.0

    def walk_ax_positive(_pid: int) -> list[object]:
        if clock[0] >= 90.0:
            return [_ax_text(copy["bootstrap_starting"]), _ax_text(copy["bootstrap_database_migrating"])]
        if clock[0] >= 75.0:
            return [_ax_text(copy["bootstrap_starting"])]
        return []

    ok_obs = rc8._observe_r6_migrating_window(
        pid=1234,
        poll_exited=lambda: None,
        copy=copy,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
        walk_ax_fn=walk_ax_positive,
        activate_fn=lambda _pid: True,
        probe_ready_fn=probe_ready,
    )
    verdict = rc8.evaluate_r6_lock_30s_migrating_card(
        ready_503_database_migrating_seen=ok_obs["ready_503_seen"],
        lock_held_seconds=ok_obs["lock_held_seconds"],
        first_line_starting_seen=ok_obs["first_line_seen"],
        second_line_migrating_seen=ok_obs["second_line_seen"],
        retry_absent_while_migrating=not ok_obs["retry_seen_while_migrating"],
        auto_opened_ready_ok=True,
        workbench_web_area_nodes=40,
        migrating_line_gone_after_open=True,
        migration_state_file_exists=False,
    )
    assert verdict["failures"] == []
    assert 30.0 <= verdict["lock_held_seconds"] <= 32.0

    # Any #retry sighting during startup or hold still fails closed.
    clock[0] = 0.0

    def walk_ax_with_retry(_pid: int) -> list[object]:
        if clock[0] == 10.0:
            return [_ax_retry_button(copy["bootstrap_retry"])]
        return walk_ax_positive(1234)

    retry_obs = rc8._observe_r6_migrating_window(
        pid=1234,
        poll_exited=lambda: None,
        copy=copy,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
        walk_ax_fn=walk_ax_with_retry,
        activate_fn=lambda _pid: True,
        probe_ready_fn=probe_ready,
    )
    assert retry_obs["retry_seen_while_migrating"] is True


def test_r1a_poll_fails_closed_when_in_loop_bundled_ready_never_observed(tmp_path: Path):
    """[P2] Expiring the 180s loop without an in-loop bundled /ready must FAIL explicitly."""
    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    rid = "e" * 64
    bootstrap_log = tmp_path / "bootstrap.log"
    bootstrap_log.write_text(
        '2026-12-21T00:00:06.500Z migration.completed app="3.2.15-rc.8" runtime_id="e"\n',
        encoding="utf-8",
    )

    clock = [0.0]

    def now_fn() -> float:
        return clock[0]

    def sleep_fn(dt: float) -> None:
        clock[0] += dt

    seen_timeouts: list[float] = []

    def failing_probe(timeout: float = 1.5) -> tuple[int | None, dict[str, object]]:
        seen_timeouts.append(timeout)
        return None, {}

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8._poll_r1a_takeover_and_toast(
            pid=1234,
            poll_exited=lambda: None,
            bootstrap_log=bootstrap_log,
            skip_lines=0,
            runtime_id=rid,
            copy=copy,
            deadline_seconds=180.0,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
            walk_ax_fn=lambda _pid: [_ax_text(copy["toast_finished"])],
            activate_fn=lambda _pid: True,
            probe_ready_fn=failing_probe,
        )
    assert exc.value.reason == "r1a_poll_timeout_bundled_ready_not_observed"
    # Verify the in-loop probe timeout accommodates 0.8s responses (not shortened to 0.5s).
    assert seen_timeouts and all(t >= 1.5 for t in seen_timeouts)

    # Positive control: 0.8s /ready succeeds in-loop under timeout=1.5 + toast observed -> passes.
    clock[0] = 0.0

    def slow_ok_probe(timeout: float = 1.5) -> tuple[int | None, dict[str, object]]:
        if timeout < 0.8:
            return None, {}
        return 200, {"ready": True, "desktop_runtime_id": rid}

    _, toast_seen = rc8._poll_r1a_takeover_and_toast(
        pid=1234,
        poll_exited=lambda: None,
        bootstrap_log=bootstrap_log,
        skip_lines=0,
        runtime_id=rid,
        copy=copy,
        deadline_seconds=180.0,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
        walk_ax_fn=lambda _pid: [_ax_text(copy["toast_finished"])],
        activate_fn=lambda _pid: True,
        probe_ready_fn=slow_ok_probe,
    )
    assert toast_seen is True

    # Missing completion log at deadline also fails closed.
    empty_log = tmp_path / "empty.log"
    empty_log.write_text("", encoding="utf-8")
    clock[0] = 0.0
    with pytest.raises(attach.AttachAssertionError) as comp_exc:
        rc8._poll_r1a_takeover_and_toast(
            pid=1234,
            poll_exited=lambda: None,
            bootstrap_log=empty_log,
            skip_lines=0,
            runtime_id=rid,
            copy=copy,
            deadline_seconds=180.0,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
            walk_ax_fn=lambda _pid: [_ax_text(copy["toast_finished"])],
            activate_fn=lambda _pid: True,
            probe_ready_fn=slow_ok_probe,
        )
    assert comp_exc.value.reason == "r1a_poll_timeout_migration_completed_not_observed"


def test_r3_fault_injection_waits_for_stop_script_ok_and_fails_closed_if_missed(tmp_path: Path):
    """R3 must inject after stop_script outcome=ok and fail closed if missed or start_bundled finished."""
    # 1. Positive: stop_script outcome=ok arrives during polling -> injects regular file over attachments dir.
    log_ok = tmp_path / "bootstrap-ok.log"
    log_ok.write_text('2026-12-21T00:00:01.000Z migration.precheck app="3.2.15-rc.8" outcome="ok"\n', encoding="utf-8")
    att_ok = tmp_path / "avibe-ok" / "attachments"
    att_ok.mkdir(parents=True)
    clock = [0.0]

    def sleep_and_emit(dt: float) -> None:
        clock[0] += dt
        if clock[0] >= 0.3 and "stop_script" not in log_ok.read_text(encoding="utf-8"):
            with log_ok.open("a", encoding="utf-8") as fh:
                fh.write('2026-12-21T00:00:02.000Z migration.step app="3.2.15-rc.8" step="stop_script" outcome="ok"\n')

    rc8._wait_stop_script_and_inject_r3_fault(
        poll_exited=lambda: None,
        bootstrap_log=log_ok,
        skip_lines=0,
        fault_path=att_ok,
        deadline_seconds=5.0,
        now_fn=lambda: clock[0],
        sleep_fn=sleep_and_emit,
    )
    assert att_ok.is_file()

    # 2. Negative (timeout): stop_script ok never arrives -> fails closed r3_injection_window_missed.
    log_miss = tmp_path / "bootstrap-miss.log"
    log_miss.write_text('2026-12-21T00:00:01.000Z migration.precheck app="3.2.15-rc.8" outcome="ok"\n', encoding="utf-8")
    att_miss = tmp_path / "avibe-miss" / "attachments"
    att_miss.mkdir(parents=True)
    clock[0] = 0.0
    with pytest.raises(attach.AttachAssertionError) as miss_exc:
        rc8._wait_stop_script_and_inject_r3_fault(
            poll_exited=lambda: None,
            bootstrap_log=log_miss,
            skip_lines=0,
            fault_path=att_miss,
            deadline_seconds=1.0,
            now_fn=lambda: clock[0],
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        )
    assert miss_exc.value.reason == "r3_injection_window_missed"
    assert att_miss.is_dir()

    # 3. Negative (too late): start_bundled already logged -> fails closed r3_injection_window_missed.
    log_late = tmp_path / "bootstrap-late.log"
    log_late.write_text(
        '2026-12-21T00:00:02.000Z migration.step app="3.2.15-rc.8" step="stop_script" outcome="ok"\n'
        '2026-12-21T00:00:05.000Z migration.step app="3.2.15-rc.8" step="start_bundled" outcome="ok"\n',
        encoding="utf-8",
    )
    att_late = tmp_path / "avibe-late" / "attachments"
    att_late.mkdir(parents=True)
    clock[0] = 0.0
    with pytest.raises(attach.AttachAssertionError) as late_exc:
        rc8._wait_stop_script_and_inject_r3_fault(
            poll_exited=lambda: None,
            bootstrap_log=log_late,
            skip_lines=0,
            fault_path=att_late,
            deadline_seconds=5.0,
            now_fn=lambda: clock[0],
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        )
    assert late_exc.value.reason == "r3_injection_window_missed"
    assert att_late.is_dir()


def test_r3_relaunch_predicate_and_observer_strict_negative_and_positive(monkeypatch: pytest.MonkeyPatch):
    """R3 relaunch allows direct Workbench (>=25) OR Ask-over-Workbench dismissed to >=25,
    while failing closed on unrecovered card in any walked tree (including click verify_after),
    blank tree, or failed Ask dismissal."""
    from scripts import macos_ax_helper as ax_helper

    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    base_kw = dict(
        ask_seen=True,
        accept_clicked=True,
        rollback_incomplete_logged=True,
        unrecovered_card_do_seen=True,
        unrecovered_card_why_seen=True,
        unrecovered_retry_visible=True,
        journal_preserved_while_unrecovered=True,
        vibe_start_exit_code=0,
        retry_clicked=True,
        retry_click_method="ax_press",
        journal_recovery_rolled_back_logged=True,
        journal_cleared_after_recovery=True,
        recovered_workbench_nodes=58,
        recovered_unrecovered_card_absent=True,
        recovered_ready_unmanaged=True,
        enforce_no_relaunch_ask=False,
    )

    workbench_nodes = [_ax_text(f"item-{i}") for i in range(rc8.MIN_WORKBENCH_WEB_NODES + 5)]
    ask_nodes = [
        _ax_text(copy["dialog_title"]),
        _ax_text(copy["dialog_accept"]),
        _ax_text(copy["dialog_decline"]),
    ] + [_ax_text(f"ask-{i}") for i in range(15)]
    blank_nodes = [_ax_text(f"blank-{i}") for i in range(5)]
    unrecovered_nodes = [_ax_text(copy["unrecovered_cli_do"]), _ax_text(copy["unrecovered_cli_why"])]

    def run_obs(
        walks: list[list[object]],
        *,
        click_ok: bool = True,
        verify_walk: list[object] | None = None,
    ) -> dict[str, object]:
        clock = [0.0]
        idx = [0]

        def walk_ax(_pid: int) -> list[object]:
            cur = walks[min(idx[0], len(walks) - 1)]
            idx[0] += 1
            return cur

        def fake_click(_pid: int, **kwargs: object) -> dict[str, object]:
            verify_after = kwargs.get("verify_after")
            if click_ok and callable(verify_after):
                verify_after(verify_walk if verify_walk is not None else workbench_nodes)
            return {"clicked": click_ok, "method": "ax_press" if click_ok else "none"}

        monkeypatch.setattr(rc8.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(rc8.time, "sleep", lambda dt: clock.__setitem__(0, clock[0] + dt))
        monkeypatch.setattr(ax_helper, "activate_app", lambda _pid: True)
        monkeypatch.setattr(ax_helper, "walk_app_ax_tree", walk_ax)
        monkeypatch.setattr(ax_helper, "click_matching_element", fake_click)

        return rc8._observe_r3_relaunch(
            pid=1234,
            copy=copy,
            enforce_no_relaunch_ask=False,
            timeout=5.0,
            settle_seconds=1.0,
        )

    # Positive 1 (legacy rc8 compatibility mode): Ask modal appears over live Workbench
    # after settle (18 nodes); dismissing via "Not now" reveals >= 25 Workbench nodes.
    obs_ask_ok = run_obs([workbench_nodes, ask_nodes, workbench_nodes], click_ok=True)
    verdict_ask_ok = rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_ask_ok)
    assert verdict_ask_ok["relaunch_workbench_nodes"] == 18
    assert verdict_ask_ok["relaunch_ask_dialog_visible"] is True
    assert verdict_ask_ok["relaunch_ask_dismissed"] is True
    assert verdict_ask_ok["relaunch_post_dismiss_workbench_nodes"] >= rc8.MIN_WORKBENCH_WEB_NODES
    assert verdict_ask_ok["relaunch_unrecovered_card_absent"] is True

    # Negative 1: unrecovered card appears on an earlier walked tree (even if later tree is Workbench).
    obs_unrec = run_obs([unrecovered_nodes, workbench_nodes, workbench_nodes], click_ok=True)
    assert obs_unrec["relaunch_unrecovered_card_absent"] is False
    with pytest.raises(attach.AttachAssertionError) as unrec_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_unrec)
    assert unrec_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 2: neither Workbench (>=25) nor Ask modal present.
    obs_neither = run_obs([blank_nodes], click_ok=True)
    assert obs_neither["relaunch_ask_dialog_visible"] is False
    with pytest.raises(attach.AttachAssertionError) as neither_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_neither)
    assert neither_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 3a: Ask modal present, dismissing it reveals no Workbench (<25 nodes).
    obs_no_wb = run_obs([workbench_nodes, ask_nodes, blank_nodes], click_ok=True)
    assert obs_no_wb["relaunch_ask_dialog_visible"] is True
    assert obs_no_wb["relaunch_ask_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as no_wb_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_no_wb)
    assert no_wb_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 3b: Ask modal present, but "Not now" click fails.
    obs_click_fail = run_obs([workbench_nodes, ask_nodes, workbench_nodes], click_ok=False)
    assert obs_click_fail["relaunch_ask_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as click_fail_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_click_fail)
    assert click_fail_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 3c [P1]: Ask modal padded to >=25 web-area nodes (18 + 7 = 25) with failed click
    # must still route through dismissal and FAIL (cannot pass as direct Workbench).
    padded_ask_nodes = ask_nodes + [_ax_text(f"pad-{i}") for i in range(rc8.MIN_WORKBENCH_WEB_NODES - len(ask_nodes))]
    assert len(padded_ask_nodes) == rc8.MIN_WORKBENCH_WEB_NODES
    obs_padded_fail = run_obs([workbench_nodes, padded_ask_nodes], click_ok=False)
    assert obs_padded_fail["relaunch_workbench_nodes"] == rc8.MIN_WORKBENCH_WEB_NODES
    assert obs_padded_fail["relaunch_ask_dialog_visible"] is True
    assert obs_padded_fail["relaunch_ask_dismissed"] is False
    assert obs_padded_fail["relaunch_post_dismiss_workbench_nodes"] == 0
    with pytest.raises(attach.AttachAssertionError) as padded_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_padded_fail)
    assert padded_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 3d [P2]: post-click tree drops dialog title but retains both Ask buttons +
    # 23 other web-area nodes (=25) -> verify_after and post-click check must both reject it.
    partial_ask_nodes = [
        _ax_text(copy["dialog_accept"]),
        _ax_text(copy["dialog_decline"]),
    ] + [_ax_text(f"other-{i}") for i in range(rc8.MIN_WORKBENCH_WEB_NODES - 2)]
    assert len(partial_ask_nodes) == rc8.MIN_WORKBENCH_WEB_NODES
    verify_results: list[bool] = []
    clock_p2 = [0.0]
    walks_p2 = [workbench_nodes, ask_nodes, partial_ask_nodes]
    idx_p2 = [0]

    def _walk_p2(_pid: int) -> list[object]:
        cur = walks_p2[min(idx_p2[0], len(walks_p2) - 1)]
        idx_p2[0] += 1
        return cur

    def _click_p2(_pid: int, **kwargs: object) -> dict[str, object]:
        verify_after = kwargs.get("verify_after")
        assert callable(verify_after)
        verify_results.append(bool(verify_after(partial_ask_nodes)))
        # Even if the click helper reported clicked=True, the post-click walk must still reject.
        return {"clicked": True, "method": "ax_press"}

    monkeypatch.setattr(rc8.time, "monotonic", lambda: clock_p2[0])
    monkeypatch.setattr(rc8.time, "sleep", lambda dt: clock_p2.__setitem__(0, clock_p2[0] + dt))
    monkeypatch.setattr(ax_helper, "activate_app", lambda _pid: True)
    monkeypatch.setattr(ax_helper, "walk_app_ax_tree", _walk_p2)
    monkeypatch.setattr(ax_helper, "click_matching_element", _click_p2)

    obs_partial_ask = rc8._observe_r3_relaunch(
        pid=1234, copy=copy, enforce_no_relaunch_ask=False, timeout=5.0, settle_seconds=1.0
    )
    assert verify_results == [False]
    assert obs_partial_ask["relaunch_ask_dialog_visible"] is True
    assert obs_partial_ask["relaunch_ask_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as partial_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_partial_ask)
    assert partial_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 3e: partial Ask evidence (title missing, both buttons retained, 25 nodes)
    # at SETTLE must be treated as Ask (cannot pass as direct Workbench) and FAIL if undismissed.
    obs_partial_settle = run_obs([workbench_nodes, partial_ask_nodes], click_ok=False)
    assert obs_partial_settle["relaunch_workbench_nodes"] == rc8.MIN_WORKBENCH_WEB_NODES
    assert obs_partial_settle["relaunch_ask_dialog_visible"] is True
    assert obs_partial_settle["relaunch_ask_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as partial_settle_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_partial_settle)
    assert partial_settle_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 4a: unrecovered card appears during click_matching_element's verify_after walk
    # even though subsequent observer walk returns Workbench -> fails closed.
    obs_unrec_verify = run_obs(
        [workbench_nodes, ask_nodes, workbench_nodes],
        click_ok=True,
        verify_walk=unrecovered_nodes,
    )
    assert obs_unrec_verify["relaunch_unrecovered_card_absent"] is False
    with pytest.raises(attach.AttachAssertionError) as unrec_verify_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_unrec_verify)
    assert unrec_verify_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 4b: unrecovered card appears after dismissing Ask modal -> fails closed.
    obs_unrec_after = run_obs([workbench_nodes, ask_nodes, unrecovered_nodes + workbench_nodes], click_ok=True)
    assert obs_unrec_after["relaunch_unrecovered_card_absent"] is False
    with pytest.raises(attach.AttachAssertionError) as unrec_after_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_unrec_after)
    assert unrec_after_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 4c: real click_matching_element encounters the unrecovered card on its
    # initial target-discovery walk, then Ask on its lazy retry, then Workbench -> fails closed.
    decline_btn = ax_helper.AXNode(
        role="AXButton",
        subrole="",
        depth=2,
        in_web_area=True,
        dom_id="",
        identifier="",
        labels=(copy["dialog_decline"],),
        frame=(100, 100, 80, 30),
        actions=("AXPress",),
    )
    clock_real = [0.0]
    walk_seq = [workbench_nodes, ask_nodes, workbench_nodes]
    walk_idx = [0]
    discovery_seq = [
        [(n, i + 1) for i, n in enumerate(unrecovered_nodes)],
        [(n, i + 100) for i, n in enumerate(ask_nodes + [decline_btn])],
    ]
    disc_idx = [0]

    class _StubAx:
        def AXUIElementCreateApplication(self, _pid: int) -> int:
            return 999

    class _StubCf:
        def CFRelease(self, _ref: int) -> None:
            return None

    class _StubRt:
        ax = _StubAx()
        cf = _StubCf()

        def walk_with_refs(self, _app_el: int) -> list[tuple[object, int]]:
            cur = discovery_seq[min(disc_idx[0], len(discovery_seq) - 1)]
            disc_idx[0] += 1
            return cur

        def perform_action(self, _ref: int, _action: str) -> int:
            return 0

        def cgevent_click(self, _x: float, _y: float) -> None:
            return None

    def _walk_real(_pid: int) -> list[object]:
        cur = walk_seq[min(walk_idx[0], len(walk_seq) - 1)]
        walk_idx[0] += 1
        return cur

    monkeypatch.undo()
    monkeypatch.setattr(rc8.time, "monotonic", lambda: clock_real[0])
    monkeypatch.setattr(rc8.time, "sleep", lambda dt: clock_real.__setitem__(0, clock_real[0] + dt))
    monkeypatch.setattr(ax_helper.time, "sleep", lambda dt: clock_real.__setitem__(0, clock_real[0] + dt))
    monkeypatch.setattr(ax_helper, "is_ax_trusted", lambda: True)
    monkeypatch.setattr(ax_helper, "activate_app", lambda _pid: True)
    monkeypatch.setattr(ax_helper, "walk_app_ax_tree", _walk_real)
    monkeypatch.setattr(ax_helper, "_rt", lambda: _StubRt())

    obs_disc_unrec = rc8._observe_r3_relaunch(
        pid=1234, copy=copy, enforce_no_relaunch_ask=False, timeout=5.0, settle_seconds=1.0
    )
    assert obs_disc_unrec["relaunch_unrecovered_card_absent"] is False
    with pytest.raises(attach.AttachAssertionError) as disc_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_disc_unrec)
    assert disc_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"


def test_r3_rc9_strict_relaunch_forbids_ask_and_requires_settings_row_reopen(monkeypatch: pytest.MonkeyPatch):
    """Product ruling for rc9+: after recovery, relaunch must show NO Ask dialog,
    Settings > General must offer the take-over row, and clicking it must open Ask.
    Legacy gh-v3.2.15rc8 retains the pre-fix compatibility gate."""
    from scripts import macos_ax_helper as ax_helper

    assert rc8._r3_enforces_no_relaunch_ask("gh-v3.2.15rc8") is False
    assert rc8._r3_enforces_no_relaunch_ask("v3.2.15rc8") is False
    assert rc8._r3_enforces_no_relaunch_ask(" gh-v3.2.15rc8") is True
    assert rc8._r3_enforces_no_relaunch_ask("v3.2.15rc8\n") is True
    assert rc8._r3_enforces_no_relaunch_ask("gh-v3.2.15rc9") is True
    assert rc8._r3_enforces_no_relaunch_ask("gh-v3.2.15") is True
    assert rc8._r3_enforces_no_relaunch_ask("v3.2.16") is True

    copy = rc8.load_rc8_i18n_contract(rc8.REPO_ROOT)
    base_kw = dict(
        ask_seen=True,
        accept_clicked=True,
        rollback_incomplete_logged=True,
        unrecovered_card_do_seen=True,
        unrecovered_card_why_seen=True,
        unrecovered_retry_visible=True,
        journal_preserved_while_unrecovered=True,
        vibe_start_exit_code=0,
        retry_clicked=True,
        retry_click_method="ax_press",
        journal_recovery_rolled_back_logged=True,
        journal_cleared_after_recovery=True,
        recovered_workbench_nodes=58,
        recovered_unrecovered_card_absent=True,
        recovered_ready_unmanaged=True,
    )

    workbench_nodes = [_ax_text(f"wb-{i}") for i in range(rc8.MIN_WORKBENCH_WEB_NODES + 5)]
    ask_nodes = [
        _ax_text(copy["dialog_title"]),
        _ax_text(copy["dialog_accept"]),
        _ax_text(copy["dialog_decline"]),
    ] + [_ax_text(f"ask-{i}") for i in range(15)]
    settings_hydrated_base = [
        _ax_text(copy["settings_general_language"]),
        _ax_text(copy["settings_general_appearance"]),
        _ax_text(copy["settings_general_autosaved"]),
    ]
    settings_with_row = settings_hydrated_base + [
        _ax_text(copy["settings_title"]),
        _ax_text(copy["settings_action"]),
    ]
    unrecovered_nodes = [_ax_text(copy["unrecovered_cli_do"]), _ax_text(copy["unrecovered_cli_why"])]

    def run_strict(
        relaunch_walks: list[list[object]],
        *,
        settings_nodes: list[object] = settings_with_row,
        reopen_nodes: list[object] = ask_nodes,
        settings_click_ok: bool = True,
        close_click_ok: bool = True,
        post_close_nodes: list[object] | None = None,
    ) -> dict[str, object]:
        clock = [0.0]
        state = {"phase": "relaunch", "r_idx": 0, "step": "settings"}
        cgevent_flags: list[bool] = []

        def walk_ax(_pid: int) -> list[object]:
            if state["phase"] == "relaunch":
                cur = relaunch_walks[min(state["r_idx"], len(relaunch_walks) - 1)]
                state["r_idx"] += 1
                return cur
            if state["step"] == "reopened":
                return reopen_nodes
            if state["step"] == "closed":
                return post_close_nodes if post_close_nodes is not None else settings_with_row
            return settings_nodes

        def fake_cmd_comma() -> None:
            state["phase"] = "settings"

        def fake_click(_pid: int, **kwargs: object) -> dict[str, object]:
            on_walk = kwargs.get("on_walk")
            verify_after = kwargs.get("verify_after")
            subs = kwargs.get("label_substrings") or ()
            if copy["settings_action"].lower() in subs or copy["dialog_decline"].lower() in subs:
                cgevent_flags.append(bool(kwargs.get("allow_cgevent_fallback", True)))
            if copy["settings_action"].lower() in subs:
                if callable(on_walk):
                    on_walk(settings_nodes)
                state["step"] = "reopened"
                if settings_click_ok and callable(verify_after):
                    verify_after(reopen_nodes)
                return {"clicked": settings_click_ok, "method": "ax_press" if settings_click_ok else "none"}
            if copy["dialog_decline"].lower() in subs:
                state["step"] = "closed"
                after_nodes = post_close_nodes if post_close_nodes is not None else settings_with_row
                if close_click_ok and callable(verify_after):
                    verify_after(after_nodes)
                return {"clicked": close_click_ok, "method": "ax_press" if close_click_ok else "none"}
            if callable(on_walk):
                on_walk(settings_nodes)
            return {"clicked": False, "method": "none"}

        monkeypatch.setattr(rc8.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(rc8.time, "sleep", lambda dt: clock.__setitem__(0, clock[0] + dt))
        monkeypatch.setattr(rc8, "_send_cmd_comma", fake_cmd_comma)
        monkeypatch.setattr(ax_helper, "activate_app", lambda _pid: True)
        monkeypatch.setattr(ax_helper, "walk_app_ax_tree", walk_ax)
        monkeypatch.setattr(ax_helper, "click_matching_element", fake_click)

        obs = rc8._observe_r3_relaunch(pid=1234, copy=copy, enforce_no_relaunch_ask=True, timeout=5.0, settle_seconds=3.0)
        assert all(flag is False for flag in cgevent_flags), cgevent_flags
        return obs

    # Positive: clean relaunch (no Ask) -> Settings > General offers row -> clicking row opens Ask.
    obs_ok = run_strict([workbench_nodes])
    verdict_ok = rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_ok, enforce_no_relaunch_ask=True)
    assert verdict_ok["relaunch_no_ask_enforced"] is True
    assert verdict_ok["relaunch_ask_dialog_visible"] is False
    assert verdict_ok["relaunch_settings_row_visible"] is True
    assert verdict_ok["relaunch_settings_action_clicked"] is True
    assert verdict_ok["relaunch_settings_reopened_dialog_visible"] is True
    assert verdict_ok["relaunch_settings_reopened_dialog_dismissed"] is True

    # Negative 1: Ask appears on relaunch (even briefly mid-settle) -> FAIL r3_relaunch_unexpected_ask_dialog.
    obs_flash_ask = run_strict([workbench_nodes, ask_nodes, workbench_nodes, workbench_nodes])
    assert obs_flash_ask["relaunch_ask_dialog_visible"] is True
    with pytest.raises(attach.AttachAssertionError) as flash_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_flash_ask, enforce_no_relaunch_ask=True)
    assert flash_exc.value.reason == "r3_relaunch_unexpected_ask_dialog"

    # Negative 2: No Ask on relaunch, but Settings > General lacks the take-over row -> FAIL.
    obs_no_row = run_strict([workbench_nodes], settings_nodes=settings_hydrated_base)
    assert obs_no_row["relaunch_settings_row_visible"] is False
    with pytest.raises(attach.AttachAssertionError) as no_row_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_no_row, enforce_no_relaunch_ask=True)
    assert no_row_exc.value.reason == "r3_relaunch_settings_takeover_row_missing"

    # Negative 3: Settings row present, but clicking it fails to open the full Ask dialog -> FAIL.
    obs_bad_reopen = run_strict([workbench_nodes], reopen_nodes=settings_with_row, settings_click_ok=True)
    assert obs_bad_reopen["relaunch_settings_reopened_dialog_visible"] is False
    with pytest.raises(attach.AttachAssertionError) as bad_reopen_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_bad_reopen, enforce_no_relaunch_ask=True)
    assert bad_reopen_exc.value.reason == "r3_relaunch_settings_row_did_not_reopen_dialog"

    # Negative 4: unrecovered card appears during Settings opening -> FAIL closed.
    obs_unrec_settings = run_strict([workbench_nodes], settings_nodes=settings_with_row + unrecovered_nodes)
    assert obs_unrec_settings["relaunch_unrecovered_card_absent"] is False
    with pytest.raises(attach.AttachAssertionError) as unrec_set_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_unrec_settings, enforce_no_relaunch_ask=True)
    assert unrec_set_exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"

    # Negative 5a: reopened Ask fails to dismiss ("Not now" click fails) -> FAIL closed.
    obs_close_fail = run_strict([workbench_nodes], close_click_ok=False)
    assert obs_close_fail["relaunch_settings_reopened_dialog_visible"] is True
    assert obs_close_fail["relaunch_settings_reopened_dialog_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as close_fail_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_close_fail, enforce_no_relaunch_ask=True)
    assert close_fail_exc.value.reason == "r3_relaunch_settings_reopened_dialog_not_dismissed"

    # Negative 5b: "Not now" click reports true, but post-dismiss tree still retains Ask evidence -> FAIL closed.
    obs_close_sticky = run_strict([workbench_nodes], close_click_ok=True, post_close_nodes=ask_nodes)
    assert obs_close_sticky["relaunch_settings_reopened_dialog_dismissed"] is False
    with pytest.raises(attach.AttachAssertionError) as close_sticky_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_close_sticky, enforce_no_relaunch_ask=True)
    assert close_sticky_exc.value.reason == "r3_relaunch_settings_reopened_dialog_not_dismissed"

    # Negative 6 [L3]: spontaneous Ask dialog appears during Settings navigation (before row click)
    # -> fails accurately as r3_relaunch_unexpected_ask_dialog (not settings_takeover_row_missing).
    obs_late_ask_in_settings = run_strict([workbench_nodes], settings_nodes=ask_nodes)
    assert obs_late_ask_in_settings["relaunch_ask_dialog_visible"] is True
    with pytest.raises(attach.AttachAssertionError) as late_ask_exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw, **obs_late_ask_in_settings, enforce_no_relaunch_ask=True)
    assert late_ask_exc.value.reason == "r3_relaunch_unexpected_ask_dialog"


def _r7_file(sha: str | None = "c", *, inode: int = 11, size: int = 120):
    entry = {"present": True, "inode": inode, "size": size}
    if sha is not None:
        entry["sha256"] = sha * 64
    return entry


R7_CONFIG_INVENTORY = {"config.json": "f:120"}
R7_STATE_INVENTORY = {
    "r7-uninstall-sentinel.bin": "f:64",
    "vibe.sqlite": "f:4096",
    "vibe.sqlite-wal": "f:512",
    "sessions": "d",
    "sessions/a.json": "f:300",
}


def _r7_state(**changes):
    state = dict(R7_STATE_INVENTORY)
    for path, kind in changes.items():
        if kind is None:
            state.pop(path, None)
        else:
            state[path] = kind
    return {"config": dict(R7_CONFIG_INVENTORY), "state": state}


def _r7_snapshot(**overrides):
    snap = {
        "trampoline_sha256": "b" * 64,
        "trampoline_marked": True,
        "trampoline_executable": True,
        "service_pid": 4101,
        "ui_pid": 4102,
        "service_lstart": "Mon Dec 21 21:00:00 2026",
        "ui_lstart": "Mon Dec 21 21:00:01 2026",
        "service_alive": True,
        "ui_alive": True,
        "home_is_dir": True,
        "home_entries": ["config", "logs", "runtime", "state"],
        "protected_inventory": {
            "config": dict(R7_CONFIG_INVENTORY),
            "state": dict(R7_STATE_INVENTORY),
        },
        "config": _r7_file("c", inode=11),
        "sentinel": _r7_file("e", inode=12, size=64),
        "database": _r7_file(None, inode=13, size=4096),
        "generations_present": True,
        "generations_digest": "9" * 64,
        "generations_entries": 40,
        "generations_launchers": 1,
        "ready_ok": True,
        "ready_runtime_id": "a" * 64,
    }
    snap.update(overrides)
    return snap


RID = "a" * 64
PURGE_RUN = {
    "exit_code": 1,
    "last_line_is_quit_desktop": True,
    "last_line_is_stop_them": False,
    "refusal_header_seen": True,
    "kept_running_line_seen": False,
    "listed_process_count": 3,
}
PLAIN_RUN = {
    "exit_code": 0,
    "last_line_is_quit_desktop": False,
    "last_line_is_stop_them": False,
    "refusal_header_seen": False,
    "kept_running_line_seen": True,
    "listed_process_count": 0,
}


def _after_plain(**overrides):
    return _r7_snapshot(
        **{
            "generations_present": False,
            "generations_digest": "",
            "generations_entries": 0,
            "generations_launchers": 0,
            **overrides,
        }
    )


def test_r7_phases_pass_on_a_clean_take_over():
    before = _r7_snapshot()
    assert rc8.evaluate_r7_preflight(isolation_failures=[], before=before, expected_runtime_id=RID) == []
    assert (
        rc8.evaluate_r7_purge(before=before, purge_run=PURGE_RUN, after_purge=_r7_snapshot(), expected_runtime_id=RID)
        == []
    )
    assert (
        rc8.evaluate_r7_plain(before=before, plain_run=PLAIN_RUN, after_plain=_after_plain(), expected_runtime_id=RID)
        == []
    )


@pytest.mark.parametrize(
    "isolation, change, reason",
    [
        (["r7_isolation_external_vibe"], {}, "r7_isolation_external_vibe"),
        (["something else"], {}, "r7_isolation_unrecognised"),
        ([], {"trampoline_executable": False}, "r7_precondition_not_desktop_managed"),
        ([], {"trampoline_marked": "yes"}, "r7_precondition_not_desktop_managed"),
        ([], {"generations_digest": None}, "r7_precondition_generations_not_installed"),
        ([], {"generations_present": False}, "r7_precondition_generations_not_installed"),
        # An empty generation root has nothing installed to remove.
        ([], {"generations_entries": 0, "generations_launchers": 0}, "r7_precondition_generations_not_installed"),
        ([], {"generations_launchers": 0}, "r7_precondition_generations_not_installed"),
        ([], {"service_lstart": ""}, "r7_precondition_service_identity_incomplete"),
        ([], {"ui_lstart": None}, "r7_precondition_service_identity_incomplete"),
        ([], {"service_pid": 0}, "r7_precondition_service_identity_incomplete"),
        ([], {"database": {"present": False}}, "r7_precondition_not_desktop_managed"),
        ([], {"protected_inventory": {"config": None, "state": {}}}, "r7_precondition_not_desktop_managed"),
        ([], {"sentinel": {"present": False}}, "r7_precondition_not_desktop_managed"),
        ([], {"ready_ok": False}, "r7_precondition_not_desktop_managed"),
        ([], {"ready_runtime_id": "d" * 64}, "r7_precondition_not_desktop_managed"),
        ([], {"service_alive": False}, "r7_precondition_not_desktop_managed"),
    ],
)
def test_r7_preflight_fails_closed(isolation, change, reason):
    failures = rc8.evaluate_r7_preflight(
        isolation_failures=isolation, before=_r7_snapshot(**change), expected_runtime_id=RID
    )
    assert reason in failures


@pytest.mark.parametrize(
    "run_change, after_change, reason",
    [
        ({"exit_code": 0}, {}, "r7_purge_not_refused"),
        ({"exit_code": None}, {}, "r7_purge_not_refused"),
        ({"exit_code": True}, {}, "r7_purge_not_refused"),
        ({"refusal_header_seen": "yes"}, {}, "r7_purge_refusal_header_missing"),
        ({"listed_process_count": 0}, {}, "r7_purge_no_process_listed"),
        ({"last_line_is_quit_desktop": False, "last_line_is_stop_them": True}, {}, "r7_purge_last_line_wrong"),
        ({"last_line_is_stop_them": None}, {}, "r7_purge_last_line_wrong"),
        ({}, {"home_entries": ["config", "runtime"]}, "r7_purge_deleted_data"),
        ({}, {"home_is_dir": False}, "r7_purge_deleted_data"),
        ({}, {"protected_inventory": {"config": {}, "state": {}}}, "r7_purge_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"sessions/a.json": None})}, "r7_purge_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"sessions/a.json": "f:0"})}, "r7_purge_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"sessions/a.json": "d"})}, "r7_purge_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"vibe.sqlite": "d"})}, "r7_purge_deleted_data"),
        ({}, {"config": _r7_file("f", inode=11)}, "r7_purge_deleted_data"),
        ({}, {"config": _r7_file("c", inode=99)}, "r7_purge_deleted_data"),
        ({}, {"sentinel": {"present": False}}, "r7_purge_deleted_data"),
        ({}, {"database": _r7_file(None, inode=13, size=0)}, "r7_purge_deleted_data"),
        ({}, {"database": _r7_file(None, inode=77, size=4096)}, "r7_purge_deleted_data"),
        ({}, {"generations_present": False}, "r7_purge_changed_generations"),
        ({}, {"generations_digest": "8" * 64}, "r7_purge_changed_generations"),
        ({}, {"generations_digest": None}, "r7_purge_changed_generations"),
        ({}, {"trampoline_sha256": "c" * 64}, "r7_purge_trampoline_changed"),
        ({}, {"trampoline_executable": False}, "r7_purge_trampoline_changed"),
        ({}, {"service_pid": 4999}, "r7_purge_service_disturbed"),
        ({}, {"ui_alive": False}, "r7_purge_service_disturbed"),
        ({}, {"ready_runtime_id": None}, "r7_purge_runtime_not_serving"),
        ({}, {"ready_ok": None}, "r7_purge_runtime_not_serving"),
    ],
)
def test_r7_purge_phase_fails_closed(run_change, after_change, reason):
    failures = rc8.evaluate_r7_purge(
        before=_r7_snapshot(),
        purge_run={**PURGE_RUN, **run_change},
        after_purge=_r7_snapshot(**after_change),
        expected_runtime_id=RID,
    )
    assert reason in failures


@pytest.mark.parametrize(
    "run_change, after_change, reason",
    [
        ({"exit_code": 1}, {}, "r7_uninstall_failed"),
        ({"exit_code": None}, {}, "r7_uninstall_failed"),
        ({"refusal_header_seen": True}, {}, "r7_uninstall_refused"),
        ({"kept_running_line_seen": None}, {}, "r7_uninstall_kept_running_line_missing"),
        ({}, {"generations_present": True}, "r7_uninstall_generations_kept"),
        ({}, {"generations_digest": None}, "r7_uninstall_generations_kept"),
        ({}, {"home_entries": []}, "r7_uninstall_deleted_data"),
        ({}, {"sentinel": _r7_file("f", inode=12, size=64)}, "r7_uninstall_deleted_data"),
        ({}, {"database": {"present": False}}, "r7_uninstall_deleted_data"),
        ({}, {"protected_inventory": None}, "r7_uninstall_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"sessions/a.json": "f:0"})}, "r7_uninstall_deleted_data"),
        ({}, {"protected_inventory": _r7_state(**{"sessions/a.json": "l"})}, "r7_uninstall_deleted_data"),
        ({}, {"trampoline_marked": False}, "r7_uninstall_trampoline_changed"),
        ({}, {"trampoline_executable": False}, "r7_uninstall_trampoline_changed"),
        ({}, {"service_lstart": "Mon Dec 21 21:05:00 2026"}, "r7_uninstall_service_disturbed"),
        ({}, {"service_alive": False}, "r7_uninstall_service_disturbed"),
        ({}, {"ready_runtime_id": "d" * 64}, "r7_uninstall_runtime_not_serving"),
        ({}, {"ready_ok": False}, "r7_uninstall_runtime_not_serving"),
    ],
)
def test_r7_plain_phase_fails_closed(run_change, after_change, reason):
    failures = rc8.evaluate_r7_plain(
        before=_r7_snapshot(),
        plain_run={**PLAIN_RUN, **run_change},
        after_plain=_after_plain(**after_change),
        expected_runtime_id=RID,
    )
    assert reason in failures


def test_r7_phases_fail_closed_on_empty_facts():
    assert "r7_precondition_not_desktop_managed" in rc8.evaluate_r7_preflight(
        isolation_failures=[], before={}, expected_runtime_id=""
    )
    assert len(rc8.evaluate_r7_purge(before={}, purge_run={}, after_purge={}, expected_runtime_id="")) == 9
    assert len(rc8.evaluate_r7_plain(before={}, plain_run={}, after_plain={}, expected_runtime_id="")) == 8


def test_r7_tolerates_a_live_service_rotating_its_transient_files():
    rotated = _r7_state(**{"vibe.sqlite": "f:8192", "vibe.sqlite-wal": None, "vibe.sqlite-shm": "f:32768"})
    rotated["state"]["sessions/b.json"] = "f:10"
    after = _after_plain(protected_inventory=rotated, database=_r7_file(None, inode=13, size=8192))
    assert (
        rc8.evaluate_r7_plain(before=_r7_snapshot(), plain_run=PLAIN_RUN, after_plain=after, expected_runtime_id=RID)
        == []
    )


def test_r7_allows_live_file_size_change_and_rejects_deleted_or_truncated_file():
    # Live file under state/ that stays a non-empty file may grow or shrink; config and sentinel stay byte-identical.
    before = _r7_snapshot()
    grown = _r7_snapshot(protected_inventory=_r7_state(**{"sessions/a.json": "f:512"}))
    shrunk = _r7_snapshot(protected_inventory=_r7_state(**{"sessions/a.json": "f:120"}))
    assert rc8.evaluate_r7_purge(before=before, purge_run=PURGE_RUN, after_purge=grown, expected_runtime_id=RID) == []
    assert rc8.evaluate_r7_purge(before=before, purge_run=PURGE_RUN, after_purge=shrunk, expected_runtime_id=RID) == []

    # An empty file before may stay empty or grow.
    empty_before = _r7_snapshot(protected_inventory=_r7_state(**{"empty.marker": "f:0"}))
    empty_still = _r7_snapshot(protected_inventory=_r7_state(**{"empty.marker": "f:0"}))
    empty_grown = _r7_snapshot(protected_inventory=_r7_state(**{"empty.marker": "f:18"}))
    assert (
        rc8.evaluate_r7_purge(before=empty_before, purge_run=PURGE_RUN, after_purge=empty_still, expected_runtime_id=RID)
        == []
    )
    assert (
        rc8.evaluate_r7_purge(before=empty_before, purge_run=PURGE_RUN, after_purge=empty_grown, expected_runtime_id=RID)
        == []
    )

    # Counter-check 1: a deleted file must fail and be named as missing.
    deleted = _r7_snapshot(protected_inventory=_r7_state(**{"sessions/a.json": None}))
    assert "r7_purge_deleted_data" in rc8.evaluate_r7_purge(
        before=before, purge_run=PURGE_RUN, after_purge=deleted, expected_runtime_id=RID
    )
    deleted_detail = rc8._r7_details("purge", ["r7_purge_deleted_data"], before=before, after_purge=deleted, purge=PURGE_RUN)
    assert deleted_detail["protected_paths"]["purge"]["paths"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": None,
    }
    assert deleted_detail["protected_paths"]["purge"]["changed"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": None,
        "outcome": "missing",
    }

    # Counter-check 2: a non-empty file truncated to 0 bytes must fail and be named as truncated_to_zero.
    truncated = _r7_snapshot(protected_inventory=_r7_state(**{"sessions/a.json": "f:0"}))
    assert "r7_purge_deleted_data" in rc8.evaluate_r7_purge(
        before=before, purge_run=PURGE_RUN, after_purge=truncated, expected_runtime_id=RID
    )
    trunc_detail = rc8._r7_details("purge", ["r7_purge_deleted_data"], before=before, after_purge=truncated, purge=PURGE_RUN)
    assert trunc_detail["protected_paths"]["purge"]["paths"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": "f:0",
    }
    assert trunc_detail["protected_paths"]["purge"]["changed"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": "f:0",
        "outcome": "truncated_to_zero",
    }

    # On a pass, every protected path still reports before/after kind+size, and changed sizes are recorded.
    pass_after_plain = _after_plain(protected_inventory=_r7_state(**{"sessions/a.json": "f:640"}))
    pass_detail = rc8._r7_details(
        "plain",
        [],
        before=before,
        after_purge=grown,
        after_plain=pass_after_plain,
        purge=PURGE_RUN,
        plain=PLAIN_RUN,
    )
    assert pass_detail["protected_paths"]["purge"]["paths"]["config/config.json"] == {
        "before": "f:120",
        "after": "f:120",
    }
    assert pass_detail["protected_paths"]["purge"]["changed"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": "f:512",
        "outcome": "size_changed",
    }
    assert pass_detail["protected_paths"]["plain"]["changed"]["state/sessions/a.json"] == {
        "before": "f:300",
        "after": "f:640",
        "outcome": "size_changed",
    }
    # Non-token content injected into a snapshot value is stripped (never leaked into details).
    poisoned = _r7_snapshot(protected_inventory=_r7_state(**{"sessions/a.json": f"f:{SECRET}"}))
    poisoned_detail = rc8._r7_details("purge", ["r7_purge_deleted_data"], before=before, after_purge=poisoned, purge=PURGE_RUN)
    assert "SECRET" not in json.dumps(poisoned_detail)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable directories")
def test_r7_inventories_reject_a_tree_they_cannot_read(tmp_path):
    generations = tmp_path / "install-generations"
    (generations / "g1" / "bin").mkdir(parents=True)
    (generations / "g1" / "bin" / "vibe").write_text("x", encoding="utf-8")
    (generations / "g1" / "lib").mkdir()
    state = tmp_path / "state"
    (state / "locked").mkdir(parents=True)
    readable = rc8._r7_generations(generations)
    assert readable["present"] is True and readable["launchers"] == 1 and readable["entries"] == 4
    assert rc8._r7_inventory(state) == {"locked": "d"}

    (generations / "g1" / "lib").chmod(0)
    (state / "locked").chmod(0)
    try:
        assert rc8._r7_generations(generations)["digest"] is None
        assert rc8._r7_inventory(state) is None
    finally:
        (generations / "g1" / "lib").chmod(0o755)
        (state / "locked").chmod(0o755)


def test_r7_sentinel_is_created_exclusively_and_never_through_a_link(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    sentinel = state / "r7-uninstall-sentinel.bin"
    assert rc8._r7_create_sentinel(sentinel) is True
    assert len(sentinel.read_bytes()) == 64
    assert rc8._r7_create_sentinel(sentinel) is False
    outside = tmp_path / "outside.bin"
    linked = state / "linked.bin"
    linked.symlink_to(outside)
    assert rc8._r7_create_sentinel(linked) is False
    assert not outside.exists()


SECRET = "--token=sk-live-SECRET /Users/someone/private"


def test_r7_uninstall_output_never_reaches_the_evidence(monkeypatch, tmp_path):
    output = (
        "[WARN] These processes still use what the uninstall would delete, so nothing was removed:\n"
        f"  pid 4101 /x/python3 -m vibe.log_sink {SECRET}\n"
        "  Quit Avibe Desktop, then run this again.\n"
    )

    def fake_run(*_args, **_kwargs):
        return rc8.subprocess.CompletedProcess(args=[], returncode=1, stdout=output.encode())

    monkeypatch.setattr(rc8.subprocess, "run", fake_run)
    run = rc8._r7_run_uninstall(purge=True, env={}, case_root=tmp_path)

    assert run == {
        "exit_code": 1,
        "last_line_is_quit_desktop": True,
        "last_line_is_stop_them": False,
        "refusal_header_seen": True,
        "kept_running_line_seen": False,
        "listed_process_count": 1,
    }
    details = rc8._r7_details("purge", ["r7_purge_deleted_data"], purge={**run, "output": output, "last_line": SECRET})
    assert "SECRET" not in json.dumps(details)
    assert set(details["purge"]) == {
        "exit_code",
        "last_line_is_quit_desktop",
        "last_line_is_stop_them",
        "refusal_header_seen",
        "kept_running_line_seen",
        "listed_process_count",
    }


def _r7_case(tmp_path):
    case_root = tmp_path / "case"
    home = case_root / "h"
    avibe_home = home / ".avibe"
    bin_dir = home / ".local" / "bin"
    (avibe_home / "runtime" / "install-generations" / "g1" / "bin").mkdir(parents=True)
    (avibe_home / "state").mkdir()
    (avibe_home / "config").mkdir()
    bin_dir.mkdir(parents=True)
    trampoline = bin_dir / "vibe"
    trampoline.write_text("#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\nexit 1\n", encoding="utf-8")
    trampoline.chmod(0o755)
    (case_root / "t").mkdir()
    env = rc8._r7_uninstall_env(
        home=home, avibe_home=avibe_home, bin_dir=bin_dir, case_root=case_root, desktop_env={"LANG": "C"}
    )
    return case_root, home, avibe_home, bin_dir, env


def test_r7_isolation_accepts_the_case_and_pins_discovery(tmp_path):
    case_root, home, avibe_home, bin_dir, env = _r7_case(tmp_path)

    assert rc8.r7_isolation_failures(
        case_root=case_root, home=home, avibe_home=avibe_home, bin_dir=bin_dir, env=env
    ) == []
    assert env["PATH"].split(":") == [str(bin_dir), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    assert env["UV_TOOL_BIN_DIR"] == str(bin_dir)
    assert Path(env["UV_TOOL_DIR"]).is_relative_to(home)


@pytest.mark.parametrize(
    "shape, reason",
    [
        ("external-vibe-on-path", "r7_isolation_external_vibe"),
        ("earlier-vibe-on-path", "r7_isolation_effective_vibe_not_case_trampoline"),
        ("login-agent", "r7_isolation_login_agent_present"),
        ("home-outside-case", "r7_isolation_path_outside_case"),
        ("uv-tool-dir-outside-case", "r7_isolation_path_outside_case"),
        ("linked-home", "r7_isolation_home_not_real_directory"),
        ("linked-generations", "r7_isolation_generations_outside_case"),
        ("explicit-home", "r7_isolation_env_not_the_case"),
        ("external-marker-alone", "r7_isolation_external_removal_candidate"),
        ("linked-state", "r7_isolation_linked_data_path"),
        ("sentinel-already-there", "r7_isolation_sentinel_not_creatable"),
    ],
)
def test_r7_isolation_rejects_anything_outside_the_case(tmp_path, shape, reason):
    case_root, home, avibe_home, bin_dir, env = _r7_case(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    if shape in ("external-vibe-on-path", "earlier-vibe-on-path"):
        launcher = outside / "vibe"
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)
        entries = env["PATH"].split(":")
        entries.insert(0 if shape == "earlier-vibe-on-path" else len(entries), str(outside))
        env["PATH"] = ":".join(entries)
    elif shape == "login-agent":
        agent = home / rc8.R7_LOGIN_AGENT_REL
        agent.parent.mkdir(parents=True)
        agent.write_text("<plist/>", encoding="utf-8")
    elif shape == "home-outside-case":
        home = outside / "h"
    elif shape == "uv-tool-dir-outside-case":
        env["UV_TOOL_DIR"] = str(outside / "uv")
    elif shape == "linked-home":
        real = case_root / "real-home"
        avibe_home.rename(real)
        avibe_home.symlink_to(real)
    elif shape == "linked-generations":
        generations = avibe_home / "runtime" / "install-generations"
        shutil.rmtree(generations)
        generations.symlink_to(outside)
    elif shape == "explicit-home":
        env["AVIBE_HOME"] = str(case_root / "other-home")
    elif shape == "external-marker-alone":
        # install.sh's own selection deletes a marker naming a generation in this home.
        generation = avibe_home / "runtime" / "install-generations" / "g1"
        (outside / ".vibe.avibe-generation").write_text(str(generation.resolve()), encoding="utf-8")
        env["PATH"] = env["PATH"] + ":" + str(outside)
        view = rc8._r7_installer_view(env)
        assert view is not None and outside / ".vibe.avibe-generation" in view["removal_candidates"]
    elif shape == "linked-state":
        real = outside / "state"
        real.mkdir()
        (avibe_home / "state").rmdir()
        (avibe_home / "state").symlink_to(real)
    elif shape == "sentinel-already-there":
        (avibe_home / rc8.R7_SENTINEL_REL).write_bytes(b"x")

    failures = rc8.r7_isolation_failures(case_root=case_root, home=home, avibe_home=avibe_home, bin_dir=bin_dir, env=env)
    assert reason in failures


def test_r7_isolation_checks_every_directory_the_installer_searches(tmp_path):
    case_root, home, avibe_home, bin_dir, env = _r7_case(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    env["PATH"] = env["PATH"] + ":" + str(outside)

    view = rc8._r7_installer_view(env)

    # The installer's own answer, under the pinned env: the case bin dir and every PATH entry.
    assert view is not None
    assert {bin_dir, outside, Path("/usr/bin")} <= set(view["search_dirs"])
    assert view["removal_candidates"] == []
    assert view["uv_tool_dir"].is_relative_to(home)


def test_r7_isolation_fails_closed_without_the_installers_answer(monkeypatch, tmp_path):
    case_root, home, avibe_home, bin_dir, env = _r7_case(tmp_path)
    broken = tmp_path / "install.sh"
    broken.write_text('#!/bin/bash\nmain() { :; }\nmain "$@"\n', encoding="utf-8")
    monkeypatch.setattr(rc8.base, "INSTALL_SCRIPT", broken)

    failures = rc8.r7_isolation_failures(case_root=case_root, home=home, avibe_home=avibe_home, bin_dir=bin_dir, env=env)

    assert "r7_isolation_discovery_unavailable" in failures


@pytest.mark.parametrize("stop_at", ["preflight", "purge", None])
def test_r7_runs_each_uninstall_only_after_the_previous_phase_passed(monkeypatch, tmp_path, stop_at):
    case_root, home, avibe_home, bin_dir, _env = _r7_case(tmp_path)
    runs: list[bool] = []
    snapshots = iter([_r7_snapshot(), _r7_snapshot(), _after_plain()])

    monkeypatch.setattr(
        rc8, "r7_isolation_failures", lambda **_k: ["r7_isolation_external_vibe"] if stop_at == "preflight" else []
    )
    monkeypatch.setattr(rc8, "_r7_snapshot", lambda *_a: next(snapshots))
    monkeypatch.setattr(rc8.time, "sleep", lambda _s: None)

    def fake_uninstall(*, purge, env, case_root):
        runs.append(purge)
        assert env["PATH"].split(":")[0] == str(bin_dir)
        if purge:
            return {**PURGE_RUN, "exit_code": 0} if stop_at == "purge" else PURGE_RUN
        return PLAIN_RUN

    monkeypatch.setattr(rc8, "_r7_run_uninstall", fake_uninstall)
    kwargs = dict(
        home=home, avibe_home=avibe_home, bin_dir=bin_dir, case_root=case_root, desktop_env={}, expected_runtime_id=RID
    )

    if stop_at is None:
        record = rc8._run_r7_uninstall_after_takeover(**kwargs)
        assert record["status"] == "pass" and record["details"]["phase"] == "plain"
        assert runs == [True, False]
        return
    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8._run_r7_uninstall_after_takeover(**kwargs)
    assert exc.value.details["phase"] == stop_at
    assert runs == ([] if stop_at == "preflight" else [True])


def test_r7_is_not_run_only_for_the_exact_pre_fix_tags():
    for tag in ("gh-v3.2.15rc8", "v3.2.15rc8", "gh-v3.2.15rc9", "v3.2.15rc9"):
        assert rc8._r7_runs_for(tag) is False
    for tag in ("gh-v3.2.15rc10", "v3.2.15", " gh-v3.2.15rc9", "gh-v3.2.15rc9 ", "", "gh-v3.2.15RC9"):
        assert rc8._r7_runs_for(tag) is True


def test_r7_row_fails_unless_r1a_produced_a_passing_r7():
    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8._r7_from_r1a({})
    assert exc.value.reason == "r7_takeover_not_reached"
    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8._r7_from_r1a({"record": {"id": "R7", "status": "fail"}})
    assert exc.value.reason == "r7_takeover_not_reached"
    error = attach.AttachAssertionError("r7_purge_not_refused")
    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8._r7_from_r1a({"error": error, "record": {"id": "R7", "status": "pass"}})
    assert exc.value is error
    record = {"id": "R7", "status": "pass", "what_a_user_gets": "x", "details": {}}
    assert rc8._r7_from_r1a({"record": record}) is record


def _stub_rows(monkeypatch, order, *, r1a_gives_r7):
    def row(row_id):
        def run(**kwargs):
            if row_id == "R1a" and kwargs.get("network_access"):
                assert kwargs["case_root"].name == "rc8-r1c" and not kwargs.get("r7_sink")
                order.append("R1c")
                return {"id": "R1c", "status": "pass", "details": {}}
            order.append(row_id)
            if row_id == "R1a":
                sink = kwargs["r7_sink"]
                order.append("sink" if sink is not None else "no-sink")
                if sink is not None and r1a_gives_r7:
                    sink["record"] = {"id": "R7", "status": "pass", "what_a_user_gets": "kept", "details": {}}
            return {"id": row_id, "status": "pass", "what_a_user_gets": row_id, "details": {}}

        return run

    for name, row_id in (
        ("_run_r1a", "R1a"),
        ("_run_r1b", "R1b"),
        ("_run_r2", "R2"),
        ("_run_r3", "R3"),
        ("_run_r5", "R5"),
        ("_run_r6", "R6"),
    ):
        monkeypatch.setattr(rc8, name, row(row_id))
    monkeypatch.setattr(rc8, "load_rc8_i18n_contract", lambda _root: {})
    monkeypatch.setattr(rc8.intel_smoke, "wait_for", lambda *_args, **_kwargs: None)


def _bundle(tag):
    from types import SimpleNamespace

    return SimpleNamespace(tag=tag)


def test_run_rc8_proof_reports_r7_from_r1a_right_after_it(monkeypatch, tmp_path):
    order: list[str] = []
    _stub_rows(monkeypatch, order, r1a_gives_r7=True)
    evidence = attach.Evidence()
    evidence.data.setdefault("verdicts", {})
    evidence.data.setdefault("ms", {})

    records = rc8.run_rc8_proof(
        evidence=evidence,
        root=tmp_path,
        main_bundle=_bundle("v-main"),
        peer_bundle=_bundle("v-peer"),
        long_gap_seconds=0,
        post_gap_poll_seconds=0,
        include_case_d=False,
    )

    assert [rec["id"] for rec in records] == ["R1a", "R7", "R1b", "R1c", "R2", "R3", "R5", "R6"]
    assert order == ["R1a", "sink", "R1b", "R1c", "R2", "R3", "R5", "R6"]
    assert evidence.data["verdicts"]["r1c_network_access_takeover"] == "pass"
    assert records[1] == {"id": "R7", "status": "pass", "what_a_user_gets": "kept", "details": {}}
    assert evidence.data["verdicts"]["r7_old_install_uninstall_after_takeover"] == "pass"


def test_run_rc8_proof_fails_r7_when_r1a_did_not_reach_it(monkeypatch, tmp_path):
    order: list[str] = []
    _stub_rows(monkeypatch, order, r1a_gives_r7=False)
    evidence = attach.Evidence()
    evidence.data.setdefault("verdicts", {})
    evidence.data.setdefault("ms", {})

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.run_rc8_proof(
            evidence=evidence,
            root=tmp_path,
            main_bundle=_bundle("v-main"),
            peer_bundle=_bundle("v-peer"),
            long_gap_seconds=0,
            post_gap_poll_seconds=0,
            include_case_d=False,
        )

    assert exc.value.reason == "r7_old_install_uninstall_after_takeover_r7_takeover_not_reached"
    rows = {row["id"]: row for row in evidence.data["rc8_proof"]["rows"]}
    assert rows["R1a"]["status"] == "pass"
    assert rows["R7"]["status"] == "fail" and rows["R7"]["failure_reason"] == "r7_takeover_not_reached"
    assert evidence.data["verdicts"]["r7_old_install_uninstall_after_takeover"] == "fail"


def _stub_r1a_runtime(monkeypatch, tmp_path, calls, r7):
    """Replace every host action in `_run_r1a` so its own sequencing runs for real."""
    from types import SimpleNamespace

    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    bin_dir = home / ".local" / "bin"
    bootstrap_log = home / attach.BOOTSTRAP_LOG_REL
    bootstrap_log.parent.mkdir(parents=True)
    bootstrap_log.write_text("", encoding="utf-8")
    envs = (home, avibe_home, bin_dir, home / "la", {"svc": "1"}, {"desk": "1"})
    app = SimpleNamespace(pid=4242, poll=lambda: None)

    def note(name, result=None):
        def stub(*_args, **_kwargs):
            calls.append(name)
            return result() if callable(result) else result

        return stub

    for module, name, result in (
        (rc8.intel_smoke, "require", None),
        (rc8.intel_smoke, "occupied", False),
        (rc8.intel_smoke, "local_json", lambda: {}),
        (rc8.intel_smoke, "stop_bundled_runtime", None),
        (rc8.intel_smoke, "wait_for", None),
        (rc8.base, "_isolated_envs", envs),
        (rc8.base, "pgid_member_entries", lambda: {}),
        (rc8.base, "read_pid_file", 1),
        (rc8.base, "pid_alive", True),
        (rc8.base, "cleanup_app_process_group", None),
        (rc8.case_d, "_seed_disable_auto_update", None),
        (rc8.case_d, "_install_cli_wheel", bin_dir / "vibe"),
        (rc8.case_d, "_start_cli_service", None),
        (rc8.matrix, "_launch_desktop", lambda: (app, 4242, {})),
        (rc8.matrix, "_wait_desktop_attach", ""),
        (rc8.mig, "parse_migration_bootstrap_events", lambda: []),
        (rc8.mig, "read_home_migration_record", (None, {})),
        (rc8.mig, "isolated_migration_state_path", tmp_path / "m.json"),
        (rc8.mig, "_run_trampoline_cmd", lambda: {"exit_code": 0, "output_tail": "3.2.15rc9"}),
        (rc8.mig, "_pid_lstart", "start"),
        (rc8.mig, "evaluate_m5_trampoline_stop_refusal", lambda: {}),
        (rc8.ax_helper, "click_matching_element", lambda: {"clicked": True, "method": "ax_press"}),
        (rc8.ax_helper, "walk_app_ax_tree", lambda: []),
        (rc8, "_seed_workbench_config", None),
        (rc8, "_wait_for_ask_dialog", (True, [])),
        (rc8, "_poll_r1a_takeover_and_toast", ([], True)),
        (rc8, "_bootstrap_migration_steps_ok", lambda: {}),
        (rc8, "_probe_ready_status", (200, {})),
        (rc8, "_open_settings_general_via_ax", (None, [], None)),
        (rc8, "_contains_label", False),
        (rc8, "_wait_bundled_ready", None),
        (rc8, "_wait_for_workbench_ax", None),
        (rc8, "_bootout_gui_agent", None),
        (rc8, "_enable_isolated_cli_autostart", True),
        (
            rc8,
            "_inspect_r1a_login_agents",
            lambda: {
                "old_plist_absent": True,
                "old_agent_unloaded": True,
                "desktop_plist_present": True,
                "desktop_plist_valid": True,
            },
        ),
        (
            rc8,
            "_verify_desktop_login_agent_launch",
            lambda: {"bootstrapped": True, "app_started": True, "runtime_ready": True},
        ),
        (rc8, "evaluate_r1a_script_accept", lambda: {"failures": []}),
    ):
        monkeypatch.setattr(module, name, note(name, result))
    monkeypatch.setattr(rc8.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rc8, "_run_r7_uninstall_after_takeover", r7)
    return SimpleNamespace(
        wheel=tmp_path / "w.whl",
        manifest={"archive_sha256": "a" * 64},
        package_version="3.2.15rc9",
        binary=tmp_path / "Avibe",
    )


@pytest.mark.parametrize("r7_fails", [False, True, "crash"])
def test_run_r1a_runs_r7_on_its_take_over_before_tearing_the_desktop_down(monkeypatch, tmp_path, r7_fails):
    calls: list[str] = []
    seen: dict[str, object] = {}
    failure = attach.AttachAssertionError("r7_purge_not_refused")

    def r7(**kwargs):
        calls.append("R7")
        seen.update(kwargs)
        if r7_fails == "crash":
            raise RuntimeError("secret-token-in-a-message")
        if r7_fails:
            raise failure
        return {"id": "R7", "status": "pass", "what_a_user_gets": "kept", "details": {}}

    bundle = _stub_r1a_runtime(monkeypatch, tmp_path, calls, r7)
    sink: dict[str, object] = {}

    record = rc8._run_r1a(
        main_bundle=bundle,
        case_root=tmp_path,
        uv_cache=tmp_path,
        uv_python=tmp_path,
        copy=rc8.load_rc8_i18n_contract(rc8.REPO_ROOT),
        r7_sink=sink,
    )

    assert record["id"] == "R1a" and record["status"] == "pass"
    # On the taken-over home, after R1a's checks and relaunch, while the Desktop still runs it.
    r7_at = calls.index("R7")
    assert calls.index("evaluate_r1a_script_accept") < r7_at
    assert max(i for i, name in enumerate(calls) if name == "_wait_bundled_ready") < r7_at
    assert r7_at < calls.index("stop_bundled_runtime")
    assert calls[r7_at + 1] == "cleanup_app_process_group"
    assert seen["avibe_home"] == tmp_path / "h" / ".avibe"
    assert seen["bin_dir"] == tmp_path / "h" / ".local" / "bin"
    assert seen["desktop_env"] == {"desk": "1"}
    assert seen["expected_runtime_id"] == "a" * 64
    if r7_fails == "crash":
        # An unexpected exception becomes one fixed code: no class name, no message.
        with pytest.raises(attach.AttachAssertionError) as exc:
            rc8._r7_from_r1a(sink)
        assert exc.value.reason == "r7_unexpected_error"
        assert "secret" not in json.dumps(exc.value.details) and "RuntimeError" not in json.dumps(exc.value.details)
    elif r7_fails:
        assert sink == {"error": failure}
        with pytest.raises(attach.AttachAssertionError) as exc:
            rc8._r7_from_r1a(sink)
        assert exc.value is failure
    else:
        assert rc8._r7_from_r1a(sink)["id"] == "R7"


@pytest.mark.parametrize("listener", ["*", "127.0.0.1"])
def test_r1c_requires_a_real_wildcard_before_takeover(monkeypatch, tmp_path, listener):
    from types import SimpleNamespace

    calls = []
    seed = rc8._seed_workbench_config
    bundle = _stub_r1a_runtime(monkeypatch, tmp_path, calls, None)
    monkeypatch.setattr(rc8, "_seed_workbench_config", seed)
    config = tmp_path / "h/.avibe/config/config.json"

    def lsof(argv, **kwargs):
        assert "_start_cli_service" in calls and "_launch_desktop" in calls and "_wait_desktop_attach" not in calls
        assert json.loads(config.read_text())["ui"]["setup_host"] == "0.0.0.0"
        assert argv[0] == "/usr/sbin/lsof" and "-a" in argv and argv[argv.index("-p") + 1] == "1"
        assert f"-i4TCP:{attach.PORT}" in argv and "-sTCP:LISTEN" in argv
        return SimpleNamespace(returncode=0, stdout=f"p1\nf3\nn{listener}:{attach.PORT}\n")

    monkeypatch.setattr(rc8.subprocess, "run", lsof)
    kwargs = dict(main_bundle=bundle, case_root=tmp_path, uv_cache=tmp_path, uv_python=tmp_path,
                  copy=rc8.load_rc8_i18n_contract(rc8.REPO_ROOT), network_access=True)
    if listener == "*":
        row = rc8._run_r1a(**kwargs)
        assert row["id"] == "R1c" and row["details"]["script_listener"] == f"*:{attach.PORT}"
        assert "evaluate_r1a_script_accept" in calls
    else:
        with pytest.raises(attach.AttachAssertionError, match="wildcard"):
            rc8._run_r1a(**kwargs)
        assert "_wait_desktop_attach" not in calls and "cleanup_app_process_group" in calls


def test_run_rc8_proof_does_not_run_r7_for_a_pre_fix_tag(monkeypatch, tmp_path):
    order: list[str] = []
    _stub_rows(monkeypatch, order, r1a_gives_r7=True)
    evidence = attach.Evidence()
    evidence.data.setdefault("verdicts", {})
    evidence.data.setdefault("ms", {})

    records = rc8.run_rc8_proof(
        evidence=evidence,
        root=tmp_path,
        main_bundle=_bundle("gh-v3.2.15rc9"),
        peer_bundle=_bundle("gh-v3.2.15rc8"),
        long_gap_seconds=0,
        post_gap_poll_seconds=0,
        include_case_d=False,
    )

    assert order[:2] == ["R1a", "no-sink"]
    r7 = records[1]
    assert r7["id"] == "R7" and r7["status"] == "not_run"
    assert evidence.data["verdicts"]["r7_old_install_uninstall_after_takeover"] == "not_run"
    assert "| R7 | NOT_RUN |" in evidence.data["rc8_proof_markdown"]


def test_inspect_and_launch_desktop_login_agent_checks_plist_and_cleans_up_gui_job(monkeypatch, tmp_path):
    import plistlib
    from types import SimpleNamespace

    home = tmp_path / "h"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    binary = tmp_path / "Avibe.app" / "Contents" / "MacOS" / "avibe-desktop"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")

    desktop_plist = agents / "Avibe.plist"
    with desktop_plist.open("wb") as handle:
        plistlib.dump(
            {"Label": "Avibe", "RunAtLoad": True, "ProgramArguments": [str(binary.resolve())]},
            handle,
        )

    launchctl_calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        launchctl_calls.append(list(cmd))
        if cmd[:2] == ["/bin/launchctl", "print"] and cmd[2].endswith("/bot.avibe.autostart"):
            return SimpleNamespace(returncode=113, stdout=b"")
        if cmd[:2] == ["/bin/launchctl", "print"] and cmd[2].endswith("/Avibe"):
            return SimpleNamespace(returncode=0, stdout=b"gui/501/Avibe = {\n\tpid = 8123\n}\n")
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(rc8.subprocess, "run", fake_run)
    state = rc8._inspect_r1a_login_agents(home, binary)
    assert state == {
        "old_plist_absent": True,
        "old_agent_unloaded": True,
        "desktop_plist_present": True,
        "desktop_plist_valid": True,
    }

    rid = "c" * 64
    stopped: list[bool] = []
    monkeypatch.setattr(rc8, "_probe_ready_status", lambda: (200, {"ready": True, "desktop_runtime_id": rid}))
    monkeypatch.setattr(rc8.intel_smoke, "stop_bundled_runtime", lambda *_a, **_k: stopped.append(True))
    monkeypatch.setattr(rc8.intel_smoke, "wait_for", lambda *_a, **_k: None)
    monkeypatch.setattr(rc8.time, "sleep", lambda _s: None)

    launch = rc8._verify_desktop_login_agent_launch(
        home=home,
        manifest={"archive_sha256": rid},
        desktop_env={"HOME": str(home), "AVIBE_HOME": str(home / ".avibe")},
        case_root=tmp_path,
        runtime_id=rid,
        timeout=5.0,
    )
    assert launch == {"bootstrapped": True, "app_started": True, "runtime_ready": True}
    assert stopped == [True]
    # Must bootout both before bootstrap and during cleanup so gui/<uid> stays clean.
    bootouts = [cmd for cmd in launchctl_calls if cmd[:2] == ["/bin/launchctl", "bootout"]]
    assert len(bootouts) == 2
    bootstraps = [cmd for cmd in launchctl_calls if cmd[:2] == ["/bin/launchctl", "bootstrap"]]
    assert len(bootstraps) == 1
    with Path(bootstraps[0][3]).open("rb") as handle:
        boot_plist = plistlib.load(handle)
    assert boot_plist["Label"] == "Avibe"
    assert boot_plist["ProgramArguments"] == [str(binary.resolve())]
    assert boot_plist["EnvironmentVariables"]["AVIBE_HOME"] == str(home / ".avibe")


def test_r7_expects_the_lines_the_installer_prints():
    """R7 compares install.sh's user-facing lines; they must be the ones install.sh prints."""
    source = (rc8.REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    for line in (
        rc8.R7_REFUSAL_HEADER,
        rc8.R7_QUIT_LINE,
        rc8.R7_STOP_THEM_LINE,
        rc8.R7_KEPT_RUNNING_LINE,
        rc8.R7_TRAMPOLINE_MARKER_LINE,
    ):
        assert line.strip() in source
