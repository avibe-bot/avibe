"""Recovery must work on either side of an upgrade, without reordering the Inbox."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core import web_push_notifications as push
from storage import agent_transcript, message_deliveries as store, messages_service, quota_episode
from storage.models import messages, state_meta
from tests.test_quota_episode import _accept, _fail, _manager, episode  # noqa: F401
from tests.test_quota_episode_recovery import _consume
from tests.test_quota_staged import SID, _end, _stage
from tests.test_vibey_agent import _Harness


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_empty_trial_is_a_released_input_even_after_restart(episode, monkeypatch, restart, tmp_path):
    engine, _ = episode
    gate = _manager(engine)
    context, first = await _accept(gate, SID, "go")
    transcript = await _consume(engine, SID, first)
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    with engine.connect() as conn:
        trial = store.get_turn(conn, tid)["initial_delivery_id"]
    if restart:
        # Stop the process between acceptance and consumption. Read both the
        # global recovery candidate list and the exact Turn's pending inputs.
        engine.dispose()
        agent = _Harness(engine, tmp_path, "avibe", [], session_id=SID).agent
        assert SID in agent._sessions_with_unconsumed_inputs()
        pending, = agent._unconsumed_inputs(SID, turn_id=tid)
        assert pending[0] == trial and "Fixture0" in pending[1]
        for _ in range(2):
            assert await agent.recover_runtime_state() == []
        assert not agent._unconsumed_inputs(SID, turn_id=tid)
        assert SID not in agent._sessions_with_unconsumed_inputs()
    else:
        await _consume(engine, SID, tid)
    await _fail(gate, context, 1)
    engine.dispose()
    monkeypatch.setattr(agent_transcript, "INPUT_TYPES", ("user", "harness", "agent_initiated", "annotation"))
    inputs = [r.row_id for r in await transcript.load(SID) if r.kind == "input"]
    assert inputs.count(trial) == 1


@pytest.mark.asyncio
async def test_promoted_trial_keeps_acceptance_order_and_read_boundary(episode):
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "go")
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        old = messages_service.get_inbox_session(conn, SID)
    context, tid = await _accept(gate, SID)
    with engine.begin() as conn:
        mid = store.get_turn(conn, tid)["initial_delivery_id"]
        accepted = store.get_delivery(conn, mid)["materialized_at"]
        current = messages_service.get_inbox_session(conn, SID)
        assert (current["last_activity_at"], current["last_message_author"]) == (old["last_activity_at"], old["last_message_author"])
        messages_service.mark_session_read(conn, SID)
        assert store.record_turn_reply(conn, tid, "progress")
    await _fail(gate, context, 1, wrote=True)
    with engine.begin() as conn:
        rows = messages_service.list_session_messages(conn, session_id=SID, types=messages_service.TRANSCRIPT_TYPES)["messages"]
        assert [r["type"] for r in rows] == ["user", "notify", "harness", "notify"]
        assert rows[2]["id"] == mid and rows[2]["delivered_at"] == accepted
        messages_service.mark_session_read(conn, SID, until_message_id=mid)
        assert conn.scalar(select(messages.c.read_at).where(messages.c.id == rows[-1]["id"])) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ineligible", "missing_inbox", "transient", "overnight", "ordinary_expired", "ordinary_recent"])
async def test_push_debt_has_a_final_outcome(episode, monkeypatch, mode):
    engine, asks = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, SID, "start")
    with monkeypatch.context() as patch:
        patch.setattr(quota_episode, "publish", lambda *args: None)
        if mode.startswith("ordinary"):
            await _stage(context, tid)
            assert _end(gate, tid)["changed"]
        else:
            await _fail(gate, context, 0)
    key = f"quota_due:{tid}"
    with engine.connect() as conn:
        assert conn.scalar(select(state_meta.c.key).where(state_meta.c.key == key))
    if mode in ("overnight", "ordinary_expired", "ordinary_recent"):
        class Later(datetime):
            @classmethod
            def now(cls, tz=timezone.utc):
                return datetime.now(tz) + timedelta(seconds=3590 if mode == "ordinary_recent" else 7200)

        monkeypatch.setattr(quota_episode, "datetime", Later)
    if mode == "missing_inbox":
        monkeypatch.setattr(messages_service, "get_inbox_session", lambda conn, sid: None)
    if mode == "ineligible":
        monkeypatch.setattr(push, "maybe_notify_inbox_message", Mock(return_value=False))
    if mode == "transient":
        monkeypatch.setattr(push, "maybe_notify_inbox_message", Mock(side_effect=RuntimeError("try later")))
    await asyncio.to_thread(quota_episode.drain, engine, "", 0)
    with engine.connect() as conn:
        remains = conn.scalar(select(state_meta.c.key).where(state_meta.c.key == key))
        assert bool(remains) == (mode == "transient")
        if mode == "ineligible":
            assert quota_episode._read(conn, SID)["push"] == "ineligible"
    assert len(asks) == int(mode in ("overnight", "ordinary_recent"))
