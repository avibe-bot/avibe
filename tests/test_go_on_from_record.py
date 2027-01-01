"""A chat whose program has lost its conversation goes on from Avibe's own record, in the same chat, and says so once.

The Turn owner, the adapters' failure roads, the store and the record are real; each program is a double that refuses
the stored conversation as the real one does (``test_unopened_chats.py``, ``test_codex_unopened_chat.py``).
"""

from __future__ import annotations

import asyncio
import json
import os
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from config import paths
from core.handlers.message_handler import MessageHandler
from core.message_output import terminal_turn_output
from core.services.session_fork import pending_native_fork
from core.native_dispatch_phase import mark_backend_dispatch_attempted, mark_prewrite_input_retired
from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
from core.backend_failure import emit_backend_failure
from modules.agents.claude_agent import ClaudeAgent
from modules.agents.opencode.client import OpenCodeServerClient
from modules.agents.opencode.v2_client import OpenCodeV2ServerClient
from storage import agent_session_rows as rows, messages_service
from storage.models import agent_sessions
from storage.sessions_service import SQLiteSessionsService
from tests.test_codex_provider_change import codex_chat  # noqa: F401
from tests.test_codex_unopened_chat import unopened as codex_unopened  # noqa: F401
from tests.test_unopened_chats import NATIVE, unopened  # noqa: F401
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401

NAMES = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode"}
LINE = "{} no longer has its record of this chat. I am going on from the chat you see here, and may not remember every detail."


def _row(engine):  # noqa: F811
    with engine.connect() as conn:
        return dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == SESSION)).mappings().one())


def _kept(engine):  # noqa: F811
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(agent_sessions).where(
            agent_sessions.c.session_anchor.like(f"%{rows.SUPERSEDED_ANCHOR_INFIX}%"))).mappings()]


def _agent(store):
    agent = object.__new__(ClaudeAgent)
    agent.name, agent.native_store = "claude", lambda: store
    return agent


def _request(subagent=None, **spec):
    return SimpleNamespace(subagent_name=subagent, context=SimpleNamespace(platform_specific={
        "agent_session_target": {"id": SESSION, "agent_backend": "claude", "native_session_id": NATIVE}, **spec}))


@pytest.fixture(params=["claude", "codex", "opencode"])
def lost(request, engine, tmp_path, monkeypatch):  # noqa: F811
    """A chat with something said in it, whose program has lost the conversation and takes a new one."""
    name = request.param
    home = tmp_path / "home of the program"
    home.mkdir()
    if name == "codex":
        chat = request.getfixturevalue("codex_unopened")
        chat.break_("gone")
        agent, native = chat.agent, "thread-0"
    else:
        chat = request.getfixturevalue("unopened")(name)
        agent, native = chat.controller.agent_service.agents[name], NATIVE
        if name == "opencode":
            agent._runtime.acquire.return_value.generation.runtime.get_session = AsyncMock(return_value=None)
    chat.home = home
    monkeypatch.setattr(type(agent), "native_store", lambda _agent: chat.home)
    refuse, chat.asked, chat.new_fails, chat.native, chat.name = agent.handle_message, [], None, native, name

    async def handle(request):
        chat.asked.append(request)
        spec = request.context.platform_specific
        if len(chat.asked) == 1:  # As dispatch does: the chat was forked once, and its row says from what.
            spec["agent_session_target"] |= {"metadata": {}, "native_session_fork": {
                "source_backend": name, "source_native_session_id": "parent"}}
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
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(metadata_json=json.dumps(
            {"fork_source_native_session_id": "parent", "fork_source_backend": name, "codex_prompt_strategy": {"v": 1}, "kept": 1})))
        # An earlier message went out to it there.
        rows.keep_native_store(conn, SESSION, name, native, rows.native_store_identity(home))
        for author, kind, text in (("user", "user", "take the blue one"), ("agent", "result", "blue it is")):
            messages_service.append(conn, scope_id=None, session_id=SESSION, platform="avibe", author=author, source=author,
                                    message_type=kind, text=text)
    agent.handle_message = handle
    agent.release_native_runtime = AsyncMock()
    handler = chat.controller.message_handler
    handler.controller, handler.sessions = chat.controller, SQLiteSessionsService(paths.get_sqlite_state_path())
    handler._attach_backend_handoff = MethodType(MessageHandler._attach_backend_handoff, handler)
    return chat


@pytest.mark.usefixtures("the_old_way")
def test_the_message_goes_on_by_itself_and_the_chat_says_so_once(lost, engine):  # noqa: F811
    told = lost.write("what did we decide?")
    assert told == [LINE.format(NAMES[lost.name])]
    assert (lost.answers()[-1], len(lost.answers()), lost.held(), len(lost.starts), len(lost.asked)) == ("answer", 2, [], 1, 2)

    record = lost.asked[-1].input_metadata.handoff
    assert "Your own record of this conversation is gone. This is its end from Avibe's record." in record
    assert record.index("[User ") < record.index("take the blue one") < record.index("[Assistant ") < record.index("blue it is")
    assert "switch" not in record

    assert pending_native_fork(lost.asked[-1].context, lost.name) is None
    left = json.loads(_row(engine)["metadata_json"])
    assert left["kept"] == 1 and not {"fork_source_native_session_id", "fork_source_backend", "codex_prompt_strategy", rows.NATIVE_STORE_METADATA_KEY} & left.keys()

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


def test_a_program_that_speaks_by_command_goes_on_the_same_way(lost, engine):  # noqa: F811
    """The stand-in only writes its answer, so it is asked once more for it: in the new conversation, and nothing is said twice."""
    told = lost.write("what did we decide?")
    assert told == [LINE.format(NAMES[lost.name])] and lost.held() == []
    assert (len(lost.starts), len(lost.asked), len(_kept(engine)), lost.answers()[1:]) == (2, 3, 1, ["answer"])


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


@pytest.mark.parametrize("where", ["another home", "no disk", "not known"])
def test_a_conversation_that_was_not_seen_in_this_folder_may_come_back(lost, engine, tmp_path, where):  # noqa: F811
    if where == "another home":
        lost.home = tmp_path / "second home"
        lost.home.mkdir()
    elif where == "no disk":  # What stands at the same path while the disk is away.
        lost.home.rename(tmp_path / "away")
        lost.home.mkdir()
    else:
        with engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(metadata_json="{}"))
    (told,) = lost.write("first")
    assert "history can't be loaded" in told and _row(engine)["native_session_id"] == lost.native and not _kept(engine)
    assert (lost.held(), len(lost.asked)) == ([], 1)


@pytest.mark.parametrize("went_out, holds, kept", [(True, True, True), (False, True, False), (True, False, False)])
def test_the_folder_is_kept_only_when_a_message_went_out_to_a_conversation_in_it(
    engine, session, tmp_path, went_out, holds, kept,  # noqa: F811
):
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="claude", native_session_id=NATIVE, metadata_json='{"other": 1}'))
    agent, request = _agent(tmp_path), _request()
    agent.holds_native = lambda native: holds and native == NATIVE
    if went_out:
        mark_backend_dispatch_attempted(request.context)
    for _ in range(2):
        asyncio.run(agent.remember_native_store(request))
    expected = {rows.NATIVE_STORE_METADATA_KEY: {"native": NATIVE, "store": rows.native_store_identity(tmp_path)}} if kept else {}
    assert json.loads(_row(engine)["metadata_json"]) == {"other": 1, **expected}


def test_the_note_of_the_folder_survives_the_title_and_comes_back_when_it_is_gone(engine, session, tmp_path):  # noqa: F811
    """At the end of the first Turn the program's title is written beside it, without a lock."""
    from sqlalchemy import event

    from core.session_titles import persist_and_publish_session_title
    from storage.db import get_cached_sqlite_engine

    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="claude", native_session_id=NATIVE, title=None, metadata_json='{"other": 1}'))
    agent, request = _agent(tmp_path), _request()
    agent.holds_native = lambda native: True
    mark_backend_dispatch_attempted(request.context)
    noted = []

    def between(_conn, _cursor, statement, *_rest):
        if statement.startswith("UPDATE agent_sessions SET title") and not noted:
            noted.append(True)
            asyncio.run(agent.remember_native_store(request))

    store = {rows.NATIVE_STORE_METADATA_KEY: {"native": NATIVE, "store": rows.native_store_identity(tmp_path)}}
    titles = get_cached_sqlite_engine(paths.get_sqlite_state_path())
    event.listen(titles, "before_cursor_execute", between)
    try:
        assert persist_and_publish_session_title(agent_session_id=SESSION, backend="claude", native_session_id=NATIVE, title="Blue")
    finally:
        event.remove(titles, "before_cursor_execute", between)
    row = _row(engine)
    left = json.loads(row["metadata_json"])
    assert noted and row["title"] == "Blue" and left["title_source"] == "backend" and left.items() >= {"other": 1, **store}.items()

    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(metadata_json='{"other": 1}'))
    asyncio.run(agent.remember_native_store(request))
    assert json.loads(_row(engine)["metadata_json"]) == {"other": 1, **store}


def test_claude_code_is_asked_for_the_transcript_itself(tmp_path, monkeypatch):
    """Its start does not say that it opened the conversation, so the file does."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    agent = object.__new__(ClaudeAgent)
    (tmp_path / "projects" / "-work").mkdir(parents=True)
    assert agent.native_store() == tmp_path / "projects" and not agent.holds_native(NATIVE)
    (tmp_path / "projects" / "-work" / f"{NATIVE}.jsonl").touch()
    assert agent.holds_native(NATIVE)


def test_a_late_bind_does_not_bring_the_lost_link_back(engine, session):  # noqa: F811
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="claude", native_session_id=NATIVE))
        rows.keep_native_store(conn, SESSION, "claude", NATIVE, "here")
        assert rows.leave_lost_native(conn, SESSION, backend="claude", native_session_id=NATIVE, store="here")

        def bind(native):  # The UPDATE of a bind whose own read came before.
            return conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION, rows.not_left_behind(native))
                                .values(native_session_id=native)).rowcount

        assert (bind(NATIVE), bind("new")) == (0, 1)


@pytest.mark.parametrize("why", ["another native", "archived", "another backend", "a partner"])
def test_a_session_that_is_not_this_lost_chat_is_left_as_it_is(engine, session, monkeypatch, why):  # noqa: F811
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="codex" if why == "another backend" else "claude",
            native_session_id="other" if why == "another native" else NATIVE,
            status="archived" if why == "archived" else "active",
            metadata_json=json.dumps({rows.NATIVE_STORE_METADATA_KEY: {"native": NATIVE, "store": "here"}})))
        monkeypatch.setattr(rows, "is_bot_session", lambda *_args: why == "a partner")
        before = conn.execute(select(agent_sessions)).mappings().all()
        assert rows.leave_lost_native(conn, SESSION, backend="claude", native_session_id=NATIVE, store="here") is False
        assert conn.execute(select(agent_sessions)).mappings().all() == before


@pytest.mark.parametrize("spec, subagent, attempted, free", [
    ({}, None, False, True),
    ({"routing_subagent": "r"}, None, False, False),
    ({"backend_base_session_id": "b"}, None, False, False),
    ({}, "s", False, False),
    ({}, None, True, False),
    ({"native_restart": {"thread_id": NATIVE}}, None, False, False),
], ids=["the chat", "routing subagent", "own base", "subagent", "already sent", "work a restart interrupted"])
def test_only_the_chats_own_unsent_message_frees_it(
    engine, session, tmp_path, spec, subagent, attempted, free,  # noqa: F811
):
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_backend="claude", native_session_id=NATIVE))
        rows.keep_native_store(conn, SESSION, "claude", NATIVE, rows.native_store_identity(tmp_path))
    request = _request(subagent, **spec)
    if attempted:
        mark_backend_dispatch_attempted(request.context)
    assert asyncio.run(_agent(tmp_path).leave_lost_native(request, NATIVE)) is free
    assert (_row(engine)["native_session_id"] == "") is free


@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("status, body, gone", [
    (404, "{}", True), (200, "null", False), (200, "{}", False), (200, "[]", False), (200, "", False), (500, "null", False),
])
def test_only_opencodes_404_says_that_a_conversation_is_gone(tmp_path, version, status, body, gone):
    from aiohttp import web

    async def scene():
        async def answer(_request):
            return web.Response(status=status, text=body, content_type="application/json")

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", answer)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        client = OpenCodeServerClient(url) if version == "1" else OpenCodeV2ServerClient(url, auth_secret="made-up")
        try:
            return await client.get_session("ses_x", str(tmp_path), raise_on_error=True)
        finally:
            await client.close_http_session()
            await runner.cleanup()

    if gone:
        assert asyncio.run(scene()) is None
    else:
        with pytest.raises(Exception, match="no session in the answer|HTTP 500|JSON"):
            asyncio.run(scene())


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
def test_naming_the_folder_touches_no_disk(monkeypatch, tmp_path, backend):
    """It is asked on the loop that serves every chat; a home that does not answer must not stop them."""
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.opencode.agent import OpenCodeAgent

    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))
    agent = object.__new__({"claude": ClaudeAgent, "codex": CodexAgent, "opencode": OpenCodeAgent}[backend])

    def touched(*_args, **_kwargs):
        raise AssertionError("the disk was asked")

    with monkeypatch.context() as patch:
        for call in ("stat", "lstat", "scandir", "listdir", "readlink"):
            patch.setattr(os, call, touched)
        folder = agent.native_store()
    assert folder == tmp_path / {"claude": "CLAUDE_CONFIG_DIR/projects", "codex": "CODEX_HOME/sessions",
                                 "opencode": "XDG_DATA_HOME/opencode"}[backend]
