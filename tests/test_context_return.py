"""B1 engine gate: isolated SQLite, fake providers, no callable operation."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import IntegrityError

from core.agent_core.ai.preview import preview_wire_request
from core.agent_core.ai.provider import Done, ModelEndpoint, ModelRequest
from core.agent_core.harness.context import compaction_payload, memo_item
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import AssistantMessage, Origin, ThinkingBlock, ToolCallBlock, UserMessage, text
from core.handlers import restore_points as service
from core.services.session_fork import reserve_forked_session
from core.session_turns import DeliveryRequest, SessionTurnManager
from storage import context_return, message_deliveries, messages_service, restore_points as store, sqlite_slimming
from storage.agent_transcript import SQLiteTranscriptStore
from storage.context_versions import PointError
from tests.agent_core.fakes import assistant
from tests.test_restore_points import _capture, _input, _save, engine, manager, session  # noqa: F401
from tests.test_session_delivery_fsm import _Controller, _context
from tests.test_vibey_agent import _Harness, _SCOPES, _insert_session, _owner_settled


@pytest.fixture
def transcript(engine, session):
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    return SQLiteTranscriptStore(engine)


async def _turn(engine, transcript, sid, label):
    await transcript.consume_input(sid, _input(engine, sid, label), UserMessage((text(label),)))
    return await transcript.append_response(sid, assistant("answer " + label), final=True)


async def _condense(transcript, sid, summary):
    view = context_view(await transcript.load(sid))
    checkpoint = compaction_payload(view, len(view.units) - 2, mode="normal", reason="threshold",
                                    checkpoint=summary, state=[], earlier_record=None, tokens_before=4000,
                                    threshold=1000, window=32000, summarizer=None, usage=None, mind=summary,
                                    memo=[memo_item(1, "one")], turn_inputs=[1])
    return await transcript.append_payload(sid, "compaction", checkpoint)


async def _view(transcript, sid):
    full = context_view(await transcript.load(sid))
    for read in (transcript.load_for_run, transcript.load_for_preview, transcript.load_for_run):
        view = context_view((await read(sid)).entries)
        assert view.messages == full.messages and view.compaction == full.compaction
    return full


async def test_nested_returns_condense_reopen_and_return_to_auto(engine, session, transcript, manager):
    async def back(pid):
        return await service._return_to_point(manager, session, pid, save_present=True)

    empty = _save(engine, session)
    await _turn(engine, transcript, session, "one")
    first = _save(engine, session)
    one = _capture(engine, session)
    await _turn(engine, transcript, session, "two")
    old = await _condense(transcript, session, "abandoned checkpoint")
    present = _capture(engine, session)
    receipt = await back(first)
    auto = receipt["saved_point_id"]
    assert auto and receipt["present_is_point"] and "abandoned" not in json.dumps(receipt)
    assert receipt["points"][0]["label_params"]["target"]["label"] == "saved"
    assert _capture(engine, session).id == one.id
    with engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM session_digests").first()
    assert (await _view(transcript, session)).compaction is None
    with pytest.raises(ValueError, match="active version"):
        await transcript.load_for_preview(session, context_seq=old.context_seq)
    reply = await _turn(engine, transcript, session, "branch")
    assert reply.context_seq == receipt["context_seq"] + 2
    checkpoint = await _condense(transcript, session, "branch checkpoint")
    assert (await _view(transcript, session)).compaction.row_id == checkpoint.row_id
    from storage.agent_runtime_transcript import read_runtime

    with engine.connect() as conn:
        assert not read_runtime(conn, session)[1]  # warm: certificate actually used
    branch = _capture(engine, session)
    second = await back(empty)
    assert second["saved_point_id"] and not (await _view(transcript, session)).messages
    assert not (await back(auto))["saved_point_id"]  # present already an exact point
    engine.dispose()
    cold = SQLiteTranscriptStore(engine)
    assert (await _view(cold, session)).compaction.row_id == old.row_id
    assert _capture(engine, session).id == present.id
    with engine.connect() as conn:
        assert "abandoned checkpoint" in str(conn.exec_driver_sql("SELECT * FROM session_digests").one())
    assert not (await back(second["saved_point_id"]))["saved_point_id"]
    assert _capture(engine, session).id == branch.id
    assert (await _view(cold, session)).compaction.row_id == checkpoint.row_id


async def test_fork_cuts_outlive_returns_and_last_label_gc(engine, session, transcript):
    from core.vibe_agents import VibeAgentStore

    agents = VibeAgentStore(Path(engine.url.database))
    try:
        agents.create(name="vibey", backend="vibey")
    finally:
        agents.close()

    def fork(sid):
        return reserve_forked_session(source_session_id=sid, db_path=Path(engine.url.database)).session_id

    await _turn(engine, transcript, session, "one")
    first = _save(engine, session)
    one = _capture(engine, session)
    await _turn(engine, transcript, session, "two")
    before = fork(session)
    event = context_return.switch(engine, session, first, save_present=True)
    after = fork(session)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET native_session_id=id WHERE id=?", (after,))
    descendant = fork(after)
    with engine.begin() as conn:
        store.remove(conn, session, first)
    store.maintain(engine)  # 4-A deleted every unlabelled version. Active + fork roots must survive.
    assert _capture(engine, session).id == one.id
    present = event["saved_point_id"]
    context_return.switch(engine, session, present, save_present=False)
    with engine.begin() as conn:
        store.remove(conn, session, present)
        store.set_enabled(conn, False)
    store.maintain(engine)
    sqlite_slimming.run_slim(engine, compact=False)
    engine.dispose()
    with engine.connect() as conn:
        assert not store.points(conn, session)
        assert conn.exec_driver_sql("SELECT count(*) FROM context_versions").scalar() == 2
    assert (await _view(transcript, before)).messages == (await _view(transcript, session)).messages
    assert len((await _view(transcript, before)).messages) == 4
    for sid in (after, descendant):
        assert len((await _view(transcript, sid)).messages) == 2
    await _turn(engine, transcript, descendant, "branch")
    assert len((await _view(transcript, descendant)).messages) == 4
    assert len((await _view(transcript, after)).messages) == 2


@pytest.mark.parametrize(("provider", "protocol", "signature", "proof"), [
    ("anthropic", "anthropic", "signed-proof", b"signed-proof"),
    ("openai", "openai_responses", '{"type":"reasoning","id":"rs_1","encrypted_content":"opaque"}', b"opaque"),
    ("google", "google", "b3BhcXVl", b"b3BhcXVl"),
])
async def test_signed_wire_exact_after_return(engine, session, transcript, provider, protocol, signature, proof):
    origin = Origin(provider, protocol, "fixture")
    endpoint = ModelEndpoint(protocol, "http://model.invalid", origin.model, "", provider=provider)

    async def wire():
        view = await _view(transcript, session)
        request = ModelRequest(endpoint=endpoint, system="same", tools=(), max_tokens=256, cache="none",
                               messages=view.messages)
        return (await preview_wire_request(request, gateway=True)).body

    await transcript.consume_input(session, _input(engine, session, "go"), UserMessage((text("go"),)))
    await transcript.append_response(session, AssistantMessage(
        (ThinkingBlock("think", signature), text("ok")), origin, "stop",
    ), final=True)
    before = await wire()
    assert proof in before
    pid = _save(engine, session)
    await _turn(engine, transcript, session, "not here")
    context_return.switch(engine, session, pid, save_present=False)
    assert await wire() == before


async def test_caps_pin_before_evict_and_rollback_after_event(engine, session, transcript, monkeypatch):
    monkeypatch.setattr(store, "MAX_POINTS", 2)
    manual = _save(engine, session)
    await _turn(engine, transcript, session, "one")
    oldest = _save(engine, session, kind="auto_before_edit")
    one = _capture(engine, session)
    await _turn(engine, transcript, session, "two")
    two = _capture(engine, session)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER crash BEFORE INSERT ON restore_points "
                             "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
    with pytest.raises(IntegrityError, match="interrupted"):
        context_return.switch(engine, session, oldest, save_present=True)
    engine.dispose()
    assert _capture(engine, session) == two
    with engine.begin() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM context_roots").first()
        assert [p["id"] for p in store.points(conn, session)] == [oldest, manual]
        conn.exec_driver_sql("DROP TRIGGER crash")
    receipt = context_return.switch(engine, session, oldest, save_present=True)
    assert [p["id"] for p in receipt["points"]] == [receipt["saved_point_id"], manual]
    assert not receipt["present_is_point"]
    store.maintain(engine)
    assert _capture(engine, session).id == one.id


async def test_no_dispatch_busy_and_stale(engine, session, transcript, manager, monkeypatch):
    pid = _save(engine, session)
    data = {"session_id": session, "action": "return", "payload": {"point_id": pid, "save_present": True},
            "language": "zh", "caller": {"kind": "local"}}
    assert (await service.handle(manager, data))["code"] == "invalid_payload"

    async def back():
        return await service._return_to_point(manager, session, pid, save_present=True)

    owner = manager.in_flight[session] = object()
    with pytest.raises(PointError, match="busy"):
        await back()
    assert manager.in_flight.pop(session) is owner
    async with manager.controller.agent_service.agents["vibey"]._held(session):
        with pytest.raises(PointError, match="busy"):
            await asyncio.wait_for(back(), 1)
    original = context_return.capture

    def race(conn, sid):
        result = original(conn, sid)
        with engine.begin() as competitor:
            store.rename(competitor, sid, pid, "changed")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(context_return, "capture", race)
        with pytest.raises(PointError, match="stale_head"):
            await back()
    assert not manager._resetting_conversations and not manager._point_writers
    assert not (await transcript.load(session))
    await _turn(engine, transcript, session, "one")
    await transcript.append_response(session, assistant("", calls=(ToolCallBlock("id", "read"),)), final=False)
    with pytest.raises(PointError, match="busy"):
        await back()
    manager._resume_post_terminal.assert_awaited_with(session)


@pytest.fixture
def bot(engine, session, tmp_path):
    sid = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES["avibe"])
        store.set_enabled(conn, True)
    controller = _Controller()
    controller.note_session_tokens = Mock()
    controller.agent_service.agents["vibey"] = _Harness(engine, tmp_path, "avibe", [], session_id=sid).agent

    def build(target):
        context = _context(target)
        context.platform_specific["agent_session_target"]["agent_backend"] = "vibey"
        return context

    turns = SessionTurnManager(controller, build_context=build)
    turns._engine = engine
    return turns, sid


@pytest.mark.parametrize("failure", [False, True])
async def test_bot_queue_before_during_switch_and_cancellation(engine, transcript, bot, monkeypatch, failure):
    turns, sid = bot
    await _turn(engine, transcript, sid, "kept")
    pid = _save(engine, sid)
    await _turn(engine, transcript, sid, "discarded")
    starts = []

    async def start(target, context, content, **kwargs):
        starts.append((target, content, context_view(await transcript.load(sid)).messages))

    turns._run = start
    queued = await turns.deliver(DeliveryRequest(session_id=sid, priority="p3", content="first", admission_only=True))
    assert queued.state == "queued"
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = context_return.switch

    def hold(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        if failure:
            raise PointError("stale_head")
        return original(*args, **kwargs)

    monkeypatch.setattr(context_return, "switch", hold)
    task = asyncio.create_task(service._return_to_point(turns, sid, pid, save_present=True))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not await turns.drain_delivery_queue(sid)
        for source, priority in (("watch", "p0"), ("task", "p1")):
            delivered = await turns.deliver(DeliveryRequest(session_id=sid, priority=priority, content=source,
                                            author="harness", source="harness", message_type="harness"))
            assert delivered.state == "queued"
        if not failure:
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()
        assert not starts and sid in turns._resetting_conversations
    finally:
        release.set()
        with pytest.raises(PointError if failure else asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert not turns._resetting_conversations and not turns._point_writers
    assert starts and starts[0][:2] == (sid, "first") and len(starts[0][2]) == (4 if failure else 2)
    with engine.connect() as conn:
        assert [row["dispatch_text"] for row in message_deliveries.list_queued(conn, sid)] == ["watch", "task"]
    turns.controller.command_handler.handle_stop.assert_not_called()
    if failure:
        turns.controller.note_session_tokens.assert_not_called()
    else:
        assert turns.controller.note_session_tokens.call_args.kwargs == {"total": 0}


async def test_reset_wait_timeout_and_handoff(bot):
    turns, sid = bot
    writer = turns._point_writers[sid] = asyncio.Event()
    turns.POINT_WRITER_WAIT_SECONDS = 0.01
    result = await turns.reset_bot_conversation(sid, notice="reset")
    assert result == {"ok": False, "session_id": sid, "code": "session_reset_point_busy"}
    assert not writer.is_set()
    turns.POINT_WRITER_WAIT_SECONDS = 3
    reset = asyncio.create_task(turns.reset_bot_conversation(sid, notice="reset"))
    await asyncio.sleep(0)
    assert not reset.done()
    turns._point_writers.pop(sid).set()
    assert (await reset)["ok"]


async def test_late_display_only_messages_and_replayed_bot_reset(engine, bot, transcript):
    turns, sid = bot
    assert (await turns.reset_bot_conversation(sid, notice="first"))["ok"]
    pid = _save(engine, sid)
    original = _capture(engine, sid)
    await _turn(engine, transcript, sid, "old")
    await service._return_to_point(turns, sid, pid, save_present=True)
    assert (await _view(transcript, sid)).reset_answered  # no stale 'nothing said before' hint
    before = _capture(engine, sid)
    assert before.id == original.id
    with engine.begin() as conn:
        row = messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
                                      message_type="notify", text="late", metadata={"_context_epoch": "forged"})
        conn.exec_driver_sql("UPDATE messages SET created_at='1990' WHERE id=?", (row["id"],))
    with pytest.raises(PointError, match="stale_head"):
        _save(engine, sid, version=before)
    document = json.loads(_capture(engine, sid).body)
    assert document["display"] == [row["id"], *json.loads(original.body)["display"]]
    assert row["metadata"] == {"_context_epoch": "forged"}  # ignored, not an authority or a stamp
    saved = _save(engine, sid)
    context_return.switch(engine, sid, pid, save_present=True)
    assert _capture(engine, sid).id == original.id
    context_return.switch(engine, sid, saved, save_present=False)
    assert json.loads(_capture(engine, sid).body)["display"] == document["display"]


async def test_recovery_refusals_cold_clocks_and_legacy_memo(engine, session, transcript):
    from core.agent_core.harness.context import last_anchor
    from tests.test_agent_runtime_transcript import _cache, _checkpoint
    from tests.test_agent_transcript import _assistant, _tool_result

    await _turn(engine, transcript, session, "typed before v4")
    mid = _input(engine, session, "retained")
    entry = await transcript.consume_input(session, mid, UserMessage((text("retained"),)))
    await transcript.append_response(session, _assistant("anchor"), final=True, request={"tokens": 70},
                                     cache=_cache(10, entry.context_seq))
    await _checkpoint(transcript, entry.context_seq, session=session, legacy=True)
    rows = (await transcript.load_for_run(session)).entries
    assert last_anchor(rows, context_view(rows))
    point = _save(engine, session)
    await _turn(engine, transcript, session, "abandoned")
    await transcript.append_response(session, _assistant("call", call_id="same"), final=False)
    old = await transcript.append_tool_result(session, _tool_result("same", "old"), details={})
    await transcript.append_payload(session, "replay_refusal", {
        "version": 1, "source_identity": "route", "payloads": ["signature"],
    })
    context_return.switch(engine, session, point, save_present=False)
    runtime = await transcript.load_for_run(session)
    restored = context_view(runtime.entries)
    assert restored.opaque_refused == {("route", "signature")}
    assert not last_anchor(runtime.entries, restored)
    assert not runtime.response_clocks and not runtime.cache_records and not await transcript.load_cache_attempts(session)
    assert [row.payload["saved_input"]["typed"] for row in runtime.entries if row.kind == "input"] == [
        "typed before v4", "retained",
    ]
    assert restored.messages == context_view(rows).messages
    await _turn(engine, transcript, session, "new")
    await transcript.append_response(session, _assistant("call again", call_id="same"), final=False)
    engine.dispose()
    cold = SQLiteTranscriptStore(engine)
    new = await cold.append_tool_result(session, _tool_result("same", "fresh"), details={})
    assert new.row_id != old.row_id
    assert (await _view(cold, session)).messages[-1] == new.message


async def test_carry_snapshot_does_not_reapply_old_edges(engine, session, transcript):
    from tests.test_carry_members import IDS, _batch

    sid = "ses_authority"
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES["avibe"])
        _batch(conn, ["failed input", "other"], [[], []])
    await transcript.consume_input(sid, IDS[0], UserMessage((text("failed input"),)))
    with pytest.raises(PointError, match="busy"):
        _capture(engine, sid)
    with engine.begin() as conn:
        message_deliveries.terminalize_turn(conn, "turn", outcome="failed", settled_by="terminal_result",
                                          evidence_kind="terminal_result", evidence={"output_provenance": {"error_kind": "server"}})
    runtime = await transcript.load_for_run(sid)
    assert runtime.carry_projection and not context_view(runtime.entries).messages
    pid = _save(engine, sid)
    await _turn(engine, transcript, sid, "later")
    context_return.switch(engine, sid, pid, save_present=False)
    runtime = await transcript.load_for_run(sid)
    assert not runtime.carry_projection and not context_view(runtime.entries).messages
    with engine.connect() as conn:
        assert {row["id"] for row in message_deliveries.list_queued(conn, sid)} == {i + "~carry" for i in IDS}


async def test_slim_and_retention_cannot_break_active_suffix(engine, session, transcript):
    from datetime import datetime, timezone

    from storage.agent_events_retention import run_retention

    pid = _save(engine, session)
    context_return.switch(engine, session, pid, save_present=False)
    await _turn(engine, transcript, session, "suffix")
    proof = "live-proof" * 100
    await transcript.append_response(session, AssistantMessage(
        (ThinkingBlock("think", proof), text("ok")), Origin("anthropic", "anthropic", "fixture"), "stop",
    ), final=True)
    before = _capture(engine, session)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (session,))
        store.remove(conn, session, pid)
    store.maintain(engine)
    run_retention(engine, retention_days=1, now=datetime(2099, 1, 1, tzinfo=timezone.utc))
    sqlite_slimming.run_slim(engine, compact=False)
    assert proof.encode() in before.body and _capture(engine, session).id == before.id


@pytest.mark.parametrize("source", ["scheduled task reminders", "watch delivered"])
async def test_permanent_bot_next_request_after_return(engine, session, tmp_path, source):
    from core.agent_input import AgentInputMetadata
    from tests.test_bot_conversation_reset import _wire_bytes

    sid = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES["avibe"])
        store.set_enabled(conn, True)
    harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant(s))] for s in ("kept", "lost", "new")], session_id=sid)
    controller = _Controller()
    controller.agent_service.agents["vibey"] = harness.agent
    turns = SessionTurnManager(controller, build_context=_context)
    turns._engine = engine

    async def send(body):
        request = harness.request(body)
        await harness.agent.handle_message(request)
        _owner_settled(engine, request)

    await send("first turn")
    pid = _save(engine, sid)
    await send("second turn")
    await service._return_to_point(turns, sid, pid, save_present=True)
    await send(AgentInputMetadata(harness_source=source).render("after return", harness.controller.config))
    first, _, new = harness.provider.requests
    assert new.system == first.system
    body = _wire_bytes(new)
    assert b"first turn" in body and source.encode() in body and b"after return" in body
    assert b"second turn" not in body and b"conversation reset by the user" not in body
    assert b"<environment>" in repr(new.messages[-1]).encode()


def test_hard_delete_releases_only_unreferenced_empty_session(engine, session, transcript):
    from sqlalchemy import select
    from storage.models import agent_sessions
    from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows

    pid = _save(engine, session)
    context_return.switch(engine, session, pid, save_present=False)
    with engine.begin() as conn:
        store.remove(conn, session, pid)
        store.set_enabled(conn, False)
        query = select(agent_sessions.c.id).where(agent_sessions.c.id == session)
        _delete_agent_session_rows(conn, query, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None)
        assert not conn.exec_driver_sql("SELECT 1 FROM context_roots").first()
        assert not conn.exec_driver_sql("SELECT 1 FROM context_versions").first()
        assert conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one() == 0
