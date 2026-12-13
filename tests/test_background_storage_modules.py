"""Contract tests for the extracted ``storage.background_*`` modules.

Protects three invariants across the modularized SQLite background task store:
1. Standalone cold importability of ``storage.background`` and each extracted
   module with zero circular imports and no eager import of ``storage.background``
   at submodule import time.
2. Exact ``SQLiteBackgroundTaskStore`` mixin composition, method parity, and
   ``storage.background`` facade re-export identity for all extracted symbols.
3. Live dynamic monkeypatch seam preservation on ``storage.background`` across
   the extracted module boundaries (``_publish_run_rows_updated``,
   ``enqueue_run_in_connection``, ``retry_sqlite_write``, ``_utc_now_iso``,
   ``_json_loads``, and ``_json_dumps``).
"""

from __future__ import annotations

import importlib
import inspect
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from storage import (
    background,
    background_definitions,
    background_failure_notices,
    background_turn_runs,
)


EXTRACTED_MODULES = (
    "storage.background_failure_notices",
    "storage.background_turn_runs",
    "storage.background_definitions",
)

EXTRACTED_FAILURE_NOTICE_EXPORTS = (
    "OWED_FAILURE_NOTICE_KEY",
    "OWED_NOTICE_INDEX",
    "OWED_NOTICE_STATE_SQL",
    "OWED_NOTICE_KIND_SQL",
    "OWED_NOTICE_NEXT_ATTEMPT_SQL",
    "NOTICE_PENDING",
    "NOTICE_SENT",
    "NOTICE_SKIPPED",
    "NOTICE_FAILED",
    "NOTICE_TERMINAL_STATES",
    "NOTICE_KIND_FAILURE",
    "NOTICE_KIND_BINDING_CHANGE",
    "ACK_EVIDENCE_RECEIPT",
    "ACK_EVIDENCE_DELIVERY_ONLY",
    "RUN_INTERRUPTION_REASONS",
    "INTERRUPT_REASON_SQL",
    "HEALTH_FAILING",
    "HEALTH_DEGRADED",
    "HEALTH_HEALTHY",
    "HEALTH_UNKNOWN",
    "HEALTH_WINDOW_RUNS",
    "HEALTH_WINDOW_HOURS",
    "WATCH_HOOK_OUTCOME_METADATA_KEY",
    "WATCH_HOOK_OUTCOME_EVENT",
    "WATCH_HOOK_OUTCOME_WAITER_FAILURE",
    "WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR",
    "WATCH_HOOK_OUTCOME_RETRYING",
    "WATCH_RETRY_NOTICE_ACTIVATION_METADATA_KEY",
    "WATCH_RETRYING_SINCE_METADATA_KEY",
    "WATCH_FOLLOW_UP_RUN_ID_METADATA_KEY",
    "WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY",
    "WATCH_CIRCUIT_BREAKER_METADATA_KEY",
    "WATCH_LIFETIME_STARTED_AT_METADATA_KEY",
    "WATCH_TARGET_METADATA_KEY",
    "WATCH_TARGET_KIND_JOB",
    "JobWatchResumeRefused",
    "notice_write_expectation",
    "owed_notice_eligible",
    "owed_notice_state_unchanged",
    "owed_notice_absent",
    "is_watch_failure_report",
    "watch_job_target",
    "watch_activation_unchanged",
    "watch_metadata_after_resume",
    "command_run_failure_policy",
    "command_failure_is_record_only",
    "fail_unadmitted_reports_for_session_teardown",
    "rearm_notices_for_escalations_canceled_with_session",
    "_owed_failure_notice_for_transition",
    "_merge_owed_failure_notice",
    "_merge_replayed_turn_delivery_evidence",
    "_not_an_out_of_band_interruption",
    "_watch_target_sql",
)

EXTRACTED_TURN_RUN_EXPORTS = (
    "_DEFERRED_RUN_EVENT_ROWS_KEY",
    "_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY",
    "_publish_run_rows_updated",
    "_publish_queue_updated",
    "_defer_queue_updated_from_connection",
    "_pop_deferred_queue_updated_session_ids_from_connection",
    "_defer_run_rows_updated_from_connection",
    "pop_deferred_run_event_rows_from_connection",
    "run_update_event_transaction",
    "_retry_run_update_write",
    "_run_rows_for_ids",
    "_defer_run_ids_updated_from_connection",
    "cancel_not_requested",
    "_cancel_aware_terminal_status",
    "_turn_participant_terminal_write",
    "settle_agent_runs_for_turn_in_connection",
    "claim_agent_runs_for_turn_in_connection",
    "attach_agent_run_delivery_in_connection",
    "apply_live_agent_run_cancellation_in_connection",
    "agent_run_cancellation_won_in_connection",
    "cancel_queued_agent_run_delivery_in_connection",
    "cancel_agent_runs_for_retired_deliveries_in_connection",
    "record_agent_run_delivery_outcome_in_connection",
    "inspect_agent_runs_for_turn_in_connection",
    "upsert_definition_in_connection",
    "_capture_run_backend",
    "enqueue_run_in_connection",
    "_runs_blocked_by_live_activities",
)

EXPECTED_FAILURE_NOTICE_METHODS = (
    "list_owed_failure_notices",
    "next_owed_failure_notice_at",
    "stamp_binding_change_notice",
    "update_owed_failure_notice",
    "owed_failure_notice",
    "consecutive_definition_failures_with_code",
    "failure_streak_decision",
    "earliest_unsettled_run_before",
    "last_success_settled_at",
    "definition_health_batch",
    "definition_health",
)

EXPECTED_DEFINITION_METHODS = (
    "list_scheduled_tasks",
    "list_scheduled_tasks_page",
    "count_scheduled_tasks",
    "get_scheduled_task",
    "upsert_scheduled_task",
    "upsert_scheduled_task_with_binding_notice",
    "remove_task",
    "set_definition_enabled",
    "retire_missed_one_shot",
    "list_watches",
    "list_watches_page",
    "count_watches",
    "get_watch",
    "upsert_watch",
    "adopt_or_create_job_watch",
    "find_job_watch",
    "list_job_watch_targets",
    "job_watch_settled",
    "unsettled_job_watches",
    "release_job_watch",
    "upsert_watch_with_queued_run",
    "upsert_scheduled_task_with_queued_run",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("module_name", ("storage.background", *EXTRACTED_MODULES))
def test_standalone_cold_import_has_no_circular_imports(module_name: str) -> None:
    """Each module imports cleanly in a fresh interpreter without cycles.

    Extracted submodules must also avoid eagerly importing ``storage.background``
    at module load time so import order can never create a cycle.
    """
    code = (
        f"import importlib, sys; "
        f"m = importlib.import_module({module_name!r}); "
        f"assert m.__name__ == {module_name!r}; "
        f"print('background_loaded=' + str('storage.background' in sys.modules))"
    )
    env = {**os.environ, "PYTHONPATH": str(_repo_root())}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_repo_root()),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cold import of {module_name} failed:\n{proc.stderr}"
    if module_name != "storage.background":
        assert "background_loaded=False" in proc.stdout


def test_facade_reexports_and_store_mixin_parity() -> None:
    """``storage.background`` re-exports every extracted symbol and mixin method."""
    store_cls = background.SQLiteBackgroundTaskStore
    assert issubclass(store_cls, background_definitions._BackgroundDefinitionsMixin)
    assert issubclass(store_cls, background_failure_notices._BackgroundFailureNoticeMixin)

    for name in EXTRACTED_FAILURE_NOTICE_EXPORTS:
        assert hasattr(background, name), f"missing failure-notice re-export: {name}"
        assert getattr(background, name) is getattr(background_failure_notices, name)

    for name in EXTRACTED_TURN_RUN_EXPORTS:
        assert hasattr(background, name), f"missing turn-run re-export: {name}"
        assert getattr(background, name) is getattr(background_turn_runs, name)

    for method_name in EXPECTED_FAILURE_NOTICE_METHODS:
        assert hasattr(store_cls, method_name), f"missing failure-notice method: {method_name}"
        assert getattr(store_cls, method_name) is getattr(
            background_failure_notices._BackgroundFailureNoticeMixin, method_name
        )
        assert callable(getattr(store_cls, method_name))

    for method_name in EXPECTED_DEFINITION_METHODS:
        assert hasattr(store_cls, method_name), f"missing definition method: {method_name}"
        assert getattr(store_cls, method_name) is getattr(
            background_definitions._BackgroundDefinitionsMixin, method_name
        )
        assert callable(getattr(store_cls, method_name))

    # Cross-module constant agreement: SWEEP_REASON_ORPHANED stays in RUN_INTERRUPTION_REASONS.
    assert background.SWEEP_REASON_ORPHANED in background.RUN_INTERRUPTION_REASONS

    # Confirm extracted modules all importable via importlib without error.
    for mod_name in EXTRACTED_MODULES:
        mod = importlib.import_module(mod_name)
        assert inspect.ismodule(mod)


def test_dynamic_monkeypatch_seams_across_extracted_modules(tmp_path: Path, monkeypatch) -> None:
    """Monkeypatching ``storage.background`` seams intercepts extracted module calls."""
    db_path = tmp_path / "seam.sqlite"
    store = background.SQLiteBackgroundTaskStore(db_path)
    when = "2026-12-13T04:00:00+00:00"
    try:
        published_ids: list[str] = []
        enqueue_calls: list[str] = []
        retry_calls: list[int] = []

        orig_enqueue = background.enqueue_run_in_connection
        orig_retry = background.retry_sqlite_write

        def _spy_publish(rows):
            published_ids.extend(str(r["id"]) for r in rows)

        def _spy_enqueue(conn, values):
            enqueue_calls.append(str(values["id"]))
            if len(enqueue_calls) == 1:
                # Force one retry path through _retry_run_update_write -> background.retry_sqlite_write
                raise sqlite3.OperationalError("database is locked")
            return orig_enqueue(conn, values)

        def _spy_retry(op):
            retry_calls.append(1)
            return orig_retry(op)

        monkeypatch.setattr(background, "_publish_run_rows_updated", _spy_publish)
        monkeypatch.setattr(background, "enqueue_run_in_connection", _spy_enqueue)
        monkeypatch.setattr(background, "retry_sqlite_write", _spy_retry)

        ok = store.upsert_scheduled_task_with_queued_run(
            {
                "id": "seam-task-1",
                "created_at": when,
                "updated_at": when,
                "schedule_type": "at",
                "run_at": when,
                "message": "ping",
            },
            expect=None,
            run_payload={
                "id": "seam-run-1",
                "task_id": "seam-task-1",
                "source_kind": "scheduler",
                "request_type": "scheduled",
                "created_at": when,
                "status": "queued",
            },
        )
        assert ok is True
        assert retry_calls == [1], "background.retry_sqlite_write patch did not intercept _retry_run_update_write"
        assert enqueue_calls == ["seam-run-1", "seam-run-1"], (
            "background.enqueue_run_in_connection patch did not intercept upsert_scheduled_task_with_queued_run"
        )
        assert published_ids == ["seam-run-1"], (
            "background._publish_run_rows_updated patch did not intercept run_update_event_transaction"
        )

        # Verify dynamic _utc_now_iso, _json_loads, and _json_dumps patches reach
        # _BackgroundFailureNoticeMixin (protects SQL-pushdown spy tests).
        frozen_now = "2026-12-13T05:00:00+00:00"
        monkeypatch.setattr(background, "_utc_now_iso", lambda: frozen_now)
        store.settle_run_terminal(
            "seam-run-1",
            terminal_status="failed",
            error="boom",
            updated_at=when,
        )

        orig_json_loads = background._json_loads
        orig_json_dumps = background._json_dumps
        loads_calls: list[int] = []
        dumps_calls: list[int] = []

        def _spy_json_loads(raw, default):
            loads_calls.append(1)
            return orig_json_loads(raw, default)

        def _spy_json_dumps(value):
            dumps_calls.append(1)
            return orig_json_dumps(value)

        monkeypatch.setattr(background, "_json_loads", _spy_json_loads)
        monkeypatch.setattr(background, "_json_dumps", _spy_json_dumps)

        owed_rows = store.list_owed_failure_notices(now=frozen_now)
        assert [row["id"] for row in owed_rows] == ["seam-run-1"]
        assert len(loads_calls) > 0, (
            "background._json_loads patch did not intercept list_owed_failure_notices"
        )

        loads_before_update = len(loads_calls)
        dumps_before_update = len(dumps_calls)
        notice_before = store.owed_failure_notice("seam-run-1")
        assert notice_before is not None
        assert notice_before["state"] == background.NOTICE_PENDING

        updated = store.update_owed_failure_notice(
            "seam-run-1",
            expect=background.notice_write_expectation(notice_before),
            state=background.NOTICE_SENT,
            ack_evidence=background.ACK_EVIDENCE_RECEIPT,
        )
        assert updated is not None
        assert updated["updated_at"] == frozen_now
        assert len(loads_calls) > loads_before_update, (
            "background._json_loads patch did not intercept update_owed_failure_notice"
        )
        assert len(dumps_calls) > dumps_before_update, (
            "background._json_dumps patch did not intercept update_owed_failure_notice"
        )
        notice_after = store.owed_failure_notice("seam-run-1")
        assert notice_after is not None
        assert notice_after["state"] == background.NOTICE_SENT
        assert notice_after["updated_at"] == frozen_now
    finally:
        store.close()
