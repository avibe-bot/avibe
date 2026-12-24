"""Retry after carried work: stale only for the work that actually finished."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, select

from core.backend_failure_retry import RetryUnavailable, _validate_boundary
from storage import message_deliveries as store, messages_service, quota_continuations as quota
from storage.models import agent_runs, message_deliveries, messages, session_turns
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_quota_continuation import SID, _claim, _evidence, _observe
from tests.test_quota_episode import episode  # noqa: F401
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers


def _accept(conn, tid):
    assert store.bind_native_start(conn, tid, expected_version=store.get_turn(conn, tid)["version"],
                                   runtime_key="fixture", runtime_turn_id=tid, native_turn_id=tid)
    store.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "fixture"})


def _trial(gate, engine, outcome, evidence=None):
    tid = _claim(gate, _observe(gate))
    assert tid
    with engine.begin() as conn:
        _accept(conn, tid)
        store.terminalize_turn(conn, tid, outcome=outcome, settled_by="stopped" if outcome == "canceled" else "result",
                               evidence_kind="terminal_result", evidence=evidence or {})
    return tid


@pytest.mark.parametrize("end", ["completed", "recut_completed", "recut", "failed", "canceled"])
def test_own_continuation_across_cuts(managers, end):
    from tests.test_turn_input_handoff import _notice

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        first, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        assert reserve_failure_retry(conn, first)["id"] == quota.pending(conn, SID)["id"]
    notices = [first]
    if end.startswith("recut"):
        second = _trial(gate, engine, "failed", _evidence(stream_started=True, model_output_possible=True))
        with engine.begin() as conn:
            notices.append(_notice(conn, second))
    if end != "recut":
        _trial(gate, engine, end.removeprefix("recut_"), {"output_provenance": {"error_kind": "auth"}})
    with engine.begin() as conn:
        assert bool(quota.pending(conn, SID)) is (end == "recut")
        for notice in notices:
            row = messages_service.get_message(conn, notice["id"])
            if end.endswith("completed"):
                with pytest.raises(RetryUnavailable, match="retry_stale"):
                    reserve_failure_retry(conn, row)
                assert row["content"]["retry_done"] is True
            else:
                assert "retry_done" not in row["content"]
                assert _validate_boundary(conn, row, exclude_ids=set())["id"] == notice["metadata"]["turn_id"]
        if end == "recut":
            assert reserve_failure_retry(conn, notices[-1])["id"] == quota.pending(conn, SID)["id"]
        elif end in ("failed", "canceled"):
            assert reserve_failure_retry(conn, first)["id"]


@pytest.mark.parametrize("rewind", [False, True])
def test_completed_harness_carry_is_not_another_chance_to_run(managers, rewind):
    from core.session_turns import DeliveryRequest
    from tests.test_turn_input_handoff import _complete_started, _end, _start_next

    gate, _, engine, _, _ = managers
    tid = asyncio.run(gate.deliver(DeliveryRequest(session_id=SID, priority="p3", content="request", source="harness",
                                                   author="harness", message_type="harness"), context=_context())).turn_id
    with engine.begin() as conn:
        _accept(conn, tid)
        _end(conn, tid, kind="network")
        notice = messages_service.get_message(conn, conn.scalar(select(messages.c.id).where(messages.c.type == "notify")))
        later = _start_next(conn)
        carried, = store.deliveries_for_turn(conn, later)
        assert store.turn_carry(carried)["original_id"] == store.get_turn(conn, tid)["initial_delivery_id"]
        if rewind:
            conn.execute(session_turns.update().where(session_turns.c.id == later).values(created_at="2001-01-01T00:00:00Z"))
        _complete_started(conn, later)
        with pytest.raises(RetryUnavailable, match="retry_stale"):
            reserve_failure_retry(conn, notice)
        assert "retry_done" not in messages_service.get_message(conn, notice["id"])["content"]


def test_failed_completion_read_does_not_hide_the_plain_sentence_or_trust_stored_flags(managers, monkeypatch):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        first, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        conn.execute(messages.update().where(messages.c.id == first["id"]).values(
            content_json=json.dumps({"text": "generic", "retry_done": True})))
        assert "retry_done" not in messages_service.get_message(conn, first["id"])["content"]
    _trial(gate, engine, "completed")
    with engine.connect() as conn:
        def fail(*args):
            raise RuntimeError("completion unavailable")

        monkeypatch.setattr("core.backend_failure_retry.work_finished_since", fail)
        row = messages_service.get_message(conn, first["id"])
        assert row["text"] == "Fixture quota used up." and "retry_done" not in row["content"]


def test_press_after_progress_recut_and_completion_starts_nothing(episode, monkeypatch):
    """MESSAGE-DELIVERY-026: the real Web reservation, with the controller behind it."""
    from core import internal_server, message_mirror
    from tests.test_internal_server import _build_controller_double
    from tests.test_quota_episode import _accept as accept, _fail, _manager
    from vibe import ui_server

    engine, _ = episode
    sid, gate = "ses_project", _manager(engine)

    async def recover():
        context, _ = await accept(gate, sid, "work")
        await _fail(gate, context, 0)
        context, cut = await accept(gate, sid)
        message_mirror.persist_agent_message(context, "output", "progress", metadata={"turn_id": cut})
        with engine.begin() as conn:
            assert store.record_turn_reply(conn, cut, "progress")
        await _fail(gate, context, 1, wrote=True)
        with engine.connect() as conn:
            rows = messages_service.list_session_messages(conn, session_id=sid)["messages"]
            notice, = [row for row in rows if row["content"].get("quota_continuation")]
            assert notice["metadata"]["turn_id"] == cut
        context, last = await accept(gate, sid)
        message_mirror.persist_agent_message(context, "result", "finished", metadata={"turn_id": last})
        assert gate._terminalize_durable_turn(last, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
        return notice["id"]

    mid = asyncio.run(recover())
    controller = _build_controller_double()
    start = controller.session_turns._run = AsyncMock()
    transport = httpx.ASGITransport(app=internal_server.create_app(controller))

    async def dispatch(payload):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as internal:
            result = await internal.post("/internal/dispatch_async", json=payload)
            return {"status_code": result.status_code, "body": result.json()}

    def snapshot():
        with engine.connect() as conn:
            return [set(conn.scalars(select(table.c.id).where(table.c.session_id == sid)))
                    for table in (session_turns, message_deliveries, agent_runs)]

    send = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr("vibe.internal_client.dispatch_async", send)
    client = ui_server.app.test_client()
    before = snapshot()
    response = client.post(f"/api/sessions/{sid}/messages", headers=csrf_headers(client), json={"retry_for": mid})
    assert response.status_code == 409 and response.get_json()["code"] == "retry_stale", response.get_json()
    assert snapshot() == before
    send.assert_not_called()
    start.assert_not_called()
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def plan(conn, cursor, statement, params, *args):
        if "later.rowid > source.rowid" in statement:
            plans.extend(row[-1] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + statement, params))

    with engine.connect() as conn:
        assert messages_service.get_message(conn, mid)["content"]["retry_done"] is True
        assert "retry_done" not in conn.scalar(select(messages.c.content_json).where(messages.c.id == mid))
    assert any("ix_session_turns_session_outcome (session_id=? AND terminal_outcome=?)" in plan for plan in plans), plans
    assert all("SEARCH" in plan for plan in plans), plans
