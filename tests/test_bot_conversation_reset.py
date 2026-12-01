from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from core.agent_core.agent.loop import Agent
from core.agent_core.ai.anthropic import wire_request
from core.agent_core.ai.provider import Done
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import UserMessage
from core.agent_input import AgentInputMetadata, format_harness_time
from core.control_requests import OPERATIONS
from core.session_turns import DeliveryRequest, SessionTurnManager, Turn
from storage import message_deliveries
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_sessions
from tests.agent_core.fakes import SELECTION, FakeJobHost, FakeModelRouter, ScriptedProvider, assistant
from tests.test_vibey_agent import (  # noqa: F401 (fixtures)
    _SCOPES,
    _Harness,
    _insert_session,
    engine,
    session,
)
from tests.test_session_delivery_fsm import _Controller as TurnController
from tests.test_session_delivery_fsm import _context
from tests.ui_server_test_helpers import csrf_headers, remote_peer, remote_session_cookie, save_config


def _wire_bytes(request):
    return json.dumps(wire_request(request, request.messages, gateway=True).body, ensure_ascii=False).encode()


@pytest.mark.parametrize("source", [None, "scheduled task reminders", "watch delivered"])
async def test_reset_is_a_silent_drop_and_prefixes_only_the_first_model_request(engine, session, tmp_path, source):
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    scripts = [[Done(assistant(content))] for content in ("old Bot reply", "fresh reply", "next reply")]
    bot = _Harness(engine, tmp_path, "avibe", scripts, session_id=bot_id)
    memory = tmp_path / "MEMORY.md"
    memory.write_text("memory stays\n")
    await bot.agent.handle_message(bot.request("old user conversation"))
    before = [*bot.rows("user"), *bot.rows("result")]

    result = await bot.agent.store.reset_conversation(bot_id, notice="Conversation reset")
    assert result["ok"]
    reset_at = result["message"]["created_at"]
    assert [*bot.rows("user"), *bot.rows("result")] == before
    assert memory.read_text() == "memory stays\n"
    divider, = bot.rows("notify")
    assert divider["context_seq"] is None
    assert divider["content_text"] == "Conversation reset"
    assert json.loads(divider["metadata_json"])["event"] == "conversation_reset"
    assert context_view(await bot.context_rows()).messages == ()

    if source:
        # Render the same Harness sender head the Task and Watch delivery path supplies.
        body = AgentInputMetadata(harness_source=source).render("my next input", bot.controller.config)
    else:
        body = "my next input"
    await bot.agent.handle_message(bot.request(body))
    bot.new_agent()  # A fresh runtime cannot replay the consumed notice.
    await bot.agent.handle_message(bot.request("my second input"))
    pre_reset, first, second = bot.provider.requests
    assert first.system == pre_reset.system
    assert len(first.messages) == 1 and isinstance(first.messages[0], UserMessage)
    reset_time = format_harness_time(datetime.fromisoformat(reset_at).astimezone())
    notice = (
        f"[Harness: conversation reset by the user at {reset_time}. Nothing said before this point is in your "
        f"context. Your memory directory and the stored record of this Session (messages table, session_id = "
        f"'{bot_id}') still hold it: read what you need for the message below, and no more than that.]"
    )
    assert first.messages[0].content[0].text.splitlines()[0] == notice
    assert _wire_bytes(first).count(b"[Harness: conversation reset by the user") == 1
    assert b"conversation reset by the user" not in _wire_bytes(second)
    assert b"old user conversation" not in _wire_bytes(first) + _wire_bytes(second)
    assert b"old Bot reply" not in _wire_bytes(first) + _wire_bytes(second)
    assert b"Conversation reset" not in _wire_bytes(first) + _wire_bytes(second)


async def test_other_session_wire_bytes_do_not_change(engine, session, tmp_path):
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    unchanged = _Harness(engine, tmp_path, "avibe", [[Done(assistant("stay"))]], session_id=session)
    await unchanged.agent.handle_message(unchanged.request("the ordinary context"))
    probe = Agent(session_id=session, models=FakeModelRouter(ScriptedProvider([])), tools=(), hooks=(),
                  store=unchanged.agent.store, jobs=FakeJobHost(), cwd=str(tmp_path), system="ordinary system")
    before = await probe.dry_tick(selected=SELECTION)
    reset = await unchanged.agent.store.reset_conversation("ses_main", notice="Conversation reset")
    assert reset["ok"]
    after = await probe.dry_tick(selected=SELECTION)
    assert before.wire is not None and after.wire is not None
    assert hashlib.sha256(before.wire.body).digest() == hashlib.sha256(after.wire.body).digest()


async def test_storage_refuses_an_ordinary_session_and_non_vibey_bot(engine, session, tmp_path):
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_main").values(agent_backend="codex"))
    harness = _Harness(engine, tmp_path, "avibe", [])
    for target, code in ((session, "session_reset_not_bot"), ("ses_main", "session_reset_unsupported_backend")):
        assert await harness.agent.store.reset_conversation(target, notice="Conversation reset") == {
            "ok": False, "code": code,
        }
        assert await harness.agent.store.load(target) == []


async def test_reset_joins_stop_and_defers_fifo_while_preserving_definitions(engine, session, tmp_path):
    from pathlib import Path

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    harness = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = harness.agent

    def build_context(session_id):
        context = _context(session_id)
        context.platform_specific["agent_session_target"]["agent_backend"] = "vibey"
        return context

    manager = SessionTurnManager(controller, build_context=build_context)
    manager._engine = engine
    starts = []

    async def start(_session_id, context, text, **kwargs):
        starts.append((text, bool(harness.rows("notify"))))

    manager._run = start
    old = await manager.deliver(DeliveryRequest(session_id=bot_id, priority="p3", content="running"))
    assert old.turn_id
    context = build_context(bot_id)
    context.platform_specific.update(turn_token=old.turn_id, agent_runtime_turn_token="runtime-id")
    manager._active_identity = lambda backend, sid, logical_id: (logical_id, "native-id")
    manager.on_native_start(context, backend="vibey", runtime_key="runtime", runtime_turn_id="runtime-id")
    queue = await manager.deliver(DeliveryRequest(session_id=bot_id, priority="p3", content="queued first"))
    assert queue.state == "queued"

    definitions = SQLiteBackgroundTaskStore(Path(engine.url.database))
    stamp = "2026-12-02T00:00:00Z"
    common = {"session_id": bot_id, "created_at": stamp, "updated_at": stamp, "enabled": True}
    definitions.upsert_scheduled_task({**common, "id": "t-reset", "schedule_type": "cron", "cron": "0 0 * * *"})
    definitions.upsert_watch({**common, "id": "w-reset", "command": ["true"], "mode": "forever"})
    before = (definitions.get_scheduled_task("t-reset"), definitions.get_watch("w-reset"))
    assert all(before)

    stop_requested = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def stop(_context):
        stop_requested.set()
        return True

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)

    async def old_writer():
        await allow_cleanup.wait()
        assert await manager.terminalize_turn(old.turn_id, outcome="canceled")
        manager.in_flight.pop(bot_id)

    holder = asyncio.create_task(old_writer())
    manager.in_flight[bot_id] = Turn(task=holder, context=context, logical_turn_id=old.turn_id)
    reset = asyncio.create_task(manager.reset_bot_conversation(bot_id, notice="Conversation reset"))
    try:
        await asyncio.wait_for(stop_requested.wait(), 3)
        assert not reset.done() and not harness.rows("notify")
        assert starts == [("running", False)]
        assert not await manager.drain_delivery_queue(bot_id)
        allow_cleanup.set()
        result = await asyncio.wait_for(reset, 3)
        divider, = harness.rows("notify")
        assert result == {"ok": True, "session_id": bot_id, "message_id": divider["id"],
                          "reset_at": divider["created_at"]}
        assert starts == [("running", False), ("queued first", True)]
        with engine.connect() as conn:
            assert message_deliveries.get_turn(conn, old.turn_id)["terminal_outcome"] == "canceled"
            assert message_deliveries.get_delivery(conn, queue.delivery_id)["state"] == "claimed"
        assert (definitions.get_scheduled_task("t-reset"), definitions.get_watch("w-reset")) == before
    finally:
        allow_cleanup.set()
        await asyncio.gather(holder, reset, return_exceptions=True)
        definitions.close()


def test_web_reset_permissions_and_csrf(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore
    from storage.importer import ensure_sqlite_state
    from vibe import internal_client, remote_access
    from vibe.authorization import http_authorization_policy
    from vibe.ui_server import app

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()
    local = app.test_client()
    assert local.get("/api/bots").status_code == 200  # Ensure the Bot's permanent Session exists.
    reset = AsyncMock(return_value={"status_code": 200, "body": {"ok": True}})
    monkeypatch.setattr(internal_client, "reset_bot_conversation", reset)
    path = "/api/sessions/ses_main/reset"
    assert http_authorization_policy("POST", path) == http_authorization_policy("POST", "/api/sessions/ses_main/messages")
    assert not any("reset" in operation for operation in OPERATIONS)
    assert local.post(path, json={}).status_code == 403
    assert local.post(path, json={}, headers=csrf_headers(local)).status_code == 200
    assert reset.await_count == 1

    config = save_config(tmp_path)
    url = "https://alex.avibe.bot"
    guest = app.test_client()
    for caller in ({}, {"source": "harness", "caller_session_id": "ses_main"}, {"source": "agent"}):
        response = guest.post(path, json=caller, headers=csrf_headers(guest, base_url=url),
                              base_url=url, environ_base=remote_peer())
        assert response.status_code == 401
    for role, code in (("viewer", 403), ("member", 404), ("owner", 200)):
        remote = app.test_client()
        remote.set_cookie(remote_access.SESSION_COOKIE_NAME, remote_session_cookie(
            config, f"{role}@example.com", f"{role}-1", role=role,
            access_source="owner" if role == "owner" else "email",
        ), domain="alex.avibe.bot")
        response = remote.post(path, json={}, headers=csrf_headers(remote, base_url=url),
                               base_url=url, environ_base=remote_peer())
        assert response.status_code == code, response.get_json()
    assert reset.await_count == 2
