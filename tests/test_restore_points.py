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
from storage.context_versions import PointError, capture, decode
from storage.models import agent_sessions, messages
from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows
from tests.agent_core.fakes import SELECTION, FakeJobHost, FakeModelRouter, FakeTool, ScriptedProvider, assistant
from tests.test_payload_blobs import _compact_event_row
from tests.test_source_filter_log import _client
from tests.test_vibey_agent import _Harness, _SCOPES, _insert_session, engine, session  # noqa: F401


def test_migration_upgrade_downgrade_and_indexed_eviction(tmp_path):
    from storage.db import create_sqlite_engine

    path = tmp_path / "vibe.sqlite"
    previous, current = "20261209_0110", "20261213_0111"
    migrations.run_migrations(path, revision=previous)
    assert migrations.preflight_database(path, revision=current).backup_omitted
    migrations.run_migrations(path, revision=current)
    config = migrations.alembic_config(path)
    db = create_sqlite_engine(path)
    with db.connect() as conn:
        for query, params in ((store._OLDEST, ("auto_before_edit",)),
                              ("SELECT 1 FROM restore_points WHERE version_id=? LIMIT 1", ("v",)),
                              ("SELECT id FROM context_versions WHERE id>? ORDER BY id LIMIT 64", ("",)),
                              ("SELECT id FROM restore_points WHERE session_id=? ORDER BY created_at,id LIMIT 20", ("s",))):
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query, params))
            assert "SEARCH" in plan and "TEMP B-TREE" not in plan
    command.downgrade(config, previous)
    with db.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name IN "
                                        "('restore_points','context_versions','restore_point_budget')").first()
    command.upgrade(config, current)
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
    await transcript.append_response(session, response, final=False)
    with pytest.raises(PointError, match="busy"):
        _capture(engine, session)
    result = await transcript.append_tool_result(session, ToolResultMessage("b", "echo", (text("old"),)), details={})
    other = await transcript.append_tool_result(session, ToolResultMessage("a", "read", (text("abc" * 1500),)), details={})
    await transcript.append_payload(session, "context_edit", {"version": 1, "target_event_id": result.row_id,
                                    "replacement": {"text": "edited"}, "reason": "fit_tool_result"})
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
    assert document["units"][0][0]["input"] == {"type": "user", "typed": "typed only"}
    assert document["display"] == [mid] and token in document["media"]
    group = document["units"][1]
    assert [item["message"]["tool_call_id"] for item in group[1:]] == ["a", "b"]
    assert group[-1]["message"]["content"][0]["text"] == "edited"
    after = await probe.dry_tick(entries=restored, selected=SELECTION, media_loader=snapshots)
    assert after.request.messages == baseline.request.messages
    assert after.wire.body == baseline.wire.body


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
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(model=model))
            assert service._estimate(conn, session, 100_000) == expected
    for table in ("context_versions", "restore_points"):
        with pytest.raises(ReadOnlyQueryError):
            run_read_only_query(f"select * from {table}", page_request=None, db_path=paths.get_sqlite_state_path(),
                                user_context=instance_owner_context())


SETTING = "/api/settings/experimental/restore-points"


@pytest.mark.parametrize("role", ["owner", "member"])
def test_owner_api_no_bodies_flag_busy_and_missing_tables(engine, session, tmp_path, manager, monkeypatch, role):
    from vibe import internal_client

    client, options = _client(tmp_path, role)
    path = f"/api/sessions/{session}/restore-points"
    routes = [(client.get, path), (client.post, path), (client.post, path + "/preview-return"),
              (client.patch, path + "/p"), (client.delete, path + "/p")]
    if role != "owner":
        for method, url in [*routes, (client.put, SETTING), (client.get, SETTING)]:
            response = method(url, **options)
            assert response.status_code == 403 and response.get_json()["code"] == "not_owner"
        return
    assert client.get(SETTING, **options).get_json() == {"enabled": False}
    ipc = AsyncMock(side_effect=AssertionError("no controller call while off"))
    monkeypatch.setattr(internal_client, "restore_points", ipc)
    for method, url in routes:
        assert method(url, **options).get_json()["code"] == "feature_off"
    ipc.assert_not_called()
    assert client.put(SETTING, json={"enabled": True}, **options).get_json() == {"enabled": True}
    app = create_app(manager.controller)

    async def send(data):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://controller") as ipc:
            return (await ipc.post("/internal/restore-points", json=data)).json()

    monkeypatch.setattr(internal_client, "restore_points", send)
    _input(engine, session, "private fixture body")
    saved = client.post(path, json={}, **options).get_json()
    assert saved["ok"], saved
    pid = saved["point_id"]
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
    assert client.delete(path + "/" + pid, **options).get_json()["ok"]
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE restore_points")
    assert migrations.background_tables_ready()
    app = create_app(manager.controller)
    assert client.get(path, **options).get_json()["code"] == "unavailable"
    assert client.get(SETTING, **options).status_code == 200
