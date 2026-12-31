"""A chat whose program has lost its conversation goes on from Avibe's own record, in the same chat, and says so once.

The Turn owner, the adapters' failure roads, the store and the record are real; each program is a double that refuses
the stored conversation as the real one does (``test_unopened_chats.py``, ``test_codex_unopened_chat.py``).
"""

from __future__ import annotations

import asyncio
import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from config import paths
from core.handlers.message_handler import MessageHandler
from core.message_output import terminal_turn_output
from core.native_dispatch_phase import mark_backend_dispatch_attempted, mark_prewrite_input_retired
from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
from core.backend_failure import emit_backend_failure
from storage import agent_session_rows as rows, messages_service
from storage.models import agent_sessions
from storage.sessions_service import SQLiteSessionsService
from tests.test_codex_provider_change import codex_chat  # noqa: F401
from tests.test_codex_unopened_chat import unopened as codex_unopened  # noqa: F401
from tests.test_unopened_chats import NATIVE, PROGRAMS, unopened  # noqa: F401
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401

NAMES = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "antigravity": "Antigravity"}
LINE = "{} no longer has its record of this chat. I am going on from the chat you see here, and may not remember every detail."


def _row(engine):  # noqa: F811
    with engine.connect() as conn:
        return dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == SESSION)).mappings().one())


def _kept(engine):  # noqa: F811
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(agent_sessions).where(
            agent_sessions.c.session_anchor.like(f"%{rows.SUPERSEDED_ANCHOR_INFIX}%"))).mappings()]


@pytest.fixture(params=["claude", "codex", "opencode", "antigravity"])
def lost(request, engine):  # noqa: F811
    """A chat with something said in it, whose program has lost the conversation and takes a new one."""
    name = request.param
    if name == "codex":
        chat = request.getfixturevalue("codex_unopened")
        chat.break_("gone")
        agent, native = chat.agent, "thread-0"
    else:
        chat = request.getfixturevalue("unopened")(name)
        agent, native = chat.controller.agent_service.agents[name], NATIVE
    refuse, chat.asked, chat.new_fails, chat.native, chat.name = agent.handle_message, [], None, native, name

    async def handle(request):
        chat.asked.append(request)
        spec = request.context.platform_specific
        if (spec.get("agent_session_target") or {}).get("native_session_id"):
            return await refuse(request)
        if chat.new_fails is not None:  # As each adapter ends a start that fails.
            mark_prewrite_input_retired(request.context, "start_failed", unsent=True)
            await emit_backend_failure(chat.controller, request.context, name, chat.new_fails, display_text=chat.new_fails, request=request)
            chat.controller.mark_turn_complete(request.context)
            return
        mark_backend_dispatch_attempted(request.context)
        agent.mark_runtime_turn_started(request.context) if name != "codex" else agent._mark_runtime_turn_started(request.context)
        await chat.controller.emit_agent_message(request.context, "result", "answer", output=terminal_turn_output())
        chat.controller.mark_turn_complete(request.context)

    with engine.begin() as conn:
        for author, kind, text in (("user", "user", "take the blue one"), ("agent", "result", "blue it is")):
            messages_service.append(conn, scope_id=None, session_id=SESSION, platform="avibe", author=author, source=author,
                                    message_type=kind, text=text)
    agent.handle_message = handle
    agent.release_native_runtime = AsyncMock()
    handler = chat.controller.message_handler
    handler.controller, handler.sessions = chat.controller, SQLiteSessionsService(paths.get_sqlite_state_path())
    handler._attach_backend_handoff = MethodType(MessageHandler._attach_backend_handoff, handler)
    return chat


def test_the_message_goes_on_by_itself_and_the_chat_says_so_once(lost, engine):  # noqa: F811
    told = lost.write("what did we decide?")
    assert told == [LINE.format(NAMES[lost.name])]
    assert (lost.answers()[-1], len(lost.answers()), lost.held(), len(lost.starts), len(lost.asked)) == ("answer", 2, [], 1, 2)

    record = lost.asked[-1].input_metadata.handoff
    assert "Your own record of this conversation is gone. This is its end from Avibe's record." in record
    assert record.index("[User ") < record.index("take the blue one") < record.index("[Assistant ") < record.index("blue it is")
    assert "switch" not in record

    row, (kept,) = _row(engine), _kept(engine)
    assert (row["native_session_id"], kept["native_session_id"], kept["status"]) == ("", lost.native, "archived")
    marker = json.loads(row["metadata_json"])[rows.BACKEND_HANDOFF_METADATA_KEY]
    assert lost.asked[-1].context.platform_specific[BACKEND_HANDOFF_TURN_KEY] == marker["id"]
    # As the program's start receipt and its new conversation do: then the record is owed no more.
    with engine.begin() as conn:
        rows.accept_backend_handoff(conn, SESSION, marker["id"])
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(native_session_id="new"))
        rows.settle_backend_handoff_on_bind(conn, SESSION, "new")
    assert rows.BACKEND_HANDOFF_METADATA_KEY not in json.loads(_row(engine)["metadata_json"])


def test_a_new_conversation_that_fails_too_is_told_as_any_failure_and_not_tried_for_ever(lost, engine):  # noqa: F811
    lost.new_fails = "the program does not start"
    told = lost.write("first")
    assert told == [LINE.format(NAMES[lost.name]), "the program does not start"] and (len(lost.starts), len(lost.asked)) == (1, 2)
    # The record is still owed, so the next message carries it (``test_session_backend_handoff.py``) ...
    owed = rows.pending_backend_handoff(json.loads(_row(engine)["metadata_json"]))
    assert owed["accepted"] is False and _row(engine)["native_session_id"] == ""
    lost.new_fails = None
    lost.write("second")
    # ... and nothing is said about it a second time.
    assert lost.answers()[-1] == "answer"
    assert sum(LINE.format(NAMES[lost.name]) in row["content_text"] for row in lost.notices()) == 1


def test_a_line_that_cannot_be_said_does_not_keep_the_message(lost, monkeypatch):
    real = lost.controller.emit_agent_message

    async def emit(context, kind, text, **options):
        if kind == "notify":
            raise RuntimeError("no room")
        return await real(context, kind, text, **options)

    monkeypatch.setattr(lost.controller, "emit_agent_message", emit)
    lost.write("first")
    assert lost.answers()[1:] == ["answer"]


@pytest.mark.parametrize("why", ["another native", "archived", "another backend", "a partner"])
def test_a_session_that_is_not_this_lost_chat_is_left_as_it_is(engine, session, monkeypatch, why):  # noqa: F811
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="codex" if why == "another backend" else "claude",
            native_session_id="other" if why == "another native" else NATIVE,
            status="archived" if why == "archived" else "active"))
        monkeypatch.setattr(rows, "is_bot_session", lambda *_args: why == "a partner")
        before = conn.execute(select(agent_sessions)).mappings().all()
        assert rows.leave_lost_native(conn, SESSION, backend="claude", native_session_id=NATIVE) is False
        assert conn.execute(select(agent_sessions)).mappings().all() == before


@pytest.mark.parametrize("spec, subagent", [({"routing_subagent": "r"}, None), ({"backend_base_session_id": "b"}, None), ({}, "s")])
def test_a_subagents_lost_conversation_is_not_the_chats(engine, session, tmp_path, spec, subagent):  # noqa: F811
    from modules.agents.claude_agent import ClaudeAgent

    request = SimpleNamespace(subagent_name=subagent, context=SimpleNamespace(platform_specific={
        "agent_session_target": {"id": SESSION, "agent_backend": "claude", "native_session_id": NATIVE}, **spec}))
    assert asyncio.run(ClaudeAgent.leave_lost_native(SimpleNamespace(
        name="claude", _reserved_agent_session_id=ClaudeAgent._reserved_agent_session_id,
        _uses_namespaced_backend_session=ClaudeAgent._uses_namespaced_backend_session), request, NATIVE)) is False
