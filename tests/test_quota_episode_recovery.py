"""Receipts survive failed hand-over and cleanup; only a spent fact can leave context."""

from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from core import web_push_notifications as push
from core.agent_core.messages import TextBlock, UserMessage
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service, quota_episode
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import messages, session_turns
from tests.test_agent_transcript import _assistant
from tests.test_quota_episode import _accept, _fail, _manager, episode  # noqa: F401
from tests.test_session_delivery_fsm import _context


def _notices(engine, sid):
    with engine.connect() as conn:
        return list(conn.scalars(select(messages.c.id).where(messages.c.session_id == sid, messages.c.type == "notify")))


async def _consume(engine, sid, tid):
    with engine.connect() as conn:
        turn = store.get_turn(conn, tid)
    transcript = SQLiteTranscriptStore(engine)
    await transcript.consume_input(sid, turn["initial_delivery_id"], UserMessage((TextBlock(turn["dispatch_text"]),)))
    return transcript


def test_spent_receipt_and_compaction_are_bounded_seeks(episode):
    from storage.carry_projection import _QUOTA_EDGES

    engine, _ = episode
    with engine.connect() as conn:
        completed = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + quota_episode._COMPLETED_SINCE,
                                         {"sid": "ses_main", "anchor": "notice", "current": ""})
        plans = [row[-1] for row in completed]
        for seek in ("ix_session_turns_session_outcome (session_id=? AND terminal_outcome=?)", "SEARCH m USING", "SEARCH cut USING"):
            assert any(seek in plan for plan in plans), plans
        edges = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + _QUOTA_EDGES, {"member": "ses_main", "bound": None})
        assert any("ix_agent_events_turn_sequence_id (turn_id=?)" in row[-1] for row in edges)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.asyncio
async def test_person_steering_into_quota_trial_keeps_both_input_and_answer(episode):
    engine, _ = episode
    sid = "ses_project"
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "start")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, sid)
    transcript = await _consume(engine, sid, tid)
    gate._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    steer = await gate.deliver(DeliveryRequest(session_id=sid, priority="p1", content="keep this"), context=_context(sid))
    assert steer.state == "accepted"
    await transcript.consume_input(sid, steer.delivery_id, UserMessage((TextBlock("keep this"),)))
    await _fail(gate, context, 1)
    entries = (await transcript.load_for_run(sid)).entries
    assert [r.message.content[0].text for r in entries if r.kind == "input"] == ["keep this"]
    assert len(_notices(engine, sid)) == 2
    _, next_tid = await _accept(gate, sid)
    with engine.connect() as conn:
        note = store.get_turn(conn, next_tid)["dispatch_text"]
        assert note.startswith("Your earlier Turn was cut at ") and "Fixture0" in note
        assert "Messages that came after it were cut too and are not answered yet." in note
        assert "<silent>" not in note


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", ["ses_main", "ses_project"])
@pytest.mark.parametrize("fault", ["crash", "handover", "clear", "handover_and_clear"])
async def test_alert_debt_and_rearm_survive_reopen(episode, monkeypatch, sid, fault):
    engine, asks = episode
    gate = _manager(engine)
    if "clear" in fault:
        context, _ = await _accept(gate, sid, "earlier work")
        await _fail(gate, context, 0)
        assert len(asks) == 1
        with engine.begin() as conn:
            messages_service.mark_session_read(conn, sid)
        _, tid = await _accept(gate, sid, "finish")
        with monkeypatch.context() as patch:
            broken = Mock(side_effect=RuntimeError("cleanup failed"))
            patch.setattr(quota_episode, "clear", broken)
            assert gate._terminalize_durable_turn(tid, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
            broken.assert_called_once()
        # The later completion must still rearm the alert if the clock stepped back.
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
                created_at="2001-01-01T00:00:00.000000Z", terminal_at="2001-01-01T00:00:01.000000Z"))
            assert not quota_episode._read(conn, sid)
        asks.clear()
    old = set(_notices(engine, sid))
    context, _ = await _accept(gate, sid, "new work")
    with monkeypatch.context() as patch:
        lost = Mock(side_effect=RuntimeError("not scheduled"))
        if fault == "crash":
            patch.setattr(quota_episode, "publish", lost)
        elif "handover" in fault:
            patch.setattr(push, "maybe_notify_inbox_message", lost)
        await _fail(gate, context, 1)
        if fault != "clear":
            assert not asks and lost.called
    first, = set(_notices(engine, sid)) - old
    with engine.begin() as conn:
        assert messages_service.session_unread_summary(conn, sid)["unread_count"] == int(sid == "ses_main")
        messages_service.mark_session_read(conn, sid)
    engine.dispose()
    gate = _manager(engine)
    recovered = []
    for step in range(2, 6):
        context, _ = await _accept(gate, sid, "another question" if step == 5 else None)
        await _fail(gate, context, step)
        recovered.append([ask["message_id"] for ask in asks])
        assert len(set(_notices(engine, sid)) - old) == (2 if step == 5 else 1)
        with engine.connect() as conn:
            assert not messages_service.session_unread_summary(conn, sid)["unread_count"]
    assert recovered == [[first]] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])
async def test_trial_mask_preserves_own_checkpoint_not_a_later_turns(episode, own):
    from core.agent_core.harness.context import compaction_payload, context_view

    engine, _ = episode
    sid = "ses_main"
    gate = _manager(engine)
    context, tid = await _accept(gate, sid, "start")
    transcript = await _consume(engine, sid, tid)
    for i in range(40):
        await transcript.append_response(sid, _assistant(f"{i}:" + "x" * 4300), final=False, turn_id=tid)
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, sid)
    await _consume(engine, sid, tid)
    if not own:
        with engine.connect() as conn:
            first_trial = store.get_turn(conn, tid)["initial_delivery_id"]
        await _fail(gate, context, 1)
        context, tid = await _accept(gate, sid)
        await _consume(engine, sid, tid)
    runtime = await transcript.load_for_run(sid)
    view = context_view(runtime.entries)
    payload = compaction_payload(view, len(view.units) - 2, mode="normal", reason="threshold", checkpoint="summary",
                                 state=[], earlier_record=None, tokens_before=44000, threshold=1000, window=64000,
                                 summarizer=None, usage=None)
    payload["carry_projection"] = runtime.carry_projection
    await transcript.append_payload(sid, "compaction", payload, turn_id=tid)
    before = (await transcript.load_for_run(sid)).entries
    assert len(before) <= 5 and any(r.kind == "compaction" for r in before)
    if own:
        await _fail(gate, context, 1)
    else:
        # Both facts now name the same work. Check the masked input itself, not the source label.
        assert runtime.carry_projection and all(r.row_id != first_trial for r in before)
    engine.dispose()
    after = (await transcript.load_for_run(sid)).entries
    assert [r.context_seq for r in after] == [r.context_seq for r in before]
