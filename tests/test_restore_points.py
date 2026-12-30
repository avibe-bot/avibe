"""Restore points own a private copy, not a cut in mutable transcript storage."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alembic import command
import httpx
import pytest
from sqlalchemy import select

from core.agent_core.agent.loop import Agent
from core.agent_core.harness.context import compaction_payload, memo_item
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ImageBlock, ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.handlers import restore_points as service
from core.internal_server import create_app
from core.session_turns import SessionTurnManager
from modules.agents.vibey.media import MediaSnapshots
from storage import messages_service, migrations, restore_points as store, sqlite_slimming
from storage.agent_transcript import SQLiteTranscriptStore
from storage.context_versions import PointError, _PENDING_DELIVERY, _PENDING_INPUT, _RECOVERING, capture, decode
from storage.models import agent_sessions, messages
from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows
from tests.agent_core.fakes import SELECTION, FakeJobHost, FakeModelRouter, FakeTool, ScriptedProvider, assistant
from tests.test_payload_blobs import _compact_event_row
from tests.test_source_filter_log import _client
from tests.test_vibey_agent import _Harness, _SCOPES, _insert_session, _owner_settled, engine, session  # noqa: F401


def test_migration_upgrade_downgrade_and_indexed_eviction(tmp_path):
    from storage.context_boundary import _SEEK
    from storage.db import create_sqlite_engine

    path = tmp_path / "vibe.sqlite"
    previous, current = "20261209_0110", "20261213_0112"
    migrations.run_migrations(path, revision=previous)
    assert migrations.preflight_database(path, revision=current).backup_omitted
    migrations.run_migrations(path, revision=current)
    config = migrations.alembic_config(path)
    db = create_sqlite_engine(path)
    with db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO context_versions VALUES ('v',x'00',1)")
        conn.exec_driver_sql("INSERT INTO restore_points VALUES ('p','s','v','manual','test','now')")
        conn.exec_driver_sql("INSERT INTO restore_point_budget VALUES (1,1025,'','')")
        conn.exec_driver_sql("INSERT INTO context_roots VALUES ('s','v','evt','s')")
        for query, params in ((store._OLDEST, ("auto_before_edit", "incoming")),
                              (_SEEK + "AND context_seq<=? ORDER BY context_seq DESC LIMIT 1", ("s", 3)),
                              ("SELECT 1 FROM context_roots WHERE version_id=? LIMIT 1", ("v",)),
                              ("SELECT 1 FROM context_roots WHERE source_id=? LIMIT 1", ("s",)),
                              ("SELECT 1 FROM restore_points WHERE version_id=? LIMIT 1", ("v",)),
                              ("SELECT id FROM context_versions WHERE id>? ORDER BY id LIMIT 64", ("",)),
                              (store._LIST, ("s", 20)), (store._LABEL_PAGE, ("", 64)),
                              (store._ROOT_PAGE, ("", 64)), (_PENDING_DELIVERY, ("s", *_RECOVERING)),
                              ("SELECT revision FROM context_display_heads WHERE session_id=?", ("s",)),
                              (str(_PENDING_INPUT), {"sid": "s"})):
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query, params))
            assert "SEARCH" in plan and "SCAN " not in plan and "TEMP B-TREE" not in plan
    command.downgrade(config, "20261213_0111")
    with db.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name IN "
                                        "('context_roots','context_message_epochs','context_display_heads')").first()
        assert conn.exec_driver_sql("SELECT id FROM restore_points").scalar_one() == "p"
    command.upgrade(config, current)
    command.downgrade(config, previous)
    with db.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name IN "
                                        "('restore_points','context_versions','restore_point_budget')").first()
    command.upgrade(config, current)
    with db.begin() as conn:
        conn.exec_driver_sql("DROP TABLE restore_points")
    command.downgrade(config, previous)
    db.dispose()


def _input(engine, sid, value):
    with engine.begin() as conn:
        return messages_service.append(conn, session_id=sid, scope_id=_SCOPES["avibe"], platform="avibe",
                                       author="user", message_type="user", text=value)["id"]


def _capture(engine, sid):
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        return capture(conn, sid)


def _save(engine, sid, *, kind="manual", version=None):
    version = version or _capture(engine, sid)
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        return store.save(conn, sid, version, kind=kind, label="saved")


async def test_no_point_dry_tick_matches_master_in_both_modes(engine, session, tmp_path):
    # Measured on an independent master checkout at 787bff5d18. Includes the
    # system, tool declaration, messages, cache breakpoints and thread plan.
    expected = "9508d935c151dba2806b4d981cd795e482e67f088ed550678f3e6151463ba520"
    transcript = SQLiteTranscriptStore(engine)
    mid = _input(engine, session, "ordinary input")
    await transcript.consume_input(session, mid, UserMessage((text("ordinary input"),)))
    await transcript.append_response(session, assistant("reply"), final=True)
    probe = Agent(session_id=session, models=FakeModelRouter(ScriptedProvider([])), tools=(FakeTool(),), hooks=(),
                  store=transcript, jobs=FakeJobHost(), cwd=str(tmp_path), system="ordinary system")
    for enabled in (False, True):
        with engine.begin() as conn:
            store.set_enabled(conn, enabled)
        preview = await probe.dry_tick(selected=SELECTION)
        assert hashlib.sha256(preview.wire.body).hexdigest() == expected
    # Corrupt optional storage must not poison startup or ordinary request projection.
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE context_versions")
    assert migrations.background_tables_ready()
    assert hashlib.sha256((await probe.dry_tick(selected=SELECTION)).wire.body).hexdigest() == expected


async def test_effective_copy_round_trips_exact_dry_wire_and_survives_online_slim(engine, session, tmp_path):
    transcript = SQLiteTranscriptStore(engine)
    snapshots = MediaSnapshots(engine, tmp_path / "images")
    token = await snapshots.snapshot(b"image bytes", "image/png", session_id=session)
    mid = _input(engine, session, "typed only")
    await transcript.consume_input(session, mid, UserMessage((text("environment + typed only"), ImageBlock("image/png", token))))
    calls = (ToolCallBlock("a", "read", {"z": 1, "a": 2}, native_id="native", signature="tool proof"),
             ToolCallBlock("b", "echo"))
    signature = "private" * 100
    response = replace(assistant("", calls=calls), content=(ThinkingBlock("thought", signature),
                       ThinkingBlock("", "redacted", redacted=True), *calls))
    reply = await transcript.append_response(session, response, final=False, metadata={
        "hosted_call_unretained": True, "hosted_render_epoch": 2, "hosted_render_rule": 3,
        "hosted_render_omitted": ["earlier"],
    })
    with pytest.raises(PointError, match="busy"):
        _capture(engine, session)
    details = {"skills": [{"name": "fixture"}]}
    result = await transcript.append_tool_result(session, ToolResultMessage("b", "echo", (text("old"),)), details=details)
    other = await transcript.append_tool_result(session, ToolResultMessage("a", "read", (text("abc" * 1500),)), details={})
    await transcript.append_payload(session, "context_edit", {"version": 1, "target_event_id": result.row_id,
                                    "replacement": {"text": "edited"}, "reason": "fit_tool_result"})
    await transcript.append_payload(session, "agent_state", {"version": 1, "state": {"hook": 42}})
    view = context_view(await transcript.load(session))
    checkpoint = compaction_payload(view, 1, mode="normal", reason="threshold", checkpoint="now", state=["environment"],
                                    earlier_record=None, tokens_before=4000, threshold=1000, window=32000,
                                    summarizer=None, usage=None, mind="mind", memo=[memo_item(1, "typed only")], turn_inputs=[1])
    await transcript.append_payload(session, "compaction", checkpoint)
    with engine.begin() as conn:
        _compact_event_row(conn, other.row_id)
    probe = Agent(session_id=session, models=FakeModelRouter(ScriptedProvider([])), tools=(), hooks=(), store=transcript,
                  jobs=FakeJobHost(), cwd=str(tmp_path), system="fixture system")
    # Compare detached previews on both sides: an unbounded live preview
    # additionally plans an Anthropic continuation, which is Session-owned.
    baseline = await probe.dry_tick(selected=SELECTION, media_loader=snapshots,
                                    entries=(await transcript.load_for_preview(session)).entries)
    assert baseline.wire and signature.encode() in baseline.wire.body
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    before = context_view((await transcript.load_for_preview(session)).entries)
    pid = _save(engine, session)
    with engine.begin() as conn:
        vid, body = conn.exec_driver_sql("SELECT v.id,v.body FROM context_versions v JOIN restore_points p "
                                        "ON v.id=p.version_id WHERE p.id=?", (pid,)).one()
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="archived"))
    sqlite_slimming.run_slim(engine, compact=False)
    with engine.connect() as conn:
        assert signature not in "".join(conn.scalars(select(messages.c.content_json).where(messages.c.session_id == session)))
        assert conn.exec_driver_sql("SELECT body FROM context_versions WHERE id=?", (vid,)).scalar_one() == body
    document, restored = decode(vid, body)
    assert document["compaction"]["payload"] == checkpoint
    projected = context_view(restored)
    assert projected.state == {"hook": 42}
    assert projected.edited == {result.row_id} and not projected.cleared
    assert projected.compaction.created_at == before.compaction.created_at is not None
    assistant_row, _, tool = [entry for entry, _ in projected.units[-1].entries]
    assert tool.payload["details"] == details
    assert tool.created_at == before.units[-1].entries[-1][0].created_at is not None
    msg = assistant_row.message
    assert msg.hosted_call_unretained and msg.transcript_row_id == reply.row_id
    assert (msg.hosted_render_epoch, msg.hosted_render_rule, msg.hosted_render_omitted) == (2, 3, ("earlier",))
    assert document["units"][0][0]["input"] == {"type": "user", "typed": "typed only"}
    assert document["display"] == [mid] and token in document["media"]
    group = document["units"][1]
    assert [item["message"]["tool_call_id"] for item in group[1:]] == ["a", "b"]
    assert group[-1]["message"]["content"][0]["text"] == "edited"
    after = await probe.dry_tick(entries=restored, selected=SELECTION, media_loader=snapshots)
    assert after.request.messages == baseline.request.messages
    assert after.wire.body == baseline.wire.body
    # Now switch in place after the original signatures were removed. Force
    # another slim after deleting the only label and clearing open connections.
    from storage.context_return import switch

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='active' WHERE id=?", (session,))
    switch(engine, session, pid, save_present=False)
    with engine.begin() as conn:
        store.remove(conn, session, pid)
    store.maintain(engine)
    sqlite_slimming.run_slim(engine, compact=False)
    engine.dispose()
    assert _capture(engine, session).id == vid
    replay = await probe.dry_tick(selected=SELECTION, media_loader=snapshots,
                                  entries=(await transcript.load_for_preview(session)).entries)
    assert replay.wire.body == baseline.wire.body


@pytest.mark.parametrize("legacy_answered", [False, True])
async def test_refused_input_after_upgrade_restart_older_writer_and_return(engine, session, tmp_path, legacy_answered):
    from core.agent_core.ai.provider import Done
    from storage.context_return import switch
    from tests.agent_core.fakes import input_row

    transcript = SQLiteTranscriptStore(engine)
    original = UserMessage((text("the old message"),))
    mid = _input(engine, session, "the old message")
    await transcript.consume_input(session, mid, original)
    await transcript.append_response(session, assistant("", stop_reason="refusal"), final=True)
    if legacy_answered:
        await transcript.append_response(session, assistant("answer under old version"), final=True)
    provider = ScriptedProvider([[Done(assistant("new answer"))]])
    agent = Agent(session_id=session, models=FakeModelRouter(provider), tools=(), hooks=(), store=transcript,
                  jobs=FakeJobHost(), cwd=str(tmp_path))
    question = input_row(_input(engine, session, "next question"), "next question")
    events = [event async for event in agent.run(question, turn_id="fresh")]
    assert events[-1].reason == "completed"
    expected = original if legacy_answered else UserMessage((text(
        "[A message was left out here: the provider refused to answer it.]"),))
    assert provider.requests[0].messages[0] == expected
    with engine.begin() as conn:
        store.set_enabled(conn, True)
        content = conn.scalars(select(messages.c.content_json).where(messages.c.session_id == session)).all()
        assert "refusal_omitted" not in "".join(content)
    engine.dispose()
    restarted = SQLiteTranscriptStore(engine)
    assert context_view((await restarted.load_for_run(session)).entries).messages[0] == expected
    # A writer with no knowledge of the new response annotation leaves the prior one intact.
    await restarted.append_response(session, assistant("answer after downgrade"), final=True)
    version = _capture(engine, session)
    _, entries = decode(version.id, version.body)
    assert entries[0].message == original
    assert context_view(entries).messages[0] == expected
    pid = _save(engine, session, version=version)
    await restarted.consume_input(session, _input(engine, session, "later"), UserMessage((text("later"),)))
    switch(engine, session, pid, save_present=False)
    restored = (await SQLiteTranscriptStore(engine).load_for_run(session)).entries
    assert context_view(restored).messages[0] == expected
    assert context_view(restored, originals=True).messages[0] == original


@pytest.mark.parametrize("phase", ["pending", "after_tool", "new_turn"])
async def test_refusal_recovery_survives_a_cold_same_turn_resume(engine, session, tmp_path, phase):
    """A cold adapter must neither replay the unchanged retry nor earn another substitution."""
    from core.agent_core.ai.provider import Done, ProviderError
    from tests.agent_core.fakes import input_row

    def run_with(provider):
        return Agent(session_id=session, models=FakeModelRouter(provider), tools=(), hooks=(),
                     store=SQLiteTranscriptStore(engine), jobs=FakeJobHost(), cwd=str(tmp_path))

    store = SQLiteTranscriptStore(engine)
    await store.consume_input(session, _input(engine, session, "known"), UserMessage((text("known"),)))
    await store.append_response(session, assistant(calls=[ToolCallBlock("a", "echo")]), final=False)
    await store.append_tool_result(session, ToolResultMessage("a", "echo", (text("first batch"),)), details={})
    question = input_row(_input(engine, session, "my question"), "my question")
    refused = [Done(assistant("", stop_reason="refusal"))]
    tool = [Done(assistant(calls=[ToolCallBlock("b", "echo")]))]
    # A cut with no committed reply, either on the substitution or on the next tool's result.
    cut = [ProviderError("server", "shutdown", False, continuable=True, pending_input_retry=True)]
    first = ScriptedProvider([refused, refused, *([tool] if phase == "after_tool" else []), cut])
    events = [event async for event in run_with(first).run(question, turn_id="original")]
    assert events[-1].reason == "error"
    events_before = events[-1].cause
    assert len(first.requests) == (4 if phase == "after_tool" else 3)
    engine.dispose()
    provider = ScriptedProvider([refused, refused, [Done(assistant("unexpected recovery"))]])
    turn_id = "fresh" if phase == "new_turn" else "original"
    events = [event async for event in run_with(provider).resume(question, turn_id=turn_id)]
    assert len(provider.requests) == {"pending": 1, "after_tool": 2, "new_turn": 3}[phase]
    assert provider.requests[0].messages == first.requests[-1].messages
    assert events[-1].reason == ("completed" if phase == "new_turn" else "error")
    if phase == "pending":
        assert not any((events_before.continuable, events_before.pending_input_retry))
        rows = (await SQLiteTranscriptStore(engine).load_for_run(session)).entries
        assert rows[-1].message.refusal_omitted == (question.message_id,)
        assert "my question" not in repr(context_view(rows).messages)


@pytest.mark.parametrize("tool", [False, True])
async def test_cold_resume_of_signed_refusal_needs_no_new_input(engine, session, tmp_path, tool):
    """The old persisted recovery decision alone must suffice; do not rerun a terminal Turn."""
    from core.agent_core.ai.anthropic import AnthropicAdapter
    from core.agent_core.ai.provider import Done, ProviderError
    from tests.agent_core.ai.test_hosted_pause_turn import _response, _text
    from tests.agent_core.fakes import input_row

    def agent(provider):
        return Agent(session_id=session, models=FakeModelRouter(provider), tools=(FakeTool(),), hooks=(),
                     store=SQLiteTranscriptStore(engine), jobs=FakeJobHost(), cwd=str(tmp_path))

    question = input_row(_input(engine, session, "original"), "original")
    refused = [Done(replace(assistant("", stop_reason="refusal"), content=(ThinkingBlock("", "signed"),)))]
    prefix = [[Done(assistant("", calls=[ToolCallBlock("a", "echo")]))]] if tool else []
    old = ScriptedProvider([*prefix, refused, refused, [ProviderError("server", "shutdown", False)]])
    before = [e async for e in agent(old).run(question, turn_id="pending")]
    assert before[-1].reason == "error" and len(old.requests) == len(prefix) + 3
    assert old.requests[-3].messages == old.requests[-2].messages
    engine.dispose()
    sent = []

    def handle(request):
        sent.append(json.loads(request.content)["messages"])
        return httpx.Response(200, text=_response(_text("back"), stop_reason="end_turn", input_tokens=10, output_tokens=1))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        cold = agent(AnthropicAdapter(client))
        after = [e async for e in cold.resume(question, turn_id="pending")]
    assert after[-1].reason == "completed"
    (messages_sent,) = sent
    assert messages_sent[-1]["role"] == "user" and "left out" in repr(messages_sent[-1])
    if tool:
        user, call, result = messages_sent
        assert "original" in repr(user)
        assert call["content"][0]["id"] == result["content"][0]["tool_use_id"] == "a"
        assert "tool result" not in repr(result)
    else:
        assert len(messages_sent) == 1 and "original" not in repr(messages_sent)
    original, *_, refusal, reply = (await SQLiteTranscriptStore(engine).load_for_run(session)).entries
    assert original.message == question.message and refusal.message.content == (ThinkingBlock("", "signed"),)
    assert reply.message.content == (text("back"),)


async def test_legacy_hosted_omission_preserves_signed_successor_wire(engine, session):
    from core.agent_core.ai.preview import preview_wire_request
    from core.agent_core.ai.provider import ModelEndpoint, ModelRequest
    from core.agent_core.messages import AssistantMessage, HostedAction, HostedRecord, HostedSummary, Origin
    from tests.agent_core.ai.test_hosted_transform import SOURCE, _hosted

    transcript = SQLiteTranscriptStore(engine)
    await transcript.consume_input(session, _input(engine, session, "go"), UserMessage((text("go"),)))
    origin = Origin("anthropic", "anthropic", "claude-opus-5-5")
    pending = _hosted("pending", "web_search", HostedAction("search", queries=("q",)), HostedRecord(status="pending"))
    first = await transcript.append_response(session, AssistantMessage(
        (ThinkingBlock("", "opaque", redacted=True), ToolCallBlock("client", "read"), pending),
        origin, "tool_use", hosted_summary=HostedSummary(), source_identity="identity",
    ), final=False)
    tool = await transcript.append_tool_result(session, ToolResultMessage("client", "read", (text("old"),)), details={})
    await transcript.append_payload(session, "context_edit", {"version": 1, "target_event_id": tool.row_id,
                                    "replacement": {"text": "cleared"}, "reason": "clear_old_tool_result"})
    await transcript.append_response(session, AssistantMessage(
        (ThinkingBlock("thinking", "signed"), text("next")), origin, "stop", source_identity="identity",
    ), final=True, metadata={"hosted_render_epoch": 2, "hosted_render_rule": 3, "hosted_render_omitted": [first.row_id]})
    endpoint = ModelEndpoint("anthropic", "http://model.invalid", origin.model, "", provider="anthropic",
                             source_id=SOURCE, source_identity="identity", opaque_refused=frozenset({("identity", "hosted")}))
    request = ModelRequest(endpoint=endpoint, system="same", tools=(), max_tokens=256, cache="none",
                           messages=context_view(await transcript.load(session)).messages)
    baseline = await preview_wire_request(request, gateway=True)
    assert b"(no result)" not in baseline.body and b"signed" in baseline.body
    version = _capture(engine, session)
    restored = context_view(decode(version.id, version.body)[1])
    assert restored.cleared == restored.edited == {tool.row_id}
    replay = await preview_wire_request(replace(request, messages=restored.messages), gateway=True)
    assert replay.body == baseline.body


def test_caps_dedup_archive_hard_delete_and_gc(engine, session, monkeypatch):
    with engine.begin() as conn:
        store.set_enabled(conn, True)
        _insert_session(conn, "ses_other", _SCOPES["avibe"])
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    _save(engine, "ses_main")
    with engine.begin() as conn:
        bot_point = store.points(conn, "ses_main")[0]
        assert bot_point["kind"] == "manual"
        store.remove(conn, "ses_main", bot_point["id"])
    first = _save(engine, session, kind="auto_before_return")
    manual = _save(engine, "ses_other")
    for _ in range(20):
        _save(engine, session)
    with pytest.raises(PointError, match="limit"):
        _save(engine, session)
    with engine.begin() as conn:
        assert first not in {p["id"] for p in store.points(conn, session)}
        assert len(store.points(conn, session)) == 20
        assert conn.exec_driver_sql("SELECT count(*) FROM context_versions").scalar_one() == 1
        query = select(agent_sessions.c.id).where(agent_sessions.c.id == session)
        _delete_agent_session_rows(conn, query, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None)
        assert not store.points(conn, session)
        assert store.points(conn, "ses_other")[0]["id"] == manual
    _save(engine, "ses_other", kind="auto_before_return")
    newest = _save(engine, "ses_other", kind="auto_before_edit")
    with engine.connect() as conn:
        monkeypatch.setattr(store, "MAX_BYTES", conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one())
    last = _save(engine, "ses_other")
    with engine.begin() as conn:
        assert {p["id"] for p in store.points(conn, "ses_other")} == {manual, newest, last}
        budget = conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one()
    monkeypatch.setattr(store, "MAX_BYTES", budget - store.LABEL_BYTES)
    with pytest.raises(PointError, match="limit"):
        _save(engine, "ses_other")
    with engine.begin() as conn:
        assert {p["id"] for p in store.points(conn, "ses_other")} == {manual, newest, last}
        store.set_enabled(conn, False)
        conn.exec_driver_sql("DELETE FROM agent_sessions WHERE id='ses_other'")  # older writer, no release hook
    store.maintain(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM context_versions").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one() == 0


@pytest.fixture
def manager(engine, session, tmp_path):
    harness = _Harness(engine, tmp_path, "avibe", [])
    controller = harness.controller
    controller.agent_service = SimpleNamespace(agents={"vibey": harness.agent})
    turns = SessionTurnManager(controller)
    turns._engine = engine
    turns._resume_post_terminal = AsyncMock()
    controller.session_turns = turns
    return turns


async def test_busy_fence_stale_head_and_ipc_authority(engine, session, manager):
    data = {"session_id": session, "action": "create", "payload": {}, "language": "zh", "caller": {"kind": "local"}}
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    assert (await service.handle(manager, {**data, "caller": None}))["code"] == "not_owner"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(agent_backend="codex"))
    assert (await service.handle(manager, data))["code"] == "not_vibey"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(agent_backend="vibey"))
    manager.in_flight[session] = object()
    assert (await service.handle(manager, data))["code"] == "busy"
    manager.in_flight.clear()
    async with manager.controller.agent_service.agents["vibey"]._held(session):
        assert (await service.handle(manager, data))["code"] == "busy"
    assert session not in manager._resetting_conversations
    version = _capture(engine, session)
    await SQLiteTranscriptStore(engine).consume_input(session, _input(engine, session, "new"), UserMessage((text("new"),)))
    with pytest.raises(PointError, match="stale_head"):
        _save(engine, session, version=version)
    with engine.connect() as conn:
        assert not store.points(conn, session)


def test_local_price_difference_and_private_query_boundary(engine, session):
    from config import paths
    from core.handlers.model_hub.pricing import PRICE_OVERRIDE_FILENAME
    from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
    from vibe.authorization import instance_owner_context

    (paths.get_state_dir() / PRICE_OVERRIDE_FILENAME).write_text(json.dumps({"models": {
        "cached": {"input": 5, "output": 4, "cache_read": 1}, "fresh": {"input": 5, "output": 4},
    }}))
    with engine.begin() as conn:
        for model, expected in (("fresh", 0.5), ("cached", 0.4)):
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(model=model, agent_name=""))
            assert service._estimate(conn, session, 100_000) == expected
    for table in migrations.RESTORE_POINT_TABLES:
        with pytest.raises(ReadOnlyQueryError):
            run_read_only_query(f"select * from {table}", page_request=None, db_path=paths.get_sqlite_state_path(),
                                user_context=instance_owner_context())


async def test_accepted_input_stays_busy_even_after_its_turn_ends(engine, session, tmp_path):
    harness = _Harness(engine, tmp_path, "avibe", [])
    pending = harness.request("interrupt me")
    harness.controller._native_start(pending.context)
    with pytest.raises(PointError, match="busy"):
        _capture(engine, session)
    _owner_settled(engine, pending)
    with pytest.raises(PointError, match="busy"):
        _capture(engine, session)


async def test_healthy_point_stays_visible_if_live_media_is_missing(engine, session, manager):
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot

    _pair_instance()
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    pid = _save(engine, session)
    await SQLiteTranscriptStore(engine).consume_input(
        session, _input(engine, session, "image"), UserMessage((ImageBlock("image/png", "missing"),)),
    )
    request = {"session_id": session, "action": "list", "payload": {}, "language": "en",
               "caller": {"kind": "remote", "resource_user_context": _snapshot("viewer")}}
    assert (await service.handle(manager, request))["code"] == "not_owner"
    request["caller"]["resource_user_context"] = _snapshot("member")
    assert (await service.handle(manager, request))["points"][0]["id"] == pid
    request["caller"]["resource_user_context"] = _snapshot("owner")
    result = await service.handle(manager, request)
    assert not result["present_is_point"] and result["points"][0]["id"] == pid
    preview = await service.handle(manager, {**request, "action": "preview-return", "payload": {"point_id": pid}})
    assert not preview["present_is_point"] and preview["messages_removed"] == 1
    assert (await service.handle(manager, {**request, "action": "create"}))["code"] == "unavailable"
    await service._return_to_point(manager, session, pid, save_present=False)
    assert not context_view(await SQLiteTranscriptStore(engine).load(session)).messages


def test_auto_eviction_skips_incoming_point_and_rolls_back_at_batch_limit(engine, session, monkeypatch):
    with engine.begin() as conn:
        store.set_enabled(conn, True)
        # The same version across 65 labels never frees payload bytes. The 65th
        # label would require more than a single writer budget.
        for i in range(4):
            _insert_session(conn, f"ses_auto{i}", _SCOPES["avibe"])
    version = _capture(engine, session)
    with engine.begin() as conn:
        for i in range(65):
            store.save(conn, f"ses_auto{i // 20}", version, kind="auto_before_edit", label="auto")
        conn.exec_driver_sql("UPDATE restore_points SET created_at='2099-01-01'")  # clock moved backwards
        used = conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one()
    monkeypatch.setattr(store, "MAX_BYTES", len(version.body) + store.LABEL_BYTES)
    with pytest.raises(PointError, match="limit"):
        _save(engine, session)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM restore_points").scalar_one() == 65
        assert conn.exec_driver_sql("SELECT used FROM restore_point_budget").scalar_one() == used
    monkeypatch.setattr(store, "MAX_BYTES", used)
    pid = _save(engine, session, kind="auto_before_edit")
    with engine.connect() as conn:
        assert store.points(conn, session)[0]["id"] == pid
        assert conn.exec_driver_sql("SELECT count(*) FROM restore_points").scalar_one() == 65


SETTING = "/api/settings/experimental/restore-points"


@pytest.mark.parametrize("role", ["owner", "member", "viewer"])
def test_owner_api_no_bodies_flag_busy_and_missing_tables(engine, session, tmp_path, manager, monkeypatch, role):
    from vibe import internal_client

    client, options = _client(tmp_path, role)
    path = f"/api/sessions/{session}/restore-points"
    routes = [(client.get, path), (client.post, path), (client.post, path + "/preview-return"),
              (client.post, path + "/return"), (client.patch, path + "/p"), (client.delete, path + "/p")]
    if role == "viewer":
        for method, url in [*routes, (client.put, SETTING), (client.get, SETTING)]:
            response = method(url, **options)
            assert response.status_code == 403 and response.get_json() == {
                "ok": False, "error": "instance_access_forbidden", "required_role": "member",
                "code": "not_owner", "message": "Only the instance owner can do this.",
            }
        boot = client.get(f"/api/sessions/{session}/bootstrap", **options).get_json()
        assert "restore_points" not in boot
        return
    assert client.get(SETTING, **options).get_json() == {"enabled": False}
    assert client.get(f"/api/sessions/{session}/bootstrap", **options).get_json()["restore_points"] == {
        "enabled": False,
        "return_available": False,
    }
    ipc = AsyncMock(side_effect=AssertionError("no controller call while off"))
    monkeypatch.setattr(internal_client, "restore_points", ipc)
    off = {
        "ok": False, "code": "feature_off", "switch": "restore-points",
        "message": "Restore points are off. They are turned on in Settings › Experimental › Restore points. "
                   "Do not turn them on unless the user asked.",
    }
    for method, url in routes:
        refused = method(url, **options)
        assert refused.status_code == 409 and refused.get_json() == off
    ipc.assert_not_called()
    assert client.put(SETTING, json={"enabled": True}, **options).get_json() == {"enabled": True}
    app = create_app(manager.controller)

    async def send(data):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://controller") as ipc:
            return (await ipc.post("/internal/restore-points", json=data)).json()

    monkeypatch.setattr(internal_client, "restore_points", send)
    # A Session opened while disabled only gets a list read after the toggle,
    # not another bootstrap. A newly opened Session gets both signals.
    assert client.get(path, **options).get_json()["return_available"] is True
    bootstrap = f"/api/sessions/{session}/bootstrap"
    assert client.get(bootstrap, **options).get_json()["restore_points"] == {
        "enabled": True, "return_available": True,
    }
    with monkeypatch.context() as floor:
        floor.setattr(service, "RESTORE_POINT_RETURN_ENABLED", False)
        assert b'"restore_points":{"enabled":true,"return_available":false}' in client.get(bootstrap, **options).content
        assert client.get(path, **options).content == b'{"ok":true,"present_is_point":false,"busy_reason":null,"points":[]}'
        floor.setattr(internal_client, "restore_points", ipc)
        refused = client.post(path + "/return", json={}, **options)
        assert refused.status_code == 409 and refused.get_json() == off
        ipc.assert_not_called()
    _input(engine, session, "private fixture body")
    assert client.post(path, content=b"bad body", **options).status_code == 400
    saved = client.post(path, json={"label": None}, **options).get_json()
    assert saved["ok"], saved
    pid = saved["point_id"]
    item = client.get(path, **options).get_json()["points"][0]
    assert item["label"] is None and item["label_params"] == {} and item["kind"] == "manual" and item["created_at"]
    payload = {"point_id": pid, "save_present": True}
    with engine.begin() as conn:
        _insert_session(conn, "ses_other", _SCOPES["avibe"])
    other = "/api/sessions/ses_other/restore-points"
    for route, method, body in (("/preview-return", client.post, {"point_id": pid}), ("/return", client.post, payload),
                                ("/" + pid, client.patch, {"label": "other"}), ("/" + pid, client.delete, {})):
        refused = method(other + route, json=body, **options)
        assert refused.status_code == 404 and refused.get_json()["code"] == "not_found"
    for label in ("line\nbreak", "\x1bcontrol", "\x7f", "nul\0"):
        assert client.patch(path + "/" + pid, json={"label": label}, **options).status_code == 400
        assert client.post(path, json={"label": label}, **options).status_code == 400
    assert client.patch(path + "/" + pid, json={"label": "custom"}, **options).get_json()["ok"]
    listing = client.get(path, **options).get_json()
    assert listing["present_is_point"] and listing["points"][0]["label"] == "custom"
    assert "private fixture" not in json.dumps(listing)
    _input(engine, session, "second displayed input")
    preview = client.post(path + "/preview-return", json={"point_id": pid}, **options).get_json()
    assert not preview["present_is_point"] and preview["messages_removed"] == 1
    assert "cost_usd" in preview and "tokens" in preview and "private fixture" not in json.dumps(preview)
    manager.in_flight[session] = object()
    assert client.post(path + "/preview-return", json={"point_id": pid}, **options).get_json()["busy_reason"] == "busy"
    manager.in_flight.clear()
    assert client.post(path + "/return", json={"point_id": pid}, **options).status_code == 400
    receipt = client.post(path + "/return", json=payload, **options).get_json()
    assert receipt["ok"] and receipt["saved_point_id"] and receipt["present_is_point"]
    assert "private fixture" not in json.dumps(receipt) and "second displayed" not in json.dumps(receipt)
    assert next(p for p in receipt["points"] if p["current"])["id"] == pid
    listing_path = f"/api/sessions/{session}/messages"
    def texts():
        return [m["text"] for m in client.get(listing_path, **options).get_json()["messages"]]
    assert texts() == ["private fixture body"]
    assert client.put(SETTING, json={"enabled": False}, **options).status_code == 200
    assert client.get(bootstrap, **options).get_json()["restore_points"]["return_available"] is False
    assert client.post(path + "/return", json=payload, **options).get_json()["code"] == "feature_off"
    assert texts() == ["private fixture body"]
    assert client.put(SETTING, json={"enabled": True}, **options).status_code == 200
    restored = client.post(path + "/return", json={**payload, "point_id": receipt["saved_point_id"]}, **options).get_json()
    assert restored["ok"] and restored["saved_point_id"] is None
    assert texts() == ["private fixture body", "second displayed input"]
    assert client.delete(path + "/" + receipt["saved_point_id"], **options).get_json()["ok"]
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="archived"))
    archived = client.get(path, **options).get_json()
    assert archived["points"][0]["id"] == pid and not archived.get("return_available")
    assert client.get(bootstrap, **options).get_json()["restore_points"]["return_available"] is False
    assert client.post(path + "/return", json=payload, **options).get_json()["code"] == "archived"
    for method, url in ((client.post, path), (client.patch, path + "/" + pid), (client.delete, path + "/" + pid)):
        assert method(url, json={"label": "test"}, **options).get_json()["code"] == "archived"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="active"))
    assert client.delete(path + "/" + pid, **options).get_json()["ok"]
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE restore_points")
    assert migrations.background_tables_ready()
    app = create_app(manager.controller)
    assert client.get(path, **options).get_json()["code"] == "unavailable"
    assert client.get(SETTING, **options).status_code == 200


async def _assert_remote_list_off_loop(monkeypatch, handle, manager, session):
    import asyncio
    import threading

    import storage.resource_access_service as ras
    from tests.scenarios.permissions.test_cli_invocation_authority import _snapshot

    caller = {"kind": "remote", "resource_user_context": _snapshot("member")}
    loop = asyncio.get_running_loop()
    controller_thread = threading.get_ident()
    real_state = ras._configured_resource_state
    entered = threading.Event()

    def checked_state(*args, **kwargs):
        if threading.get_ident() == controller_thread:
            pytest.fail("credential lookup ran on the controller loop")
        # The lookup cannot finish until the controller runs its callback. This
        # also catches a controller that synchronously waits for a worker.
        release = threading.Event()
        loop.call_soon_threadsafe(release.set)
        if not release.wait(timeout=10):
            pytest.fail("controller loop did not run during credential lookup")
        entered.set()
        return real_state(*args, **kwargs)

    monkeypatch.setattr(ras, "_configured_resource_state", checked_state)
    result = await handle(
        manager,
        {"caller": caller, "session_id": session, "action": "list", "payload": {}, "language": "en"},
    )
    assert entered.is_set()
    assert result["ok"] is True, result


async def test_remote_manager_ipc_guard_stays_off_controller_event_loop(engine, session, manager, monkeypatch):
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance

    _pair_instance()
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    _save(engine, session)
    await _assert_remote_list_off_loop(monkeypatch, service.handle, manager, session)


async def test_what_a_return_to_a_save_point_left_behind_does_not_count(engine, session, manager):
    from core.agent_input import NO_REPLY_HOW, VOICE_HOW
    from storage import in_sight
    from storage.carry_members import RenderedInput

    with engine.begin() as conn:
        store.set_enabled(conn, True)
    transcript = SQLiteTranscriptStore(engine)

    async def turn(body, said=()):
        await transcript.consume_input(session, _input(engine, session, body), RenderedInput((text(body),), header=body, said=said))
        await transcript.append_response(session, assistant("ok"), final=True)

    await turn("one")
    point = _save(engine, session)
    await turn("two", (VOICE_HOW,))
    with engine.connect() as conn:
        assert in_sight.said(conn, session) == (VOICE_HOW,)
    await service._return_to_point(manager, session, point, save_present=True)
    with engine.connect() as conn:
        assert in_sight.said(conn, session) == ()
    await turn("three", (NO_REPLY_HOW,))
    with engine.connect() as conn:
        assert in_sight.said(conn, session) == (NO_REPLY_HOW,)
