"""Quota progress must be visible before the terminal result, and debt is not a second send."""

import asyncio
import time

import pytest
from sqlalchemy import select

from core import inbox_events, message_mirror, web_push_notifications as push
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from storage import messages_service, quota_episode
from storage.models import agent_events, messages, state_meta
from tests.test_quota_continuation import _evidence
from tests.test_quota_episode import _accept, _fail, _manager, episode  # noqa: F401
from tests.test_quota_episode_recovery import _notices
from tests.test_quota_staged import SID, _end, _stage


from vibe.authorization import instance_owner_context


def _rows(engine, sid):
    with engine.connect() as conn:
        return messages_service.list_session_messages(
            conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES,
            authorization_context=instance_owner_context(),
        )["messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["output", "tool_call"])
@pytest.mark.parametrize("sid", [SID, "ses_main"])
async def test_first_saved_progress_changes_live_anchor_and_reload_before_end(episode, monkeypatch, kind, sid):
    engine, asks = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "begin")
    await _fail(gate, context, 0)
    anchor = asks[0]["message_id"]
    context, tid = await _accept(gate, sid)
    events = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda topic, row: events.append((topic, row)))
    for step in range(2):
        await message_mirror.persist_agent_message_async(context, kind, f"step {step}", metadata={"turn_id": tid})
        engine.dispose()
        rows = _rows(engine, sid)
        assert rows[1]["id"] == anchor and rows[1]["text"] == "Fixture0 quota used up."
        assert rows[2]["text"] == "Continued by itself"
        assert [r["type"] for r in rows[3:]] == (["output"] * (step + 1) if kind == "output" else [])
    live = [r["id"] for name, r in events if name == "message.new"]
    assert live[0] == rows[2]["id"] and live.count(live[0]) == 1
    assert any(name == "message.updated" and r["id"] == anchor and r["text"] == "Fixture0 quota used up." for name, r in events)
    # Even when the provider has no output evidence, the trial was productive.
    await _fail(gate, context, 1)
    assert len(_notices(engine, sid)) == 2
    second, = set(_notices(engine, sid)) - {anchor}
    context, tid = await _accept(gate, sid)
    assert any(r["id"] == second and "continues by itself" in r["text"] for r in _rows(engine, sid))
    events.clear()
    await message_mirror.persist_agent_message_async(context, kind, "another attempt", metadata={"turn_id": tid})
    assert any(name == "message.updated" and r["id"] == second and r["text"] == "Fixture1 quota used up." for name, r in events)
    assert any(r["id"] == second and r["text"] == "Fixture1 quota used up." for r in _rows(engine, sid))
    assert [r["id"] for r in _rows(engine, sid) if r["type"] == "harness"] == [live[0]]
    assert not any(name == "message.new" and r["type"] == "harness" for name, r in events)


@pytest.mark.asyncio
async def test_first_interim_does_not_restore_the_waiting_preview(episode, monkeypatch):
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "begin")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    events = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda topic, row: events.append((topic, row)))
    await message_mirror.persist_agent_message_async(context, "interim", "checking", metadata={"turn_id": tid})
    with engine.connect() as conn:
        current = messages_service.get_inbox_session(conn, SID)["preview_text"]
    previews = [r["preview_text"] for name, r in events if name == "inbox.session.updated"]
    assert "continues by itself" not in current and previews and set(previews) == {current}


@pytest.mark.asyncio
@pytest.mark.parametrize("project", [True, False])
async def test_vibey_tool_without_a_duplicate_trace_promotes_before_end(episode, project):
    from core.agent_core.messages import ToolCallBlock
    from tests.test_quota_episode_recovery import _consume
    from tests.agent_core.fakes import assistant
    from tests.test_tool_activity_projection import _mark

    sid = "ses_main"  # The Bot and its accepted trial share the unscoped tool projection.
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, sid, "begin")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, sid)
    transcript = await _consume(engine, sid, tid)
    response = await transcript.append_response(
        sid, assistant("", calls=(ToolCallBlock("call", "read", {}),)), final=False, metadata=_mark(), turn_id=tid,
    )
    assert not any(r["type"] == "harness" for r in _rows(engine, sid))
    if project:
        await message_mirror.publish_tool_projection(context, response.row_id)
    else:
        source = {"version": 1, "response_id": response.row_id, "call_id": "call"}
        await message_mirror.persist_agent_message_async(context, "tool_call", "read", metadata={"tool_call_source": source})
    with engine.connect() as conn:
        assert not conn.scalar(select(agent_events.c.id).where(agent_events.c.turn_id == tid, agent_events.c.event_type == "tool_call"))
    assert [r["text"] for r in _rows(engine, sid) if r["type"] == "harness"] == ["Continued by itself"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["output", "tool_call"])
async def test_promotion_failure_does_not_lose_progress(episode, kind):
    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "begin")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER deny_label BEFORE UPDATE OF type ON messages WHEN NEW.type='harness' "
                             "BEGIN SELECT RAISE(ABORT, 'label unavailable'); END")
    await message_mirror.persist_agent_message_async(context, kind, "saved", metadata={"turn_id": tid})
    with engine.connect() as conn:
        if kind == "output":
            assert conn.scalar(select(messages.c.id).where(messages.c.content_text == "saved"))
        else:
            assert conn.scalar(select(agent_events.c.id).where(agent_events.c.turn_id == tid, agent_events.c.event_type == kind))


@pytest.mark.asyncio
async def test_many_saved_steps_reserve_one_progress_writer(episode, monkeypatch):
    from storage import agent_session_rows

    engine, _ = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "begin")
    await _fail(gate, context, 0)
    context, tid = await _accept(gate, SID)
    attempts = []
    reserve = agent_session_rows.try_reserve_write_lock

    def counted(conn):
        attempts.append(True)
        return reserve(conn)

    monkeypatch.setattr(agent_session_rows, "try_reserve_write_lock", counted)
    for step in range(12):
        await message_mirror.persist_agent_message_async(
            context, "tool_call" if step % 2 else "output", f"step {step}", metadata={"turn_id": tid},
        )
    assert len(attempts) == 1
    assert sum(r["type"] == "harness" for r in _rows(engine, SID)) == 1


@pytest.mark.asyncio
async def test_no_progress_end_refreshes_the_live_sentence(episode, monkeypatch):
    engine, asks = episode
    gate = _manager(engine)
    context, _ = await _accept(gate, SID, "begin")
    await _fail(gate, context, 0)
    _, tid = await _accept(gate, SID)
    events = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda topic, row: events.append((topic, row)))
    assert _end(gate, tid)["changed"]
    assert any(name == "message.updated" and r["id"] == asks[0]["message_id"] and r["text"] == "Fixture0 quota used up."
               for name, r in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", ["ses_main", SID])
async def test_drain_waits_then_remembers_alert_across_late_terminal(episode, sid):
    engine, asks = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, sid, "begin")
    mid = await _stage(context, tid)
    recovery = SessionDeliveryRecoveryHandler(gate)
    await asyncio.to_thread(recovery.scan, limit=10, occupied=frozenset())
    assert not asks and not _notices(engine, sid)
    await asyncio.to_thread(quota_episode.drain, engine, "", 0)
    assert [p["message_id"] for p in asks] == [mid]
    with engine.begin() as conn:
        assert messages_service.session_unread_summary(conn, sid)["unread_count"] == int(sid == "ses_main")
        messages_service.mark_session_read(conn, sid)
    assert _end(gate, tid, evidence=_evidence(backend="vibey"))["changed"]
    context, _ = await _accept(gate, sid)
    await _fail(gate, context, 1)
    assert [p["message_id"] for p in asks] == [mid]
    with engine.connect() as conn:
        assert not messages_service.session_unread_summary(conn, sid)["unread_count"]


@pytest.mark.asyncio
async def test_worker_waits_out_a_short_write_after_scheduling_push(episode, monkeypatch):
    engine, _ = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, SID, "begin")
    mid = await _stage(context, tid)
    scheduled = []
    loop = asyncio.get_running_loop()
    locked = asyncio.Event()
    with engine.connect() as blocker:
        def schedule(row, inbox):
            scheduled.append(row["id"])
            if len(scheduled) == 1:
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
                loop.call_soon_threadsafe(locked.set)
            return True

        monkeypatch.setattr(push, "maybe_notify_inbox_message", schedule)
        ending = asyncio.create_task(asyncio.to_thread(_end, gate, tid, evidence=_evidence(backend="vibey")))
        await asyncio.wait_for(locked.wait(), 3)
        await asyncio.sleep(0.04)
        blocker.rollback()
        assert (await ending)["changed"]
    await asyncio.to_thread(quota_episode.drain, engine, "", 0)
    assert scheduled == [mid]


@pytest.mark.asyncio
async def test_push_receipt_does_not_wait_for_a_writer_on_the_loop(episode, monkeypatch):
    engine, _ = episode
    gate = _manager(engine)
    context, tid = await _accept(gate, SID, "begin")
    await _stage(context, tid)
    with engine.connect() as blocker:
        loop = asyncio.get_running_loop()
        tick = loop.create_future()

        def schedule(row, inbox):
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            loop.call_soon(lambda: tick.set_result(time.monotonic()))
            return True

        monkeypatch.setattr(push, "maybe_notify_inbox_message", schedule)
        started = time.monotonic()
        assert _end(gate, tid, evidence=_evidence(backend="vibey"))["changed"]
        assert (await asyncio.wait_for(tick, 1)) - started < 1
        assert blocker.scalar(select(state_meta.c.key).where(state_meta.c.key == f"quota_due:{tid}"))
