"""A Stop is context, never a second admission."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from core.agent_core.messages import UserMessage, text
from storage import message_deliveries as store, messages_service
from storage.models import message_deliveries, messages, session_turns, state_meta
from core.agent_input import AgentInputMetadata
from core.handlers.command_handlers import CommandHandlers
from core.handlers.message_handler import MessageHandler
from core.session_turns import DeliveryRequest
from modules.agents.base import BaseAgent
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_vibey_agent import (
    _Harness, _SCOPES, _insert_session, _tool_turn, _turn, engine, published, session,  # noqa: F401
)


def _stop(conn, turn_id):
    conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(
        control_state="waiting_terminal", control_mode="stop_only", control_receipt_outcome="accepted",
        control_receipt_json='{"origin":"person_stop","kind":"stop_receipt"}',
    ))
    return store.terminalize_turn(conn, turn_id, outcome="canceled", settled_by="stopped", evidence_kind="terminal_result")["turn"]


def _fact(turn):
    at = datetime.fromisoformat(turn["terminal_at"].replace("Z", "+00:00")).astimezone()
    stamp = at.isoformat(sep=" ", timespec="seconds")
    return f"[Stopped by the person at {stamp[:-6]} UTC{stamp[-6:]}, before this Turn finished.]"


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("next_input,late", [("What is 2+2?", True), ("Continue", False), ("Continue, but use Rust instead", False)])
async def test_stop_history_precedes_the_next_request(engine, session, tmp_path, published, next_input, late, monkeypatch):
    import sqlite3
    from storage import agent_transcript
    from tests.test_vibey_agent import FakeTool, ToolResult

    started = asyncio.Event()

    async def wait(arguments, ctx):
        started.set()
        await ctx.cancel.wait()
        return ToolResult((text("aborted"),), is_error=True)

    harness = _Harness(engine, tmp_path, "avibe", _tool_turn(), tools=[FakeTool("echo", execute=wait)])
    first = harness.request("List files")
    turn_id = _turn(first.context)
    running = asyncio.create_task(harness.agent.handle_message(first))
    await started.wait()
    steer, attempt = harness.open_steer("Include tests", turn_id, harness.controller.started[0])
    if not late:
        from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest

        native = harness.controller.started[0]
        receipt = await harness.agent.steer_active_turn(
            SteerRequest(session, turn_id, native, "Include tests", attempt_id=attempt),
            ActiveSteerTarget("runtime", turn_id, first.context, first, harness.agent),
        )
        assert receipt.outcome is SteerOutcome.ACCEPTED
        harness.accept_steer(steer, attempt, turn_id)
    # A brief conflict on the returned steer, *after* the Stop has settled,
    # must not postpone the Stop fact until a later recovery pass.
    reserve = agent_transcript.reserve_write_lock
    contended = False

    def busy_once(conn):
        nonlocal contended
        if harness.controller.terminals and not contended:
            contended = True
            raise sqlite3.OperationalError("database is locked")
        reserve(conn)

    if not late:
        monkeypatch.setattr(agent_transcript, "reserve_write_lock", busy_once)
    assert await harness.agent.handle_stop(first)
    await running
    assert contended is not late
    assert harness.controller.terminals[0]["settled_by"] == "stopped"
    with engine.begin() as conn:
        turn = _stop(conn, turn_id)
        assert not store.terminalize_turn(conn, turn_id, outcome="completed", settled_by=None, evidence_kind="late")["changed"]
        assert len(conn.execute(select(message_deliveries.c.id)).all()) == (2 if late else 3)
    if late:
        assert len(await harness.context_rows()) == 3
        harness.accept_steer(steer, attempt, turn_id)
    else:
        assert (await harness.context_rows())[-1].message == UserMessage((text(_fact(turn)),))
    harness.new_agent()
    assert len(harness.provider.requests) == 1
    await harness.agent.handle_message(harness.request(next_input))
    history = harness.provider.requests[-1].messages
    # What the model had not read when the Stop came stands behind it, once: as the input that waits.
    assert [row.content[-1].text for row in history[-2:]] == [_fact(turn), next_input]
    assert history[-2] == UserMessage((text(_fact(turn)),))
    assert history[-3].tool_call_id == "call_1"
    assert "Include tests" not in str(history)
    with engine.connect() as conn:
        waiting, = store.list_queued(conn, session)
        assert (waiting["id"], waiting["text"], waiting["type"]) == (f"{steer}~carry", "Include tests", "agent_initiated")
    assert json.loads(turn["terminal_evidence_json"])["ending"] == {
        "cause": "person_stop", "at": turn["terminal_at"], "turn_id": turn_id,
    }
    with engine.connect() as conn:
        visible = conn.scalars(select(messages.c.content_text).where(messages.c.type.in_(messages_service.TRANSCRIPT_TYPES)))
        assert _fact(turn) not in list(visible)
        assert not conn.scalar(select(messages.c.id).where(
            messages.c.id == f"stop:{turn_id}", messages_service.activity_message_filter(("agent_initiated",)),
        ))


@pytest.mark.parametrize("recover_before_reset", [True, False])
async def test_main_stop_waits_for_recovery_and_reset_cuts_the_fact(engine, session, tmp_path, recover_before_reset):
    from core.agent_core.messages import ToolCallBlock
    from tests.agent_core.fakes import assistant

    sid = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES["avibe"])
    bot = _Harness(engine, tmp_path, "avibe", _tool_turn(), session_id=sid)
    request = bot.request("check files")
    tid = _turn(request.context)
    bot.controller._native_start(request.context)
    await bot.agent.store.consume_input(sid, f"dlv_{tid}", UserMessage((text("check files"),)))
    from storage.agent_transcript import SQLiteTranscriptStore

    await SQLiteTranscriptStore(engine).append_response(
        sid, assistant("Looking.", calls=(ToolCallBlock(id="file-id", name="echo", arguments={}),)),
        final=False, turn_id=tid,
    )
    with engine.begin() as conn:
        turn = _stop(conn, tid)
    assert [entry.kind for entry in await bot.context_rows()] == ["input", "response"]
    bot.new_agent()
    if recover_before_reset:
        assert not await bot.agent.recover_runtime_state(session_id=sid)
        assert not await bot.agent.recover_runtime_state(session_id=sid)
        rows = await bot.context_rows()
        assert [row.kind for row in rows] == ["input", "response", "tool_result", "input"]
        assert rows[-1].message == UserMessage((text(_fact(turn)),))
    assert not bot.provider.requests and not bot.agent._unconsumed_inputs(sid)
    assert (await bot.agent.reset_conversation(sid, notice="reset"))["ok"]
    await bot.agent.handle_message(bot.request("hello"))
    assert _fact(turn) not in str(bot.provider.requests[0].messages)


def test_stop_queries_only_visit_the_turn(engine):
    from storage.agent_transcript import _STOP_TOOLS, _STOP_WAITING_INPUT
    from storage.person_stop import _LAST_ACCEPTED

    with engine.connect() as conn:
        accepted = _LAST_ACCEPTED.where(session_turns.c.session_id == "sid").compile(
            dialect=engine.dialect, compile_kwargs={"literal_binds": True},
        )
        plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(accepted))]
        assert len(plan) == 1 and "SEARCH" in plan[0] and "ix_turns_session_started" in plan[0], plan
        for query in (_STOP_TOOLS, _STOP_WAITING_INPUT):
            plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(query), {"tid": "turn"})]
            assert not any("TEMP B-TREE" in line for line in plan)
            assert not any(line.startswith(("SCAN messages", "SCAN message_deliveries", "SCAN agent_events")) for line in plan)
            assert sum(line.startswith("SEARCH") for line in plan) == 2, plan


@pytest.mark.parametrize("boundary", ["return", "new_work"])
async def test_deferred_stop_requires_unchanged_history(engine, session, tmp_path, boundary, monkeypatch):
    """A missed projection must not let an old fact cross a branch or a real input."""
    from storage import context_return, restore_points
    from tests.test_restore_points import _save
    from tests.test_vibey_agent import _owner_settled

    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    empty = _save(engine, session)
    harness = _Harness(engine, tmp_path, "avibe", _tool_turn())
    request = harness.request("stopped branch")
    harness.controller._native_start(request.context)
    with engine.begin() as conn:
        turn = _stop(conn, _turn(request.context))
    with monkeypatch.context() as interrupted:
        interrupted.setattr("storage.person_stop.finish_vibey", lambda *a, **k: None)
        assert not await harness.agent.recover_runtime_state(session_id=session)
    if boundary == "return":
        context_return.switch(engine, session, empty, save_present=False)
    else:
        newer = harness.request("different request")
        harness.controller._native_start(newer.context)
        _owner_settled(engine, newer)
    await harness.agent.handle_message(harness.request("next"))
    history = harness.provider.requests[0].messages
    assert history[-1].content[-1].text == "next"
    assert _fact(turn) not in str(history)


@pytest.mark.parametrize("failure", ["terminal", "recovery"])
async def test_optional_projection_cannot_prevent_stop_or_the_next_real_request(engine, session, tmp_path, failure):
    harness = _Harness(engine, tmp_path, "avibe", _tool_turn())
    first = harness.request("Old work")
    tid = _turn(first.context)
    harness.controller._native_start(first.context)
    if failure == "terminal":
        await harness.agent.store.consume_input(session, f"dlv_{tid}", UserMessage((text("Old work"),)))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_stop AFTER INSERT ON messages WHEN NEW.id LIKE 'stop:%' "
                             "BEGIN SELECT RAISE(FAIL, 'projection fault'); END")
        turn = _stop(conn, tid)
        assert turn["state"] == "terminal" and json.loads(turn["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    await harness.agent.handle_message(harness.request("Next"))
    assert harness.provider.requests[0].messages[-1].content[-1].text == "Next"
    with engine.connect() as conn:
        assert not conn.scalar(select(messages.c.id).where(messages.c.id == f"stop:{tid}"))
        assert not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == f"pending_stop:{session}"))


async def test_only_person_joining_an_unconfirmed_interrupt_gets_the_join_flag(managers):
    manager, _, _, _, _ = managers
    # This test needs an unconfirmed durable claim, not a signal before the claim.
    manager._probe_stop_writer = AsyncMock(return_value=None)
    await _activate(manager)
    entered, release = asyncio.Event(), asyncio.Event()

    async def interrupt(_):
        entered.set()
        await release.wait()
        return True

    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=interrupt)
    first = asyncio.create_task(manager.cancel("ses_fsm", person_stop=True))
    ordinary = {"ok": True, "session_id": "ses_fsm", "status": "cancel_requested"}
    try:
        await asyncio.wait_for(entered.wait(), 3)
        joined = await manager.cancel("ses_fsm", person_stop=True)
        assert await manager.cancel("ses_fsm") == ordinary
    finally:
        release.set()
        initial = await first
    assert joined == {**ordinary, "joined_existing_interrupt": True}
    assert initial == ordinary
    # Still waiting for the Turn to finish, but the interrupt is already accepted.
    assert await manager.cancel("ses_fsm", person_stop=True) == ordinary
    signal.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["accepted", "refused", "timeout", "fault", "replaced", "terminal"])
async def test_room_waits_for_only_the_joined_interrupt(managers, monkeypatch, outcome):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    # The first press must claim before signaling. Even a timed-out probe
    # on either follower must join that claim rather than signal again.
    manager._probe_stop_writer = AsyncMock(side_effect=[None, asyncio.TimeoutError(), asyncio.TimeoutError()])
    entered, release, both_joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = manager.deliver
    joins = []

    async def interrupt(context):
        entered.set()
        await release.wait()
        if outcome == "refused":
            context.platform_specific["stop_failure_reason"] = "refused"
            return False
        return True

    async def observe(*args, **kwargs):
        result = await original(*args, **kwargs)
        if result.reason == "joined_unconfirmed_interrupt":
            joins.append(result)
            if len(joins) == 2:
                both_joined.set()
        return result

    def fail_read(conn, cursor, sql, *args):
        if sql.startswith("SELECT session_turns.control_state, session_turns.control_receipt_outcome"):
            raise RuntimeError("read failed")

    if outcome == "timeout":
        monkeypatch.setattr("core.session_turns._ROOM_STOP_JOIN_WAIT_SECONDS", 0.1)
    if outcome == "fault":
        event.listen(engine, "before_cursor_execute", fail_read)
    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=interrupt)
    manager.deliver = observe

    async def press():
        return await manager.cancel("ses_fsm", person_stop=True, wait_for_interrupt=True)

    first = asyncio.create_task(press())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        followers = asyncio.gather(press(), press())
        await asyncio.wait_for(both_joined.wait(), 3)
        if outcome in ("accepted", "refused"):
            assert not followers.done()
            release.set()
        elif outcome == "terminal":
            # The work can finish before its interrupt has any receipt.
            with engine.begin() as conn:
                store.terminalize_turn(conn, tid, outcome="completed", settled_by="terminal_result",
                                       evidence_kind="terminal_result")
        elif outcome == "replaced":
            with engine.begin() as conn:
                conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
                    control_attempt_id="different", control_state="waiting_terminal", control_receipt_outcome="accepted"))
        results = await asyncio.wait_for(followers, 2)
    finally:
        release.set()
        if outcome == "fault":
            event.remove(engine, "before_cursor_execute", fail_read)
        initial = await first
    ordinary = {"ok": True, "session_id": "ses_fsm", "status": "cancel_requested"}
    expected = ordinary if outcome in ("accepted", "terminal") else {
        **ordinary, "joined_existing_interrupt": True, "backend": "codex"}
    assert results == [expected, expected]
    if outcome == "refused":
        assert not initial["ok"] and initial["backend"] == "codex"
    signal.assert_awaited_once()


async def test_room_second_stop_during_early_signal_shares_acceptance(managers, monkeypatch):
    from dataclasses import replace
    from tests.test_quota_continuation import _im_stop

    manager, _, _, _, _ = managers
    tid, _ = await _activate(manager)
    entered, following, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    manager._probe_stop_writer = AsyncMock(side_effect=asyncio.TimeoutError)
    early = manager._early_person_stop

    async def observe(sid):
        if entered.is_set():
            following.set()
        return await early(sid)

    async def interrupt(_, request):
        assert request.context.platform_specific['turn_token'] == tid
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(manager, '_early_person_stop', observe)
    signal = AsyncMock(side_effect=interrupt)
    handler, context, send = _im_stop(manager, signal)
    first = asyncio.create_task(handler.handle_im_stop(context))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(handler.handle_im_stop(replace(context, platform_specific=dict(context.platform_specific))))
        await asyncio.wait_for(following.wait(), 3)
        assert not second.done()
    finally:
        release.set()
    assert await asyncio.wait_for(asyncio.gather(first, second), 3) == [True, True]
    await _wait_for_stop_record(manager, tid)
    signal.assert_awaited_once()
    send.assert_not_awaited()


@pytest.mark.parametrize("captured", [True, False])
async def test_legacy_room_failure_never_reports_a_rebound_backend(managers, monkeypatch, captured):
    from core.session_turns import Turn

    manager, _, _, _, _ = managers
    monkeypatch.setattr(manager, "_durable_schema_available", lambda: False)
    manager.controller.resolve_agent_for_context = lambda _: "claude"
    manager.controller.command_handler.handle_stop = AsyncMock(return_value=False)
    ctx = _context()
    if not captured:
        ctx.platform_specific.pop("agent_session_target")
    manager.in_flight["ses_fsm"] = Turn(task=asyncio.current_task(), context=ctx)
    result = await manager.cancel("ses_fsm", person_stop=True, wait_for_interrupt=True)
    assert not result["ok"] and result.get("backend") == ("codex" if captured else None)


async def test_room_does_not_wait_for_a_finished_ambiguous_interrupt(managers):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
            control_state="reconciling", control_mode="stop_only", control_attempt_id="old",
            control_receipt_outcome="unknown"))
    manager._joined_interrupt_accepted = AsyncMock()
    manager.controller.command_handler.handle_stop.return_value = False
    result = await manager.cancel("ses_fsm", person_stop=True, wait_for_interrupt=True)
    assert not result["ok"] and result["code"] == "stop_unknown" and result["backend"] == "codex"
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    manager._joined_interrupt_accepted.assert_not_awaited()


async def _wait_for_stop_record(manager, tid):
    # Under contention the person gets the answer before the receipt writer finishes.
    if note := manager._early_stops.get(tid):
        await asyncio.wait_for(asyncio.shield(note.task), 3)


@pytest.mark.parametrize("case", ["im", "web", "cleanup", "refusal", "not_person", "completed", "refresh"])
async def test_control_winner_and_accepted_native_successor(managers, case):
    manager, restarted, db, _, starts = managers
    turn_id, context = await _activate(manager)
    manager.controller.session_turns = manager
    if case == "refusal":
        async def refused(ctx):
            ctx.platform_specific["stop_failure_reason"] = "refused"
            return False

        manager.controller.command_handler.handle_stop = refused
    if case in ("im", "refusal"):
        handler = CommandHandlers.__new__(CommandHandlers)
        handler.controller = manager.controller
        handler._skip_bot_room = AsyncMock(return_value=False)
        context.platform = "telegram"
        im_client = SimpleNamespace(send_message=AsyncMock())
        handler._get_im_client = lambda _ctx: im_client
        handler._get_channel_context = lambda ctx: ctx
        handler._t = lambda key, **_kw: key
        handler.handle_stop = AsyncMock(return_value=False)
        assert await handler.handle_im_stop(context) == (case != "refusal")
        assert im_client.send_message.await_count == int(case == "refusal")
        assert handler.handle_stop.await_count == int(case == "refusal")
    else:
        result = await manager.cancel("ses_fsm", person_stop=case != "not_person")
        assert result["ok"] == (case != "refusal")
    await _wait_for_stop_record(manager, turn_id)
    with db.begin() as conn:
        before = store.get_turn(conn, turn_id)
        assert not before["terminal_at"]
        if case in ("im", "web"):
            assert json.loads(before["control_receipt_json"])["origin"] == "person_stop"
        if case == "refusal":
            assert before["control_state"] == "refused"
        turn = store.terminalize_turn(
            conn, turn_id, outcome="completed" if case == "completed" else "canceled",
            settled_by={"refresh": "backend_refresh", "completed": "terminal_result"}.get(case, "stopped"),
            evidence_kind="terminal_result",
        )["turn"]
    assert len(starts) == 1
    if case not in {"im", "web", "cleanup"}:
        assert "ending" not in json.loads(turn["terminal_evidence_json"])
        return
    assert json.loads(turn["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    restarted.controller.session_turns = restarted
    handler = SimpleNamespace(controller=restarted.controller, sessions=None)
    config = SimpleNamespace(include_time_info=False, include_user_info=False)
    adapter = SimpleNamespace(controller=restarted.controller, config=config)
    for step in ("no_write", "accept", "after") if case != "im" else ("unknown", "after"):
        ctx = _context()
        admission = await restarted.deliver(DeliveryRequest("ses_fsm", "p3", "Next"), context=ctx)
        tid = admission.turn_id
        assert tid
        ctx.platform_specific["turn_token"] = tid
        request = SimpleNamespace(input_metadata=AgentInputMetadata(source="web"))
        await MessageHandler._attach_backend_handoff(handler, ctx, "codex", request)
        rendered = BaseAgent.render_input(adapter, "Next", request.input_metadata)
        assert rendered == ("" if step == "after" else _fact(turn) + "\n") + "[Input: web]\nNext"
        with db.begin() as conn:
            if step == "accept":
                if case == "cleanup":
                    conn.exec_driver_sql("CREATE TRIGGER fail_cleanup AFTER DELETE ON state_meta "
                                         "WHEN OLD.key='pending_stop:ses_fsm' BEGIN SELECT RAISE(FAIL, 'cleanup'); END")
                owner = store.get_turn(conn, tid)
                assert store.bind_native_start(conn, tid, expected_version=owner["version"], runtime_key="rt",
                                               runtime_turn_id=tid, native_turn_id=tid)
                if case == "cleanup":
                    conn.exec_driver_sql("DROP TRIGGER fail_cleanup")
                    assert conn.scalar(select(state_meta.c.key).where(state_meta.c.key == "pending_stop:ses_fsm"))
                assert store.materialize_start_acceptance(conn, turn_id=tid, evidence={})
            if step == "unknown":
                assert store.mark_start_unknown(conn, tid, expected_version=store.get_turn(conn, tid)["version"], receipt={})
            outcome = {"accept": "completed", "unknown": "failed"}.get(step, "not_written")
            assert store.terminalize_turn(conn, tid, outcome=outcome,
                                          settled_by=None, evidence_kind="fixture")["changed"]


@pytest.mark.parametrize("backend", ["codex", "claude"])
async def test_native_projection_fault_does_not_block_input(managers, backend, monkeypatch, caplog):
    from storage import person_stop

    manager, _, db, _, _ = managers
    manager.controller.session_turns = manager
    handler = SimpleNamespace(controller=manager.controller, sessions=None)
    ctx = _context()
    ctx.platform_specific["turn_token"] = "successor"
    metadata = AgentInputMetadata(source="web")
    request = SimpleNamespace(input_metadata=metadata)

    def fail(*args):
        raise RuntimeError("private details")

    monkeypatch.setattr(person_stop, "native_context", fail)
    await MessageHandler._attach_backend_handoff(handler, ctx, backend, request)
    assert request.input_metadata is metadata
    assert caplog.text.count("Stop context") == 1 and "private details" not in caplog.text


@pytest.mark.parametrize("entry", ["web", "running", "running_busy", "inline", "missing_runtime", "prior_control"])
async def test_person_origin_survives_control_entry(managers, monkeypatch, entry):
    manager, _, db, _, _ = managers
    tid, ctx = await _activate(manager)
    controller = manager.controller
    controller.session_turns = manager
    if entry == "web":
        import httpx
        from core import internal_server
        from vibe import internal_client, ui_server

        app = internal_server.create_app(controller)
        manager.bind_context(_context)
        endpoint = SimpleNamespace(base_url="http://testserver", headers={}, descriptor=None)
        monkeypatch.setattr(internal_client, "_resolve_endpoint_async", AsyncMock(return_value=endpoint))
        monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.ASGITransport(app=app))
        monkeypatch.setattr(ui_server, "_projects_engine", lambda: db)
        await ui_server.sessions_cancel("ses_fsm")
    elif entry in ("running", "running_busy"):
        from core.services.running_agents import _settle_workbench_turn

        if entry == "running_busy":
            manager._probe_stop_writer = AsyncMock(side_effect=asyncio.TimeoutError)
        assert (await _settle_workbench_turn(controller, "ses_fsm", backend="codex"))["ok"]
    elif entry == "inline":
        handler = MessageHandler.__new__(MessageHandler)
        handler.controller = controller
        handler.session_handler = SimpleNamespace(get_base_session_id=lambda _: "base")
        handler._get_session_key = lambda _ctx: "slack::C1"
        handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=AsyncMock())
        handler._t = lambda key, **_kw: key
        ctx.platform = "slack"
        assert await handler._handle_inline_stop(ctx)
    else:
        if entry == "prior_control":
            assert (await manager.cancel("ses_fsm"))["ok"]
        manager._active_identity = lambda *_: None
        assert (await manager.cancel("ses_fsm", person_stop=True))["reason"] == "runtime_gone"
    await _wait_for_stop_record(manager, tid)
    with db.begin() as conn:
        if entry in ("web", "running", "running_busy", "inline"):
            assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"
            store.terminalize_turn(conn, tid, outcome="canceled", settled_by="stopped", evidence_kind="terminal_result")
        evidence = json.loads(store.get_turn(conn, tid)["terminal_evidence_json"])
        if entry == "prior_control":
            assert "ending" not in evidence
        else:
            assert evidence["ending"]["cause"] == "person_stop"


@pytest.mark.parametrize("guard", ["reset", "run"])
async def test_run_and_reset_cannot_claim_person_control(managers, guard):
    from core.session_turns import DeliveryResult

    manager, _, db, _, _ = managers
    tid, _ = await _activate(manager)
    manager.deliver = AsyncMock(return_value=DeliveryResult(None, None, "waiting_terminal"))
    options = {"reset_turn_id": tid} if guard == "reset" else {"agent_run_id": "run"}
    assert (await manager.cancel("ses_fsm", person_stop=True, **options))["ok"]
    assert not manager.deliver.await_args.args[0].person_stop


@pytest.mark.parametrize("guard", ["start", "control"])
async def test_stop_requires_accepted_start_and_live_control(managers, guard):
    manager, _, db, _, _ = managers
    if guard == "start":
        tid = (await manager.deliver(DeliveryRequest("ses_fsm", "p3", "new"), context=_context())).turn_id
    else:
        tid, _ = await _activate(manager)
    with db.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
            control_state="interrupting" if guard == "start" else "refused", control_mode="stop_only",
            control_receipt_json='{"origin":"person_stop"}',
        ))
        turn = store.terminalize_turn(conn, tid, outcome="canceled", settled_by="stopped", evidence_kind="terminal_result")["turn"]
        assert "ending" not in json.loads(turn["terminal_evidence_json"])


@pytest.mark.usefixtures("the_old_way")
async def test_context_marker_is_neither_activity_nor_new_work(engine, session, tmp_path):
    from storage.agent_transcript import _turn_origin, committed_final
    from tests.agent_core.fakes import assistant

    harness = _Harness(engine, tmp_path, "avibe", [])
    request = harness.request("Old work")
    tid = _turn(request.context)
    harness.controller._native_start(request.context)
    await harness.agent.store.consume_input(session, f"dlv_{tid}", UserMessage((text("Old work"),)))
    await harness.agent.store.append_response(session, assistant("Already answered"), final=True)
    with engine.begin() as conn:
        before = messages_service.get_inbox_session(conn, session)
        assert before and before["last_message_author"] == "agent"
        _stop(conn, tid)
        assert conn.scalar(select(messages.c.context_seq).where(messages.c.id == f"stop:{tid}"))
        assert _turn_origin(conn, session).turn_id == tid
        assert committed_final(conn, session, tid) is not None
        after = messages_service.get_inbox_session(conn, session)
        assert after["last_message_author"] == before["last_message_author"]
        assert after["last_activity_at"] == before["last_activity_at"]


def _fail_pending_read(engine, session_id, *, at=1, error=RuntimeError):
    reads = 0

    def fail(conn, cursor, sql, args, *rest):
        nonlocal reads
        if sql.startswith("SELECT") and f"pending_stop:{session_id}" in args:
            reads += 1
            if reads == at:
                raise error("private pointer contents")

    event.listen(engine, "before_cursor_execute", fail)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("case", ["ordinary", "stopped", "read", "recheck"])
async def test_stop_read_cannot_cost_vibey_an_answer(engine, session, tmp_path, caplog, case):
    harness = _Harness(engine, tmp_path, "avibe", _tool_turn())
    if case != "ordinary":
        first = harness.request("Old work")
        harness.controller._native_start(first.context)
        with engine.begin() as conn:
            stopped = _stop(conn, _turn(first.context))
            assert stopped["terminal_outcome"] == "canceled"
            assert json.loads(stopped["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    if case != "stopped":
        _fail_pending_read(engine, session, at=2 if case == "recheck" else 1)
    await harness.agent.handle_message(harness.request("Next"))
    assert len(harness.provider.requests) == 2 and not harness.controller.terminals[-1]["is_error"]
    history = harness.provider.requests[0].messages
    assert history[-1].content[-1].text == "Next"
    if case != "ordinary":
        assert (_fact(stopped) in str(history)) == (case == "stopped")
        assert "Old work" in str(history)
    assert caplog.text.count("Could not finish Stop context") == int(case != "stopped")
    assert "private pointer contents" not in caplog.text


async def test_stop_read_cannot_undo_native_acceptance(managers, caplog):
    gate, _, db, _, _ = managers
    _fail_pending_read(db, "ses_fsm")
    tid, _ = await _activate(gate)
    with db.connect() as conn:
        turn = store.get_turn(conn, tid)
        assert (turn["state"], turn["start_receipt_outcome"]) == ("active", "accepted")
    assert caplog.text.count("Could not clear Stop context") == 1
    assert "private pointer contents" not in caplog.text


async def test_stop_read_does_not_swallow_cancellation(managers):
    gate, _, db, _, _ = managers
    _fail_pending_read(db, "ses_fsm", error=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await _activate(gate)
