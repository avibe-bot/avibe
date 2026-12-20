"""Unit tests for the signed-DMG RC8 migration proof evaluators and helpers."""
from __future__ import annotations

import io
import json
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
        home_record={"migrated_at": "2026-12-21T00:00:07Z", "in_progress": None},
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
    )
    ok = rc8.evaluate_r1a_script_accept(**base_kw)
    assert ok["toast_seen"] is True
    assert ok["failures"] == []

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r1a_script_accept(**{**base_kw, "toast_seen": False})
    assert exc.value.reason == "r1a_completion_toast_not_observed"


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
    )
    ok = rc8.evaluate_r3_unrecovered_fault_and_recovery(**base_kw)
    assert ok["expected_state_table_card"] == "takeover_unrecovered_cli"
    assert ok["journal_cleared_after_recovery"] is True

    with pytest.raises(attach.AttachAssertionError) as exc:
        rc8.evaluate_r3_unrecovered_fault_and_recovery(**{**base_kw, "relaunch_unrecovered_card_absent": False})
    assert exc.value.reason == "r3_relaunch_returned_to_unrecovered_card"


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
