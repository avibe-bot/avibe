"""A Workbench move during native work is placement, not a new conversation."""
import asyncio
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.handlers.session_handler import SessionHandler
from core.internal_server import _build_session_context
from core.services.agent_run_target import resolve_agent_run_target
from modules.agents.base import BaseAgent
from storage import messages_service, projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions
from tests import test_agent_steering as steer, test_session_delivery_fsm as fsm, test_vibey_agent as vibey
from tests.test_claude_agent_initiated_turn import _build_agent
from tests.test_core_services_sessions import isolated_state  # noqa: F401
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401
from tests.test_vibey_agent import engine, published, session  # noqa: F401


def _project(conn, path):
    path.mkdir()
    return projects_service.create_project(conn, str(path))


@pytest.mark.parametrize("order", ["move-first", "archive-first", "archive-only"])
async def test_running_answer_survives_old_project_archive(managers, tmp_path, order):
    manager, _, db, writer, starts = managers
    with writer.begin() as conn:
        old = _project(conn, tmp_path / "old")
        sessions.update_session(conn, "ses_fsm", scope_id=old["scope_id"])
    turn, _ = await fsm._activate(manager)
    queued = await manager.deliver(fsm.DeliveryRequest(session_id="ses_fsm", priority="p3", content="queued"),
                                   context=fsm._context())
    for action in {"move-first": "ma", "archive-first": "am", "archive-only": "a"}[order]:
        with writer.begin() as conn:
            if action == "a":
                projects_service.archive_project(conn, old["id"])
            else:
                sessions.update_session(conn, "ses_fsm", scope_id=None)
    with db.begin() as conn:
        # The in-flight producer may still know only the scope at dispatch.
        messages_service.append(conn, scope_id=old["scope_id"], session_id="ses_fsm", platform="avibe",
                                author="agent", message_type="result", text="finished")
    assert await manager.terminalize_turn(turn)
    with db.connect() as conn:
        row, = messages_service.list_inbox_sessions(conn, unread_only=True)["sessions"]
        assert (row["session_id"], row["preview_text"], row["unread_count"]) == ("ses_fsm", "finished", 1)
        assert row["scope_id"] == (old["scope_id"] if order == "archive-only" else None)
    assert [text for _, text in starts] == ["primary", "queued"]
    assert fsm._row(db, queued.delivery_id)["turn_id"] == starts[1][0]


@pytest.mark.usefixtures("the_old_way")
async def test_vibey_live_move_preserves_input_order(engine, session, tmp_path, published):
    started = asyncio.Event()

    async def wait(args, ctx):
        started.set()
        await ctx.cancel.wait()
        raise asyncio.CancelledError()

    script = vibey._tool_turn() + [[vibey.Done(vibey.assistant("last"))]]
    harness = vibey._Harness(engine, tmp_path, "avibe", script, tools=[vibey.FakeTool("echo", execute=wait)])
    first = harness.request("original")
    task = asyncio.create_task(harness.agent.handle_message(first))
    try:
        await asyncio.wait_for(started.wait(), 5)
        turn, native = vibey._turn(first.context), harness.controller.started[0]
        with engine.begin() as conn:
            other = _project(conn, tmp_path / "other")
            moved = sessions.update_session(conn, session, scope_id=other["scope_id"])
            harness.add_input(conn, "queued", "queued", author="user", message_kind="unknown", state="queued")
        delivery, attempt = harness.open_steer("correction", turn, native)
        receipt = await harness.agent.steer_active_turn(
            vibey.SteerRequest(session, turn, native, "correction", attempt_id=attempt),
            vibey.ActiveSteerTarget("runtime", turn, first.context, first, harness.agent),
        )
        assert receipt.outcome is vibey.SteerOutcome.ACCEPTED
        harness.accept_steer(delivery, attempt, turn)
        assert not task.done()
        assert await harness.agent.handle_stop(replace(first, base_session_id=moved["session_anchor"]))
        await asyncio.wait_for(task, 5)
        await harness.agent.handle_message(harness.request("queued", queued_id="queued"))
        await harness.agent.handle_message(harness.request("last"))
        inputs = [r.message.content[-1].text for r in await harness.context_rows() if r.kind == "input"]
        assert inputs == ["original", "correction", "queued", "last"]
        assert len(harness.provider.requests) == 3
    finally:
        await steer._cancel_tasks(task)


def test_move_from_no_project_base_does_not_inherit_new_rules(isolated_state):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        dest = _project(conn, isolated_state / "parent")
        row = sessions.create_session(conn, scope_id=None, agent_backend="codex", workdir=str(isolated_state / "parent"))
    sid = row["id"]
    assert _request(sid, "codex").context.platform_specific["agent_run_target"]["project_base"] is None
    from core.services.session_fork import reserve_forked_session

    with db.begin() as conn:
        other = _project(conn, isolated_state / "other")
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(native_session_id="thread"))
        sessions.update_session(conn, sid, scope_id=other["scope_id"])
        sessions.update_session(conn, sid, scope_id=dest["scope_id"])
    fork = reserve_forked_session(source_session_id=sid)
    for session_id in (sid, fork.session_id):
        assert _request(session_id, "codex").context.platform_specific["agent_run_target"]["project_base"] is None


def test_im_room_moves_keep_thread_semantics(isolated_state):
    from storage.settings_service import upsert_scope

    with get_cached_sqlite_engine().begin() as conn:
        project = _project(conn, isolated_state / "project")
        room = upsert_scope(conn, platform="slack", scope_type="channel", native_id="C1", now=vibey.NOW)
        sid = sessions.create_session(conn, scope_id=None, agent_backend="codex", workdir=str(isolated_state))["id"]
        for scope, base in [(room, "slack_C1"), (project["scope_id"], f"avibe_{project['id']}")]:
            result = sessions.update_session(conn, sid, scope_id=scope)
            assert result["session_anchor"] == f"{base}:session_{sid}"
            assert "project_base" not in conn.scalar(agent_sessions.select().with_only_columns(
                agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid))


async def test_antigravity_move_keeps_the_running_acp_chain(isolated_state):
    from tests import test_antigravity_agent as agy

    db = get_cached_sqlite_engine()
    async with agy.make_agent_harness(isolated_state, record_rpc=True) as h:
        with db.begin() as conn:
            dest = _project(conn, isolated_state / "dest")
            sid = sessions.create_session(conn, scope_id=None, agent_backend="antigravity", workdir=str(h.workdir))["id"]

        def request(text, token):
            routed = _request(sid, "antigravity")
            return agy.make_request(message=text, workdir=h.workdir, base_session_id=routed.base_session_id,
                                    platform="avibe", session_key=f"avibe::channel::{sid}",
                                    platform_specific={**routed.context.platform_specific, "turn_token": token})

        initial = request("STEER_CHAIN", "first")
        key = initial.composite_session_id
        target = agy.ActiveSteerTarget(key, "first", initial.context, initial, h.agent)
        task = h.start_turn(initial)
        await asyncio.wait_for(h.wait_for_signal(h.controller.token_noted, task), timeout=8)
        native = h.agent._sessions[key].native_session_id
        with db.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(native_session_id=native))
            sessions.update_session(conn, sid, scope_id=dest["scope_id"])
        correction = replace(agy._chain_steer(h, target), target_session_id=sid)
        assert (await h.agent.steer_active_turn(correction, target)).outcome == agy.SteerOutcome.ACCEPTED
        assert await h.agent.handle_stop(request("stop", "first"))
        await task
        for index, text in enumerate(("queued", "next"), start=3):
            follow = h.start_turn(request(text, text))
            while not follow.done() and len(h.rpcs("session/prompt")) < index:
                await asyncio.sleep(0.01)
            assert h.agent._sessions[key].native_session_id == native
            await agy._chain_control(h.agent._sessions[key], "finish")
            await follow
        assert len(h.controller.events("result")) == 3


def _request(sid, backend):
    context = _build_session_context(sid)
    context.platform_specific.update(turn_token="logical-turn", agent_runtime_turn_token="runtime-token")
    controller = SimpleNamespace(sqlite_engine=get_cached_sqlite_engine())
    controller.resolve_agent_run_target = partial(resolve_agent_run_target, controller=controller)
    handler = object.__new__(SessionHandler)
    handler.controller = controller
    anchor, cwd, key = handler.get_session_info(context)
    return replace(steer._primary_request(session_id=sid, backend=backend), context=context, base_session_id=anchor,
                   working_path=cwd, composite_session_id=key)


@pytest.mark.parametrize("backend,native,legacy", [("claude", "conversation", False), ("codex", "codex-thread", False),
                                                   ("opencode", "opencode-session", False), ("codex", "codex-thread", True)])
async def test_move_during_native_turn_keeps_steer_stop_and_resume(isolated_state, backend, native, legacy):
    db = get_cached_sqlite_engine()
    sid = "avibe-session"
    root = isolated_state / "old"
    with db.begin() as conn:
        old, new = _project(conn, root), _project(conn, isolated_state / "other")
        sessions.create_session(conn, session_id=sid, scope_id=old["scope_id"], agent_backend=backend,
                                agent_name=backend, model="selected")
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(
            agent_status="running", native_session_id=native,
            session_anchor=f"avibe_{old['id']}:session_{sid}" if legacy else sid))
        messages_service.append(conn, platform="avibe", session_id=sid, scope_id=old["scope_id"],
                                author="agent", message_type="result", text="prior")
    primary = _request(sid, backend)
    owner = fsm._Controller()
    owner.resolve_agent_for_context = lambda ctx: backend
    manager = fsm.SessionTurnManager(owner, build_context=_build_session_context)
    manager._engine = db
    starts = []

    async def dispatch(session_id, context, text, **kwargs):
        starts.append((text, BaseAgent._reserved_native_session_id(context, backend)))

    manager._run = dispatch

    async def send(text):
        return await manager.deliver(fsm.DeliveryRequest(session_id=sid, priority="p3", content=text),
                                     context=_build_session_context(sid))

    initial = await send("first")
    assert initial.turn_id
    primary.context.platform_specific["turn_token"] = initial.turn_id
    manager._active_identity = lambda _backend, _sid, logical: (logical, "native-turn")
    manager.on_native_start(primary.context, backend=backend, runtime_key=primary.composite_session_id,
                            runtime_turn_id="runtime-token")
    key, cwd = primary.composite_session_id, primary.working_path
    gate, receiver = await steer._held_task(), await steer._held_task()
    try:
        if backend == "codex":
            agent = steer.init_generation_state(object.__new__(steer.CodexAgent))
            anchor = primary.base_session_id
            agent._turn_registry = steer._CodexTurnRegistry(anchor, "codex-turn")
            agent._session_mgr = steer._CodexSessionManager(anchor, native, cwd)
            agent._event_handler = SimpleNamespace(clear_pending=Mock(return_value=None))
            agent._user_stopped_turn_ids = set()
            transport = steer._CodexTransport()
            transport.is_alive = True
            steer.install_codex_transport(agent, cwd, transport, sessions={anchor: native}, last_activity=0.0)
        elif backend == "claude":
            agent, _ = _build_agent()
            client = steer._ClaudeClient()
            client.interrupt = AsyncMock()
            agent.claude_sessions[key] = client
            agent.receiver_tasks[key] = receiver
            agent.session_handler.active_sessions = {key}
            agent._pending_requests[key] = [primary]
            agent._cleanup_runtime_session = AsyncMock()
        else:
            server = steer._OpenCodeServer()
            agent = steer._opencode_agent(primary, gate, server)
            agent._steering_states[sid].logical_turn_id = initial.turn_id
            agent.sessions = SimpleNamespace(get_active_poll=lambda _: None, remove_active_poll=Mock())
        controller = steer._controller_with_active_gate(agent, primary, gate)
        controller.emit_agent_message = AsyncMock()
        gates = controller.agent_service._turn_gates
        gates[key] = gates.pop("runtime-key")
        with db.begin() as conn:
            sessions.update_session(conn, sid, scope_id=new["scope_id"])
        await send("queued")
        assert starts == [("first", native)]
        identity = steer.active_steer_identity(controller, backend, sid)
        receipt = await steer.steer_active_turn(controller, backend, steer._steer_request(
            identity[1], logical_turn_id=initial.turn_id))
        assert receipt.outcome is steer.SteerOutcome.ACCEPTED
        assert not gate.done()
        stop = _request(sid, backend)  # Rebuild from disk; no cached target from the initial dispatch.
        assert stop.context.thread_id is None
        assert await agent.handle_stop(stop)
        if backend == "codex":
            assert [(name, args["threadId"]) for name, args in transport.calls] == [
                ("turn/steer", native), ("turn/interrupt", native)]
        elif backend == "claude":
            assert len(client.queries) == 2 and client.queries[-1][1] == key
            client.interrupt.assert_awaited_once()
        else:
            assert len(server.prompt_calls) == 1 and server.abort_calls == [(native, cwd)]
        assert await manager.terminalize_turn(initial.turn_id)
        assert starts == [("first", native), ("queued", native)]
        for place in [new["scope_id"], None, old["scope_id"]]:
            with db.begin() as conn:
                sessions.update_session(conn, sid, scope_id=place)
                assert messages_service.unread_counts_by_session(conn) == {sid: 1}
            resumed = _request(sid, backend)
            assert resumed.composite_session_id == key
            assert BaseAgent._reserved_native_session_id(resumed.context, backend) == native
            target = resumed.context.platform_specific["agent_run_target"]
            assert (target["agent_name"], target["model"], target["project_base"]) == (backend, "selected", str(root))
    finally:
        await steer._cancel_tasks(gate, receiver)
