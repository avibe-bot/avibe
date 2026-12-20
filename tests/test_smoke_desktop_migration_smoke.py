"""Unit tests for the migration_smoke skeleton (M1, M2a, M2b, M3) against PR #5896 contract."""
from __future__ import annotations

import json
from pathlib import Path
import stat

import pytest

from scripts import smoke_desktop_case_d as case_d
from scripts import smoke_desktop_first_open_attach as attach
from scripts import smoke_desktop_migration_smoke as mig


def test_resolve_mode_accepts_migration_smoke_without_second_tag():
    assert case_d.resolve_mode("migration_smoke", "") == "migration_smoke"


def test_isolated_journal_preseed_and_readback_stays_strictly_inside_isolated_home(tmp_path: Path):
    home = tmp_path / "iso-home"
    avibe_home = home / ".avibe"
    avibe_home.mkdir(parents=True)
    launcher = home / ".local/bin/vibe"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")

    state_path = mig.write_preseeded_in_progress_journal(
        home=home,
        avibe_home=avibe_home,
        launcher=launcher,
        autostart_was_on=False,
    )
    assert state_path.resolve().is_relative_to(home.resolve())
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

    exists, rec = mig.read_home_migration_record(state_path, avibe_home)
    assert exists is True
    assert rec is not None
    assert rec["offer_dismissed"] is False
    assert rec["in_progress"]["launcher"] == str(launcher)
    assert rec["in_progress"]["autostart_was_on"] is False
    assert rec["in_progress"]["origin"] == f"http://127.0.0.1:{attach.PORT}"

    # Symlink escaping isolated home must fail closed.
    outside = tmp_path / "outside"
    outside.mkdir()
    bad_home = tmp_path / "bad-home"
    bad_support = bad_home / "Library/Application Support"
    bad_support.mkdir(parents=True)
    (bad_support / "bot.avibe.desktop").symlink_to(outside)
    with pytest.raises(attach.AttachAssertionError) as esc:
        mig.isolated_migration_state_path(bad_home)
    assert esc.value.reason == "migration_state_path_escaped_isolated_home"


def test_m1_offer_only_evaluator_accepts_unmutated_and_rejects_auto_takeover():
    clean_log = (
        '2026-12-20T10:00:01.000Z runtime.prepare app="3.2.15-rc.6" outcome="reused" ms="20"\n'
        '2026-12-20T10:00:01.100Z endpoint.fast_path.adopted app="3.2.15-rc.6"\n'
        '2026-12-20T10:00:01.400Z runtime.start.navigation app="3.2.15-rc.6" outcome="success"\n'
    )
    ok = mig.evaluate_m1_offer_only(
        bootstrap_text=clean_log,
        state_exists=False,
        home_record=None,
        version_payload={"current": "3.2.15rc6", "managed_by": None},
        expected_version="3.2.15rc6",
    )
    assert ok["has_in_progress"] is False
    assert ok["has_migrated_at"] is False

    # Unexpected migration.step in bootstrap.log fails closed.
    bad_log = clean_log + '2026-12-20T10:00:02.000Z migration.step app="3.2.15-rc.6" step="stop_script" outcome="ok"\n'
    with pytest.raises(attach.AttachAssertionError) as step_exc:
        mig.evaluate_m1_offer_only(
            bootstrap_text=bad_log,
            state_exists=False,
            home_record=None,
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
        )
    assert step_exc.value.reason == "m1_unexpected_migration_executed"

    # Persisted migrated_at without accept fails closed.
    with pytest.raises(attach.AttachAssertionError) as mut_exc:
        mig.evaluate_m1_offer_only(
            bootstrap_text=clean_log,
            state_exists=True,
            home_record={"migrated_at": "2026-12-20T10:00:00Z", "in_progress": None},
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
        )
    assert mut_exc.value.reason == "m1_migration_state_mutated_without_accept"


def test_m2a_journal_rollback_evaluator_checks_log_cleared_journal_and_script_origin():
    rb_log = (
        '2026-12-20T10:00:01.000Z migration.journal_recovery app="3.2.15-rc.6" outcome="rolled_back"\n'
        '2026-12-20T10:00:02.000Z endpoint.fast_path.adopted app="3.2.15-rc.6"\n'
        '2026-12-20T10:00:02.400Z runtime.start.navigation app="3.2.15-rc.6" outcome="success"\n'
    )
    ok = mig.evaluate_m2a_journal_rollback(
        bootstrap_text=rb_log,
        home_record={"offer_dismissed": False, "in_progress": None},
        service_origin={"origin": "script_install_generation", "rel_exe": "install-generations/g/py", "cwd_scope": "avibe_home"},
        ready_payload={"product": "avibe", "ready": True},
        version_payload={"current": "3.2.15rc6", "managed_by": None},
        expected_version="3.2.15rc6",
    )
    assert ok["rolled_back_logged"] is True
    assert ok["in_progress_cleared"] is True

    # Missing journal recovery log fails closed.
    with pytest.raises(attach.AttachAssertionError) as miss_exc:
        mig.evaluate_m2a_journal_rollback(
            bootstrap_text='2026-12-20T10:00:02.400Z runtime.start.navigation app="3.2.15-rc.6" outcome="success"\n',
            home_record={"offer_dismissed": False, "in_progress": None},
            service_origin={"origin": "script_install_generation", "rel_exe": "x", "cwd_scope": "avibe_home"},
            ready_payload={"product": "avibe", "ready": True},
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
        )
    assert miss_exc.value.reason == "m2a_journal_rollback_event_missing"

    # Leftover in_progress fails closed.
    with pytest.raises(attach.AttachAssertionError) as stuck_exc:
        mig.evaluate_m2a_journal_rollback(
            bootstrap_text=rb_log,
            home_record={"in_progress": {"launcher": "/x"}},
            service_origin={"origin": "script_install_generation", "rel_exe": "x", "cwd_scope": "avibe_home"},
            ready_payload={"product": "avibe", "ready": True},
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
        )
    assert stuck_exc.value.reason == "m2a_in_progress_journal_not_cleared"


def test_m2b_journal_completed_evaluator_and_markdown_rendering():
    rid = "a" * 64
    comp_log = (
        '2026-12-20T10:00:01.000Z migration.journal_recovery app="3.2.15-rc.6" outcome="completed_already_running"\n'
        '2026-12-20T10:00:02.000Z runtime.start.navigation app="3.2.15-rc.6" outcome="success"\n'
    )
    ok = mig.evaluate_m2b_journal_completed(
        bootstrap_text=comp_log,
        home_record={"in_progress": None, "migrated_at": "2026-12-20T10:00:01Z"},
        expected_runtime_id=rid,
        ready_payload={"product": "avibe", "ready": True, "desktop_runtime_id": rid},
        version_payload={"current": "3.2.15rc6", "managed_by": "desktop"},
    )
    assert ok["completed_logged"] is True
    assert ok["migrated_at_recorded"] is True

    # Missing migrated_at fails closed.
    with pytest.raises(attach.AttachAssertionError) as nomig_exc:
        mig.evaluate_m2b_journal_completed(
            bootstrap_text=comp_log,
            home_record={"in_progress": None, "migrated_at": None},
            expected_runtime_id=rid,
            ready_payload={"product": "avibe", "ready": True, "desktop_runtime_id": rid},
            version_payload={"current": "3.2.15rc6", "managed_by": "desktop"},
        )
    assert nomig_exc.value.reason == "m2b_migrated_at_missing"

    md = mig.render_migration_smoke_markdown(
        "gh-v3.2.15rc6",
        [{"id": "M1", "status": "pass", "what_a_user_gets": "Offer only."}],
    )
    assert "Desktop take-over migration smoke (gh-v3.2.15rc6" in md
    assert "| M1 | PASS | Offer only. |" in md
    assert json.loads(json.dumps(ok))["completed_logged"] is True
