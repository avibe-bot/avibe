"""Failure reports are not ordinary queued work when their recipient is removed."""
import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select, update

from core.scheduled_tasks import TaskExecutionStore
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.background import attach_agent_run_delivery_in_connection
from storage.message_deliveries import enqueue_queued
from storage.models import agent_runs, agent_sessions
from storage.session_reclaim import RECLAIM_PAUSE
from storage.sessions_service import _delete_agent_session_rows
from storage.workbench_sessions_service import archive_session
from tests.test_harness_failure_visibility import (
    _execution_service, _live_turn_dispatcher, _persisted_messages,
)
from tests.test_watches import _bare_watch_session_row


@pytest.mark.parametrize("teardown", ["archive", "delete"])
@pytest.mark.parametrize("kind", ["waiter_failure", "circuit_repair", "harness_failure_report"])
def test_losing_an_unadmitted_report_owner_owes_exactly_one_fallback(tmp_path: Path, teardown: str, kind: str):
    requests = TaskExecutionStore()
    db = requests.sqlite_backend
    owner = _bare_watch_session_row(workdir=tmp_path, anchor="owner")
    service = _execution_service(tmp_path, _live_turn_dispatcher()[0], db, requests)
    if kind == "harness_failure_report":
        # Generate the real child; its parent's hand-off receipt must stay settled.
        parent = requests.enqueue_hook_send(
            session_key="", prompt="event", run_type="watch", session_id=owner, session_policy="existing",
            metadata={"watch_hook_outcome": "event"},
        )
        requests.complete(requests.claim(parent.id), ok=False, error="could not handle event")
        asyncio.run(service._drain_failure_notices())
        [report] = requests.list_pending()
        assert report.parent_run_id == parent.id and report.source_kind == kind
        receipt = db.owed_failure_notice(parent.id)
    else:
        report = requests.enqueue_hook_send(
            session_key="", prompt="handle failed waiter", run_type="watch", session_id=owner,
            session_policy="existing", metadata={"watch_hook_outcome": kind},
        )
    if teardown == "archive":
        # A Run claim is not native admission; the durable P3 queue can still be refused.
        requests.claim(report.id)
        with db.engine.begin() as conn:
            delivery = enqueue_queued(conn, scope_id=None, session_id=owner, text=report.prompt)
            assert attach_agent_run_delivery_in_connection(conn, report.id, session_id=owner, delivery_id=delivery["id"])
            archive_session(conn, owner)
    else:
        with db.engine.begin() as conn:
            assert _delete_agent_session_rows(conn, select(agent_sessions.c.id).where(agent_sessions.c.id == owner),
                                              reclaim_mode=RECLAIM_PAUSE, reclaim_reason="new_session") == 1
    assert requests.get_run(report.id)["status"] == "failed"
    assert db.owed_failure_notice(report.id)["state"] == "pending"
    # Workbench timestamps have second precision; advance to the next eligible drain tick.
    db.update_owed_failure_notice(report.id, next_attempt_at=None)
    asyncio.run(service._drain_failure_notices())
    asyncio.run(service._drain_failure_notices())
    assert [(m["session_id"], m["type"]) for m in _persisted_messages()] == [(WORKSPACE_NOTICE_SESSION_ID, "notify")], db.owed_failure_notice(report.id)
    assert not requests.list_pending()
    if kind == "harness_failure_report":
        assert db.owed_failure_notice(parent.id) == receipt


@pytest.mark.parametrize("cancel", ["explicit", "native_start_in_flight"])
def test_archive_does_not_invent_a_fallback_for_declined_or_possibly_accepted_work(tmp_path: Path, cancel: str):
    requests = TaskExecutionStore()
    db = requests.sqlite_backend
    owner = _bare_watch_session_row(workdir=tmp_path, anchor="owner")
    report = requests.enqueue_agent_run(session_id=owner, source_kind="harness_failure_report", message="report")
    requests.claim(report.id)
    if cancel == "explicit":
        db.cancel_run(report.id)
    else:
        from storage.message_deliveries import claim_start_batch

        with db.engine.begin() as conn:
            delivery = enqueue_queued(conn, scope_id=None, session_id=owner, text="report")
            assert attach_agent_run_delivery_in_connection(conn, report.id, session_id=owner, delivery_id=delivery["id"])
            claim_start_batch(conn, session_id=owner, backend="codex", turn_id="started1",
                              deliveries=[delivery], dispatch_text="report")
    with db.engine.begin() as conn:
        archive_session(conn, owner)
    assert db.owed_failure_notice(report.id) is None


@pytest.mark.parametrize("kind", ["watch", "task_escalation"])
@pytest.mark.parametrize("delivery_owned", [False, True])
def test_legacy_report_is_durably_bound_to_creator_at_claim_not_only_in_memory(tmp_path: Path, kind: str, delivery_owned: bool):
    requests = TaskExecutionStore()
    db = requests.sqlite_backend
    owner = _bare_watch_session_row(workdir=tmp_path, anchor="owner")
    success_session = _bare_watch_session_row(workdir=tmp_path, anchor="success")
    report = requests.enqueue_hook_send(
        session_key="", session_id=success_session, session_policy="create_once", run_type=kind, prompt="report",
        metadata={"watch_hook_outcome": "waiter_failure", "created_by": {"caller": {"session_id": owner}}},
    )
    with db.engine.begin() as conn:
        # Released SQLite outbox: the success-only Session is already on this row.
        conn.execute(update(agent_runs).where(agent_runs.c.id == report.id).values(
            session_id=success_session, session_policy="create_once", deliver_key="slack::channel::success"))
        if delivery_owned:
            delivery = enqueue_queued(conn, scope_id=None, session_id=success_session, text="report")
            assert attach_agent_run_delivery_in_connection(conn, report.id, session_id=success_session, delivery_id=delivery["id"])
    if delivery_owned:
        assert requests.claim(report.id) is None
        row = requests.get_run(report.id)
        assert (row["session_id"], row["delivery_id"]) == (success_session, delivery["id"])
        return
    assert requests.claim(report.id).session_id == owner
    with db.engine.begin() as conn:
        delivery = enqueue_queued(conn, scope_id=None, session_id=owner, text="report")
        assert attach_agent_run_delivery_in_connection(conn, report.id, session_id=owner, delivery_id=delivery["id"])
    row = requests.get_run(report.id)
    assert (row["session_policy"], row["session_id"], row["deliver_key"], row["delivery_id"]) == (
        "existing", owner, None, delivery["id"])
