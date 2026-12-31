"""A held writer may delay recording a person's Stop, not reaching the live Agent."""

import asyncio
import gc
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from core.native_dispatch_phase import mark_backend_dispatch_attempted
from core.session_turns import DeliveryRequest, Turn
from modules.agents.service import AgentService
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions, state_meta
from tests.test_im_stop_response import invoke_im_stop
from tests.test_quota_continuation import SID, _claim, _cut, _im_stop, _observe, _web_stop
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401


async def _recorded(manager, tid):
    if note := manager._early_stops.get(tid):
        await asyncio.wait_for(asyncio.shield(note.task), 3)


@pytest.mark.parametrize("surface", ["web", "im"])
@pytest.mark.parametrize("old_switch", [True, False])
async def test_writer_cannot_delay_live_stop_or_its_answer(managers, surface, old_switch, monkeypatch):
    """Two presses, one signal. Delivered terminal beats replay after its normal retry window."""
    manager, _, engine, other, starts = managers
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="experimental.quota_auto_continue",
                     value_json=json.dumps({"enabled": old_switch}), updated_at="2026-01-01"))
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    tid, ctx = await _activate(manager, text="separate work")
    mark_backend_dispatch_attempted(ctx)
    holder = asyncio.create_task(asyncio.Event().wait())
    manager.in_flight[SID] = Turn(holder, ctx, logical_turn_id=tid)
    manager.TERMINAL_WRITE_RETRY_SECONDS = 0.2
    signals = []
    if surface == "web":
        cancel = _web_stop(manager, engine, monkeypatch)

        async def press():
            response, status = await cancel(SID)
            assert status == 200 and json.loads(response.body)["status"] == "cancel_requested"
    else:
        async def press():
            await invoke_im_stop(manager, SID, inline=False)

    async def interrupt(captured):
        signals.append((time.monotonic() - pressed, captured.platform_specific["turn_token"]))
        manager.on_terminal_result(ctx, is_error=True)
        manager.on_terminal_delivery_complete(ctx)
        await asyncio.sleep(0)
        return True

    manager.controller.command_handler.handle_stop = interrupt
    ready, released = threading.Event(), threading.Event()

    def writer():
        with other.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            ready.set()
            released.wait(2)
        released.set()

    writer_task = asyncio.create_task(asyncio.to_thread(writer))
    try:
        assert await asyncio.to_thread(ready.wait, 2)
        pressed = time.monotonic()
        answers = await asyncio.gather(press(), press(), return_exceptions=True)
        await asyncio.sleep(0.02)
        assert len(signals) == 1 and signals[0][0] < 1 and signals[0][1] == tid
        assert time.monotonic() - pressed < 1 and not released.is_set()
        assert answers == [None, None]
        await writer_task
        await _recorded(manager, tid)
        with engine.connect() as conn:
            row = store.get_turn(conn, tid)
            assert row["terminal_outcome"] == "canceled" and row["settled_by"] == "stopped"
            assert json.loads(row["terminal_evidence_json"])["ending"]["turn_id"] == tid
            assert tid in conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == f"pending_stop:{SID}"))
            assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
        assert not _claim(manager, wait) and len(starts) == 2 and len(signals) == 1
    finally:
        released.set()
        await writer_task
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)


@pytest.fixture
def no_collection():
    """Python 3.15 may look through this whole process at any moment: longer than the 0.15 s a free writer is waited for."""
    gc.collect()
    gc.disable()
    yield
    gc.enable()


@pytest.mark.parametrize("brief_hold", [False, True])
async def test_free_writer_uses_the_ordinary_claim_before_signal(managers, brief_hold, monkeypatch, no_collection):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    claims = []

    async def interrupt(_):
        with engine.connect() as conn:
            claims.append(store.get_turn(conn, tid)["control_state"])
        return True

    manager.controller.command_handler.handle_stop = interrupt
    if brief_hold:
        busy = threading.Event()
        probe = manager._stop_writer_available

        def observe():
            free = probe()
            if not free:
                busy.set()
            return free

        monkeypatch.setattr(manager, "_stop_writer_available", observe)
        with other.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            request = asyncio.create_task(manager.cancel(SID, person_stop=True))
            assert await asyncio.to_thread(busy.wait, 1)
            await asyncio.sleep(0.02)
        result = await request
    else:
        result = await manager.cancel(SID, person_stop=True)
    assert result == {"ok": True, "session_id": SID, "status": "cancel_requested"}
    assert claims == ["interrupting"] and not manager._early_stops


async def test_restored_native_owner_needs_no_pre_restart_runtime_gate(managers):
    """A restored poll has a matching native id but no process-local AgentService gate."""
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    service = manager.controller.agent_service = AgentService(manager.controller)
    agent = service.agents["opencode"] = SimpleNamespace(handle_stop=AsyncMock(return_value=True))

    async def interrupt(ctx):
        return await service.handle_stop("opencode", SimpleNamespace(context=ctx))

    manager.controller.command_handler.handle_stop = interrupt
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        answer = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
        assert answer["status"] == "cancel_requested"
    await _recorded(manager, tid)
    # A fresh press and a late recovery pass after the durable receipt
    # still share the same acceptance, even without a projection.
    assert await manager.cancel(SID, person_stop=True) == {
        "ok": True, "session_id": SID, "status": "cancel_requested",
    }
    await manager.recover_durable_delivery_state(SID)
    agent.handle_stop.assert_awaited_once()
    payload = agent.handle_stop.await_args.args[0].context.platform_specific
    # Nor does the Stop name the runtime turn of the Avibe that is gone: its own ending would be dropped with it.
    assert payload["turn_token"] == tid and "agent_runtime_turn_token" not in payload
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.parametrize("replacement,unknown", [(False, False), (True, False), (True, True)])
async def test_start_whose_native_bind_timed_out_is_already_running(managers, replacement, unknown):
    manager, _, engine, other, _ = managers
    ctx = _context()
    tid = (await manager.deliver(DeliveryRequest(SID, "p3", "start"), context=ctx)).turn_id
    ctx.platform_specific.update(turn_token=tid, agent_runtime_turn_key="key", agent_runtime_turn_token="token")
    mark_backend_dispatch_attempted(ctx)
    holder = asyncio.create_task(asyncio.Event().wait())
    manager.in_flight[SID] = Turn(holder, ctx, logical_turn_id=tid)
    if replacement:
        await manager.deliver(DeliveryRequest(SID, "p0", "preserve this"), context=_context())
        with engine.connect() as conn:
            prior = store.get_turn(conn, tid)
            assert prior["control_state"] == "pending"
    event.listen(engine, "checkout", lambda db, *_: db.execute("PRAGMA busy_timeout=10"))
    try:
        with other.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            await manager.schedule_native_start(ctx, backend="codex", runtime_key="key", runtime_turn_id="token")
            assert tid not in manager._pending_native_starts
            with engine.connect() as conn:
                assert store.get_turn(conn, tid)["state"] == "starting"
            if unknown:
                async def failed(_):
                    lock.rollback()
                    return False

                manager.controller.command_handler.handle_stop.side_effect = failed
            result = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
            if unknown:
                assert result["code"] == "stop_unknown"
            else:
                assert result["ok"]
            manager.controller.command_handler.handle_stop.assert_awaited_once_with(ctx)
        await _recorded(manager, tid)
        if replacement and not unknown:
            manager._active_identity = lambda *_: (tid, "bound-late")
            await manager.schedule_native_start(ctx, backend="codex", runtime_key="key", runtime_turn_id="token")
            await manager._run_pending_interrupt(SID, tid)
        with engine.connect() as conn:
            saved = store.get_turn(conn, tid)
            assert saved["control_receipt_outcome"] == ("unknown" if unknown else "accepted")
            if replacement:
                assert not store.person_stop_origin(saved) and not saved["control_successor_turn_id"]
                assert store.get_delivery(conn, prior["control_successor_delivery_id"])["priority"] == "p1"
        manager.controller.command_handler.handle_stop.assert_awaited_once()
    finally:
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)


@pytest.mark.parametrize("reason", ["refused", "not_active"])
async def test_definitive_negative_allows_a_fresh_interrupt(managers, reason):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    attempted = asyncio.Event()
    calls = []

    async def interrupt(ctx):
        calls.append(ctx.platform_specific["turn_token"])
        if len(calls) == 1:
            attempted.set()
            ctx.platform_specific["stop_failure_reason"] = reason
            return False
        return True

    manager.controller.command_handler.handle_stop = interrupt
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        first = asyncio.create_task(manager.cancel(SID, person_stop=True))
        await asyncio.wait_for(attempted.wait(), 1)
        assert tid not in manager._early_stops
        if reason == "refused":
            second = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
            assert second["status"] == "cancel_requested"
            assert (await asyncio.wait_for(first, 1))["status"] == "cancel_requested"
    assert (await first)["status"] == "cancel_requested"
    await _recorded(manager, tid)
    assert calls == [tid, tid]
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.parametrize("reason", ["exception", "missing"])
async def test_ambiguous_interrupt_does_not_prevent_release_when_runtime_is_gone(managers, reason):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")

        async def interrupt(ctx):
            if signal.await_count > 1:
                ctx.platform_specific["stop_failure_reason"] = "not_active"
                return False
            lock.rollback()
            if reason == "exception":
                raise RuntimeError("interrupt outcome unknown")
            return False

        signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=interrupt)
        result = await manager.cancel(SID, person_stop=True)
    assert result["code"] == "stop_unknown" and not result["ok"]
    signal.assert_awaited_once()
    manager._active_identity = lambda *_: None
    released = await manager.cancel(SID, person_stop=True)
    assert released["status"] == "stale_released" and released["reason"] == "runtime_gone"
    signal.assert_awaited_once()
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["state"] == "terminal"
    assert tid not in manager._unknown_interrupts


@pytest.mark.parametrize("behind", ["message", "task", "scan", "nothing", "non_person", "crash"])
async def test_stopping_exited_codex_launches_the_claimed_successor_now(managers, monkeypatch, behind):
    """HFR-002: releasing a dead program must not leave its successor waiting for a sweep."""
    from core.session_turns import SessionTurnManager
    from modules.agents.codex.agent import CodexAgent
    from storage import person_stop
    from tests.test_person_stop import _fact
    from tests.test_person_stop_row import _rows
    from tests.test_quota_retry_completion import _accept
    from tests.test_workbench_stop_wait import _queue_task

    manager, _, engine, _, starts = managers
    tid, ctx = await _activate(manager)
    entered = asyncio.Event()

    async def dispatch(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
    await SessionTurnManager._run(manager, SID, ctx, "primary", logical_turn_id=tid, durable_preallocated=True)
    await asyncio.wait_for(entered.wait(), 3)
    primary = manager.in_flight[SID].task
    if behind == "task":
        _queue_task(engine)
        expected, text = "next-task", "Daily report"
    elif behind != "nothing":
        queued = await manager.deliver(DeliveryRequest(SID, "p3", "next"), context=_context())
        assert queued.state == "queued"
        expected, text = queued.delivery_id, "next"

    agent = object.__new__(CodexAgent)
    agent._session_mgr = SimpleNamespace(get_thread_id=lambda _: "thread")
    agent._turn_registry = SimpleNamespace(get_active_turn=lambda _: "native")
    agent._user_stopped_turn_ids = set()
    transport = SimpleNamespace(is_alive=False, _process=SimpleNamespace(returncode=1), send_request=AsyncMock())
    agent.transport_for_session = lambda _: transport

    signals = []

    async def stop(_, request):
        signals.append(request.context.platform_specific["turn_token"])
        if behind == "crash":
            await manager._terminalize_durable_turn_async(tid, "failed", settled_by="terminal_result")
        return await agent.handle_stop(request)

    _im_stop(manager, stop)
    if behind == "scan":
        launch = manager._launch_persisted_turn
        observations = []

        async def race(turn, *args):
            # Race recovery before the successor has even installed its projection.
            if not observations:
                page, _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
                observations.extend(page)
                for item in page:
                    await manager.recover_runtime_delivery_observation(item)
            return await launch(turn, *args)

        monkeypatch.setattr(manager, "_launch_persisted_turn", race)
    try:
        result = await manager.cancel(SID, person_stop=behind != "non_person", wait_for_interrupt=True)
    finally:
        if not primary.done():
            primary.cancel()
            await asyncio.gather(primary, return_exceptions=True)
    transport.send_request.assert_not_awaited()
    with engine.connect() as conn:
        row = store.get_turn(conn, tid)
        marks = _rows(conn)
        if behind == "crash":
            assert row["terminal_outcome"] == "failed" and not marks
            assert "ending" not in json.loads(row["terminal_evidence_json"])
            return
        assert result["ok"] and (row["terminal_outcome"], row["settled_by"]) == ("canceled", "adapter_not_active")
        assert len(marks) == int(behind != "non_person")
        owner = store.active_turn(conn, SID)
        if behind == "nothing":
            assert starts == [(tid, "primary")] and owner is None
            return
        assert owner["initial_delivery_id"] == expected and not owner["control_state"]
        assert starts == [(tid, "primary"), (owner["id"], text)]
        if behind == "scan":
            assert [item.turn_id for item in observations] == [owner["id"]]
    assert person_stop.native_context(engine, SID, owner["id"], "codex") == (
        None if behind == "non_person" else _fact(row)
    )
    # A later recovery pass must not replay either the launch or the old Stop.
    with engine.begin() as conn:
        _accept(conn, owner["id"])
    page, _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
    for item in page:
        await manager.recover_runtime_delivery_observation(item)
    assert signals == [tid] and starts == [(tid, "primary"), (owner["id"], text)]


@pytest.mark.parametrize("retry", ["free", "free_slow_probe", "busy", "recovery", "child_exit"])
async def test_codex_retry_after_unclear_interrupt(managers, monkeypatch, retry):
    from modules.agents.codex.agent import CodexAgent

    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    agent = object.__new__(CodexAgent)
    agent._session_mgr = SimpleNamespace(get_thread_id=lambda _: "thread")
    agent._turn_registry = SimpleNamespace(get_active_turn=lambda _: "native")
    agent._user_stopped_turn_ids = set()
    agent._event_handler = SimpleNamespace(clear_pending=lambda _: SimpleNamespace())
    agent._remove_ack_reaction = AsyncMock()
    agent.controller = SimpleNamespace(emit_agent_message=AsyncMock())
    transport = SimpleNamespace(is_alive=True)
    agent.transport_for_session = lambda _: transport
    calls = []

    async def stop(_, request):
        calls.append(request.context.platform_specific["turn_token"])
        return await agent.handle_stop(request)

    _im_stop(manager, stop)
    with other.connect() as lock:
        async def rpc(method, params):
            lock.rollback()
            if len(calls) == 1:
                raise TimeoutError("interrupt lost")
            return {}

        transport.send_request = AsyncMock(side_effect=rpc)
        transport._process = SimpleNamespace(returncode=None)
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        result = await manager.cancel(SID, person_stop=True)
        assert result["code"] == "stop_unknown" and calls == [tid]
        if retry == "child_exit":
            # Unlike a missing registry entry, this proves the Turn cannot continue.
            transport.is_alive, transport._process.returncode = False, 1
            await manager.recover_durable_delivery_state(SID)
            assert calls == [tid, tid] and transport.send_request.await_count == 1
            with engine.connect() as conn:
                assert store.get_turn(conn, tid)["settled_by"] == "adapter_not_active"
            return
        if retry == "recovery":
            # The adapter lost its local handle, not proof that the native Turn ended.
            agent._turn_registry.get_active_turn = lambda _: None
            await manager.recover_durable_delivery_state(SID)
            assert calls == [tid, tid]
            with engine.connect() as conn:
                row = store.active_turn(conn, SID)
                assert row["id"] == tid and row["control_receipt_outcome"] == "unknown"
                assert json.loads(row["control_receipt_json"])["reason"] == "not_active"
            return
        if retry == "busy":
            lock.exec_driver_sql("BEGIN IMMEDIATE")
        elif retry == "free_slow_probe":
            # Force the exact slow-runner order with a gate (no sleep): the DB write lock is free,
            # but _probe_stop_writer() expires its 0.15s budget so _early_person_stop takes the
            # note.task road and returns interrupt_accepted=True while recording asynchronously.
            probe_entered = asyncio.Event()

            async def slow_probe():
                probe_entered.set()
                raise asyncio.TimeoutError

            monkeypatch.setattr(manager, "_probe_stop_writer", slow_probe)
        second = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 2)
        assert second["status"] == "cancel_requested" and calls == [tid, tid]
        if retry == "busy":
            assert second.get("interrupt_accepted") is True
        elif retry == "free_slow_probe":
            assert probe_entered.is_set()
            assert second.get("interrupt_accepted") is True
        else:
            # When the DB is free, either order is valid: inline receipt (interrupt_accepted absent)
            # or early-stop note.task (interrupt_accepted=True) if the 0.15s probe lost to CPU load.
            assert second.get("interrupt_accepted") in (None, True)
            if not second.get("interrupt_accepted"):
                with engine.connect() as conn:
                    assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"
    await _recorded(manager, tid)
    assert transport.send_request.await_count == 2 and tid not in manager._unknown_interrupts
    agent.controller.emit_agent_message.assert_awaited_once()
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"
    await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
    await _assert_next_stop_fact(manager, engine, tid)


async def _assert_next_stop_fact(manager, engine, tid):
    from storage import person_stop
    from tests.test_person_stop import _fact

    with engine.connect() as conn:
        row = store.get_turn(conn, tid)
        assert (row["terminal_outcome"], row["settled_by"]) == ("canceled", "stopped")
        assert json.loads(row["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    context = _context()
    context.platform_specific["agent_session_target"]["agent_backend"] = row["backend"]
    successor = await manager.deliver(DeliveryRequest(SID, "p3", "next"), context=context)
    assert person_stop.native_context(engine, SID, successor.turn_id, row["backend"]) == _fact(row)


@pytest.mark.parametrize("case", [
    "accepted", "retry", "retry_busy", "unknown", "im_unknown", "successor", "replaced", "handoff",
])
async def test_claude_stop_during_signal(managers, monkeypatch, case):
    """Recovery cannot retry an ambiguous interrupt. A fresh press can, until that Turn ends."""
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    manager, _, engine, other, starts = managers
    controller = _StubController()
    agent = ClaudeAgent(controller)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend="claude"))
    def claude_context(sid):
        context = _context(sid)
        context.platform_specific["agent_session_target"]["agent_backend"] = "claude"
        context.platform_specific["backend_composite_session_id"] = sid
        return context

    manager.controller.resolve_agent_for_context = lambda _: "claude"
    manager._build_context = claude_context
    ctx = claude_context(SID)
    tid = (await manager.deliver(DeliveryRequest(SID, "p3", "work"), context=ctx)).turn_id
    ctx.platform_specific.update(turn_token=tid, agent_runtime_turn_token="runtime")
    manager.controller.agent_service._turn_gates[SID] = SimpleNamespace(
        backend="claude", token="runtime", runtime_started=True, context=ctx, agent=agent,
    )
    controller.receiver_tasks[SID] = asyncio.get_running_loop().create_future()
    controller.session_handler.active_sessions = {SID}
    if case in {"successor", "replaced"}:
        agent._pending_requests[SID] = [SimpleNamespace(context=ctx)]
    ends, calls = [], []
    entered = asyncio.Event()

    async def emit(_, ctx, output):
        if getattr(output, "outcome", None):
            ends.append((ctx.platform_specific["turn_token"], output.outcome.value))
            await manager._terminalize_durable_turn_async(ends[-1][0], "canceled", settled_by="stopped")

    replacement = SimpleNamespace(interrupt=AsyncMock(), disconnect=AsyncMock())

    async def stop(_, request):
        calls.append(request.context)
        if case == "replaced" and request.context.platform_specific.get("retry_interrupt_turn"):
            controller.claude_sessions[SID] = replacement
        entered.set()
        return await agent.handle_stop(request)

    monkeypatch.setattr("modules.agents.claude_agent.emit_output", emit)
    handler, incoming, send = _im_stop(manager, stop)

    async def interrupt():
        if client.interrupt.await_count == 1 and lock.in_transaction():
            lock.rollback()
        if case != "accepted":
            raise TimeoutError("no acknowledgement")

    client = SimpleNamespace(interrupt=AsyncMock(side_effect=interrupt), disconnect=AsyncMock())
    controller.claude_sessions[SID] = client
    await manager.schedule_native_start(ctx, backend="claude", runtime_key=SID, runtime_turn_id="runtime")
    with other.connect() as lock:
        if case in {"accepted", "retry_busy", "unknown", "im_unknown"}:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
        if case == "im_unknown":
            assert await asyncio.wait_for(handler.handle_im_stop(incoming), 2) is False
            send.assert_awaited_once()
            assert "error.stopFailed" in send.await_args.args[1]
            assert len(calls) == 1  # unknown outcome never sends a second interrupt via fallback
        else:
            result = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 2)
            assert len(calls) == 1
            if case == "accepted":
                assert result["interrupt_accepted"] and ends == [(tid, "stopped")]
            else:
                assert not result["ok"] and result["code"] == "stop_unknown"
    client.interrupt.assert_awaited_once()
    await _recorded(manager, tid)
    if case == "accepted":
        await _assert_next_stop_fact(manager, engine, tid)
        return
    await manager.recover_durable_delivery_state(SID)
    client.interrupt.assert_awaited_once()
    assert not ends
    if case == "handoff":
        # Unlike a handoff inside the adapter, this one precedes dispatch of the retry.
        next_ctx = claude_context(SID)
        queued = await manager.deliver(DeliveryRequest(SID, "p3", "next"), context=next_ctx)
        assert queued.state == "queued"
        calls.clear()
        join = manager._join_session_delivery_admission

        async def finish(session_id):
            monkeypatch.setattr(manager, "_join_session_delivery_admission", join)
            await join(session_id)
            await manager._terminalize_durable_turn_async(tid, "completed", settled_by="terminal_result")
            await manager._resume_post_terminal(SID)
            next_ctx.platform_specific.update(turn_token=starts[-1][0], agent_runtime_turn_token="new")
            agent._pending_requests[SID] = [SimpleNamespace(context=next_ctx)]
            gate = manager.controller.agent_service._turn_gates[SID]
            gate.token, gate.context = "new", next_ctx
            await manager.schedule_native_start(next_ctx, backend="claude", runtime_key=SID, runtime_turn_id="new")

        monkeypatch.setattr(manager, "_join_session_delivery_admission", finish)
        result = await manager.cancel(SID, person_stop=True)
        assert not calls and not ends
        client.interrupt.assert_awaited_once()
        client.disconnect.assert_not_awaited()
        with engine.connect() as conn:
            owner = store.active_turn(conn, SID)
            assert owner and owner["state"] == "active" and not owner["control_state"]
            assert starts == [(tid, "work"), (owner["id"], "next")]
        assert result["successor_running"]
        return
    if case == "replaced":
        assert (await manager.cancel(SID, person_stop=True))["code"] == "stop_unknown"
        assert controller.claude_sessions[SID] is replacement
        replacement.interrupt.assert_not_awaited()
        client.interrupt.assert_awaited_once()
        return
    if case == "successor":
        # A natural result wins steering admission. Even the same cached
        # client and key now belong to another Turn.
        entered.clear()
        async with agent._steering_lock(SID):
            retry = asyncio.create_task(manager.cancel(SID, person_stop=True))
            await asyncio.wait_for(entered.wait(), 2)
            assert agent._pop_pending_request(SID).context is ctx
            await manager._terminalize_durable_turn_async(tid, "completed", settled_by="terminal_result")
            successor = _context()
            successor.platform_specific["turn_token"] = "next"
            agent._pending_requests[SID] = [SimpleNamespace(context=successor)]
        await asyncio.wait_for(retry, 2)
        client.interrupt.assert_awaited_once()
        client.disconnect.assert_not_awaited()
        assert not ends
        return
    if case in {"retry", "retry_busy"}:
        client.interrupt.side_effect = None
        assert (await manager.cancel(SID, person_stop=True))["ok"]
        assert client.interrupt.await_count == 2 and ends == [(tid, "stopped")]
        client.disconnect.assert_awaited_once()
        await _assert_next_stop_fact(manager, engine, tid)
        return
    if case == "im_unknown":
        send.reset_mock()
        assert await handler.handle_im_stop(incoming) is False
        send.assert_awaited_once()
        assert "error.stopFailed" in send.await_args.args[1]
    else:
        assert (await manager.cancel(SID, person_stop=True))["code"] == "stop_unknown"
    assert client.interrupt.await_count == 2 and not ends
    with engine.connect() as conn:
        row = store.active_turn(conn, SID)
        assert row["id"] == tid and row["control_state"] == "reconciling"
        assert row["control_receipt_outcome"] == "unknown"
        assert json.loads(row["control_receipt_json"])["reason"] == "interrupt_failed"


async def test_natural_end_inside_interrupt_gets_no_person_fact(managers):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")

        async def interrupt(_):
            lock.rollback()
            await manager._terminalize_durable_turn_async(tid, "completed", settled_by="result")
            return True

        manager.controller.command_handler.handle_stop = interrupt
        assert (await asyncio.wait_for(manager.cancel(SID, person_stop=True), 2))["interrupt_accepted"]
    await _recorded(manager, tid)
    with engine.connect() as conn:
        row = store.get_turn(conn, tid)
        assert row["terminal_outcome"] == "completed" and not row["control_mode"]
        assert "ending" not in json.loads(row["terminal_evidence_json"])
        assert not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == f"pending_stop:{SID}"))


async def test_replay_after_a_handoff_cannot_interrupt_the_successor(managers, monkeypatch):
    manager, _, engine, other, starts = managers
    tid, _ = await _activate(manager)
    release = asyncio.Event()
    original = manager._wait_for_stop_writer

    async def delayed(*args, **kwargs):
        await release.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(manager, "_wait_for_stop_writer", delayed)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert (await manager.cancel(SID, person_stop=True))["ok"]
    try:
        competing = await manager.deliver(DeliveryRequest(SID, "p0", "later"), context=_context())
        assert competing.state == "queued"
        await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped", evidence_kind="result")
        await manager._resume_durable_session(SID)
    finally:
        release.set()
        await _recorded(manager, tid)
    with engine.connect() as conn:
        current = store.active_turn(conn, SID)
        assert current["id"] != tid and not current["control_state"]
        assert current["initial_delivery_id"] == competing.delivery_id
        assert starts == [(tid, "primary"), (current["id"], "later")]
    manager.controller.command_handler.handle_stop.assert_awaited_once()


@pytest.mark.parametrize("followup", ["sweep", "restart", "message", "short"])
async def test_opencode_abort_survives_a_busy_poll_delete(managers, monkeypatch, followup):
    """The remote abort succeeds before cleanup. Its SQLite timeout must not mean retry the abort."""
    from config.v2_sessions import SessionsStore, SessionState
    from modules.sessions_facade import SessionsFacade
    from storage.sessions_service import SQLiteSessionsService
    from tests.test_opencode_stop_receipt import (
        _StubOpenCodeServer, _process_message_agent, _process_message_request,
    )

    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    generation = _StubOpenCodeServer()
    sessions = SQLiteSessionsService.__new__(SQLiteSessionsService)
    sessions.engine = engine
    polls = SessionsStore.__new__(SessionsStore)
    polls._service = sessions
    polls.state = SessionState()
    polls._ensure_service = lambda: None  # the test-owned file engine is already bound

    def make_agent():
        agent = _process_message_agent(generation)
        agent.sessions = SessionsFacade(polls)
        agent._restore_lock = asyncio.Lock()
        agent.controller.restore_polls_on_ready_transports = agent.restore_active_polls
        agent._pending_poll_deletes, agent._polls_awaiting_restore = {}, set()
        return agent

    agent = make_agent()
    monkeypatch.setattr("modules.agents.opencode.agent.other_runtimes_live_records", lambda: [])
    aborted = asyncio.Event()

    async def abort(*_):
        aborted.set()
        return True

    generation.abort_session = AsyncMock(side_effect=abort)
    generation.prompt_async = AsyncMock()
    request = _process_message_request()
    request.base_session_id = SID
    request.context.platform_specific.update(agent_session_id=SID, turn_token=tid)
    task = asyncio.create_task(agent.handle_message(request))
    emitted = AsyncMock()
    monkeypatch.setattr("modules.agents.opencode.agent.emit_output", emitted)

    if followup == "short":
        contended = threading.Event()

        async def settle_before_return(_, ctx, output):
            if output.outcome.value == "stopped":
                await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")

        emitted.side_effect = settle_before_return

        @event.listens_for(engine, "handle_error")
        def observe_busy(error):
            if aborted.is_set() and error.statement == "BEGIN IMMEDIATE":
                contended.set()

    async def interrupt(ctx):
        stop = _process_message_request()
        stop.base_session_id, stop.context = SID, ctx
        return await agent.handle_stop(stop)

    manager.controller.command_handler.handle_stop = interrupt
    try:
        await asyncio.wait_for(agent._poll_loop.entered.wait(), 2)
        agent.controller.session_turns = manager
        poll = agent.sessions.get_active_poll("oc-session")
        assert poll.processing_indicator["opencode_native_steering"]["logical_turn_id"] == tid
        with other.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            started = time.monotonic()
            press = asyncio.create_task(manager.cancel(SID, person_stop=True))
            await asyncio.wait_for(aborted.wait(), 1)
            if followup == "short":
                assert await asyncio.to_thread(contended.wait, 1)
                await asyncio.sleep(0.02)
                lock.rollback()
            assert (await asyncio.wait_for(press, 1))["status"] == "cancel_requested"
            assert time.monotonic() - started < 1
            if followup == "short":
                assert not agent._pending_poll_deletes and not sessions.read_active_polls("oc-session")
            else:
                assert "oc-session" in agent._pending_poll_deletes and "oc-session" in agent._polls_awaiting_restore
            emitted.assert_awaited_once()
            assert emitted.await_args.args[2].outcome.value == "stopped"
        await task
        await _recorded(manager, tid)
        generation.abort_session.assert_awaited_once()
        generation.prompt_async.assert_awaited_once()
        if followup == "short":
            await _assert_next_stop_fact(manager, engine, tid)
            return
        await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
        assert sessions.read_active_polls("oc-session")
        # Neither in-memory map survives a restart. The committed logical
        # Turn, not the surviving poll, decides whether to reattach.
        if followup == "restart":
            await asyncio.gather(*agent._lifecycle_tasks)
            agent = make_agent()
            agent.controller.session_turns = manager
        agent._acquire_restored_poll_binding = AsyncMock(side_effect=AssertionError("reattached stopped poll"))
        if followup == "restart":
            assert await agent.restore_active_polls() == 0
        elif followup == "message":
            assert "oc-session" in agent._pending_poll_deletes
            next_request = _process_message_request()
            next_request.base_session_id = SID
            next_request.context.platform_specific.update(agent_session_id=SID, turn_token="next")
            agent._poll_loop.entered.clear()
            task = asyncio.create_task(agent.handle_message(next_request))
            await asyncio.wait_for(agent._poll_loop.entered.wait(), 2)
            assert generation.prompt_async.await_count == 2
            assert "oc-session" not in agent._pending_poll_deletes
            await agent.reap_runtime_generations()
            current = agent.sessions.get_active_poll("oc-session")
            assert current.processing_indicator["opencode_native_steering"]["logical_turn_id"] == "next"
            generation.abort_session.assert_awaited_once()
            return
        else:
            await agent.reap_runtime_generations()  # controller's idle sweep; no new inbound event
        agent._acquire_restored_poll_binding.assert_not_awaited()
        assert not agent._pending_poll_deletes and not sessions.read_active_polls("oc-session")
        generation.prompt_async.assert_awaited_once()
        generation.abort_session.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.gather(*agent._lifecycle_tasks)


async def test_terminal_misses_wait_but_replay_still_retires_it(managers, monkeypatch):
    """Once terminal commits, replay still owns the old wait, never a successor Turn."""
    manager, _, engine, other, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    tid, _ = await _activate(manager, text="separate")
    release = asyncio.Event()
    original = manager._record_early_stop

    async def delayed(*args):
        await release.wait()
        await original(*args)

    results = []
    cancel = manager._cancel_durable_owner

    async def capture(*args, **kwargs):
        result = await cancel(*args, **kwargs)
        results.append(result["status"])
        return result

    monkeypatch.setattr(manager, "_record_early_stop", delayed)
    monkeypatch.setattr(manager, "_cancel_durable_owner", capture)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
                                 "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'transient'); END")
        result = await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
        assert result["changed"]
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER fail_retire")
            assert quota.pending(conn, SID)["id"] == wait.delivery_id
        assert not _claim(manager, wait)
    finally:
        release.set()
        await _recorded(manager, tid)
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
    assert results == ["stale_released"]
    assert not _claim(manager, wait)
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    # A fresh wait in the same Session must not inherit the old fence.
    later, _ = await _activate(manager, text="later")
    _cut(manager, later)
    fresh = _observe(manager)
    assert fresh.delivery_id != wait.delivery_id and _claim(manager, fresh)


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("newest", ["pinned", "other"])
async def test_quota_cut_inside_interrupt_retires_only_the_latest_matching_wait(managers, accepted, newest):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    waits = []
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")

        async def interrupt(ctx):
            lock.rollback()
            _cut(manager, tid)
            waits.append(_observe(manager))
            if newest == "other":
                successor, _ = await _activate(manager, text="later work")
                _cut(manager, successor)
                waits.append(_observe(manager))
            ctx.platform_specific["stop_failure_reason"] = "refused"
            return accepted

        manager.controller.command_handler.handle_stop = AsyncMock(side_effect=interrupt)
        result = await manager.cancel(SID, person_stop=True)
        assert result["status"] == ("cancel_requested" if accepted else "stale_released")
        if accepted and newest == "pinned":
            assert not _claim(manager, waits[-1])  # before the recorder can run
    await _recorded(manager, tid)
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    with engine.connect() as conn:
        wait = store.get_delivery(conn, waits[-1].delivery_id)
        assert waits[0].delivery_id == wait["id"]
        assert wait["state"] == ("retired" if newest == "pinned" else "queued")
    assert bool(_claim(manager, waits[-1])) == (newest == "other")


@pytest.mark.parametrize("later_cut", [False, True])
async def test_accepted_stop_retries_failed_retirement_without_fencing_a_later_cut(managers, monkeypatch, later_cut):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    failed, resume = asyncio.Event(), asyncio.Event()
    wait_for_writer = manager._wait_for_stop_writer
    attempts = []

    async def before_attempt(*args, **kwargs):
        if attempts:
            await resume.wait()
        await wait_for_writer(*args, **kwargs)

    cancel = manager.cancel

    async def observe(*args, **kwargs):
        result = await cancel(*args, **kwargs)
        if kwargs.get("_pinned"):
            attempts.append(result)
            failed.set()
        return result

    monkeypatch.setattr(manager, "_wait_for_stop_writer", before_attempt)
    monkeypatch.setattr(manager, "cancel", observe)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")

        async def interrupt(_):
            lock.rollback()
            _cut(manager, tid)
            with engine.begin() as conn:
                conn.exec_driver_sql("CREATE TRIGGER fail_first AFTER UPDATE ON message_deliveries "
                                     "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'fault'); END")
            return True

        manager.controller.command_handler.handle_stop = AsyncMock(side_effect=interrupt)
        assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
        recorder = manager._early_stops[tid].task
    try:
        await asyncio.wait_for(failed.wait(), 2)
        assert attempts[0]["reason"] == "quota_wait_not_canceled"
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER fail_first")
        original = _observe(manager)
        assert not _claim(manager, original)
        if later_cut:
            later, _ = await _activate(manager, text="new work")
            _cut(manager, later)
            current = _observe(manager)
            assert current.delivery_id == original.delivery_id and _claim(manager, current)
    finally:
        resume.set()
        await asyncio.wait_for(recorder, 3)
    assert len(attempts) == 2 and not manager._early_stops
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    with engine.connect() as conn:
        assert store.get_delivery(conn, original.delivery_id)["state"] == ("claimed" if later_cut else "retired")


@pytest.mark.parametrize("fault", ["read", "retire"])
async def test_unretired_late_cut_overrides_stale_release(managers, monkeypatch, fault):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")

        async def interrupt(ctx):
            lock.rollback()
            _cut(manager, tid)
            if fault == "read":
                def broken(*_):
                    raise RuntimeError("cannot read wait")
                monkeypatch.setattr(quota, "pending", broken)
            else:
                with engine.begin() as conn:
                    conn.exec_driver_sql("CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
                                         "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'fault'); END")
            ctx.platform_specific["stop_failure_reason"] = "refused"
            return False

        manager.controller.command_handler.handle_stop = interrupt
        assert await manager.cancel(SID, person_stop=True) == {
            "ok": False, "session_id": SID, "code": "stop_failed", "reason": "quota_wait_not_canceled",
        }


async def test_unproven_start_does_not_consume_the_note_or_wait(managers):
    from core.session_turns import _EarlyStop

    manager, _, engine, _, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    tid = (await manager.deliver(DeliveryRequest(SID, "p3", "starting"), context=_context())).turn_id
    with engine.connect() as conn:
        row = store.get_turn(conn, tid)
    manager._early_stops[tid] = _EarlyStop(tid, row["start_attempt_id"], wait.delivery_id)
    result = await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
    assert not result["changed"] and result["reason"] == "start_acceptance_unproven"
    with engine.connect() as conn:
        assert quota.pending(conn, SID)["id"] == wait.delivery_id
        assert not store.get_turn(conn, tid)["control_mode"]


async def test_early_replacement_fault_cannot_roll_back_terminal(managers, monkeypatch, caplog):
    from core.session_turns import _EarlyStop

    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    await manager.deliver(DeliveryRequest(SID, "p0", "later"), context=_context())
    with engine.connect() as conn:
        before = store.get_turn(conn, tid)
    manager._early_stops[tid] = _EarlyStop(tid, before["start_attempt_id"], None)
    supersede = manager._supersede_replacement

    def fail_after_write(*args):
        assert supersede(*args)
        raise RuntimeError("fault after unlink")

    monkeypatch.setattr(manager, "_supersede_replacement", fail_after_write)
    result = await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
    assert result["changed"] and result["successor_turn_id"] == before["control_successor_turn_id"]
    assert caplog.messages.count(f"Could not apply early Stop control for Turn={tid}") == 1


@pytest.mark.parametrize("replacement", [False, True])
async def test_early_stop_savepoints_isolate_only_local_faults(managers, replacement):
    """Fail every read and write, including reads after the control CAS or wait retirement."""
    import sqlite3
    from contextlib import closing

    from sqlalchemy.exc import DBAPIError

    from core.session_turns import _EarlyStop
    from storage.models import message_deliveries, messages, session_turns

    manager, _, engine, other, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    tid, _ = await _activate(manager, text="separate")
    if replacement:
        await manager.deliver(DeliveryRequest(SID, "p0", "later"), context=_context())
    with engine.connect() as conn:
        before = store.get_turn(conn, tid)
        assert quota.pending(conn, SID)["id"] == wait.delivery_id
    manager._early_stops[tid] = _EarlyStop(tid, before["start_attempt_id"], wait.delivery_id, source)

    def rows():
        with engine.connect() as conn:
            return [
                conn.execute(select(table).order_by(*table.primary_key.columns)).all()
                for table in (session_turns, message_deliveries, messages, state_meta)
            ]

    def settle(fail_at=None, *, lose_writer=False):
        # Trace the first two savepoints only, not the later Stop fact projection.
        steps = iter(("control", "wait"))
        step = None
        trace = []

        def inject(conn, cursor, sql, *_):
            nonlocal step
            if sql.startswith("SAVEPOINT "):
                step = next(steps, None)
            elif sql.startswith(("RELEASE ", "ROLLBACK ")):
                step = None
            elif step:
                trace.append((step, sql))
                if len(trace) == fail_at:
                    if lose_writer:
                        conn.connection.driver_connection.rollback()
                    raise RuntimeError("injected fault")

        event.listen(engine, "before_cursor_execute", inject)
        try:
            result = manager._terminalize_durable_turn(tid, "canceled", settled_by="stopped", resume_successors=False)
            assert result["changed"]
        finally:
            event.remove(engine, "before_cursor_execute", inject)
        return trace

    original = rows()
    with closing(sqlite3.connect(":memory:")) as snapshot:
        with engine.connect() as conn:
            conn.connection.driver_connection.backup(snapshot)
        statements = settle()
        assert {step for step, sql in statements if sql.startswith("UPDATE ")} == {"control", "wait"}
        for index, (step, sql) in enumerate(statements, 1):
            with other.connect() as conn:
                snapshot.backup(conn.connection.driver_connection)
            # SQLite can lose the writer while SQLAlchemy still sees it as active.
            # Its subsequent ROLLBACK TO can then mask the injected error.
            with pytest.raises((DBAPIError, RuntimeError), match="no such savepoint|injected fault"):
                settle(index, lose_writer=True)
            assert rows() == original, (step, sql)

            # Retry that very settlement with only a savepoint-local failure.
            assert settle(index)[:index] == statements[:index]
            with engine.connect() as conn:
                turn = store.get_turn(conn, tid)
                assert (turn["state"], turn["terminal_outcome"], turn["settled_by"]) == ("terminal", "canceled", "stopped")
                assert turn["control_mode"] == (before["control_mode"] if step == "control" else "stop_only")
                assert store.get_delivery(conn, wait.delivery_id)["state"] == ("queued" if step == "wait" else "retired")
                if replacement:
                    later = store.get_delivery(conn, before["control_successor_delivery_id"])
                    assert later["state"] == "queued" and later["priority"] == ("p3" if step == "control" else "p1")


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("successor", [False, True])
async def test_quota_cut_during_probe_still_retires_its_wait(managers, monkeypatch, held, successor):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    wait = next_tid = None
    probe = manager._probe_stop_writer
    with other.connect() as lock:
        async def handoff():
            nonlocal wait, next_tid
            _cut(manager, tid)
            wait = _observe(manager)
            if successor:
                next_tid, _ = await _activate(manager, text="successor")
            if held:
                lock.exec_driver_sql("BEGIN IMMEDIATE")
                asyncio.get_running_loop().call_later(0.25, lock.rollback)
            # Only the actual probe is timed. The handoff above must finish
            # even when CI takes more than 150 ms to admit the successor.
            await probe()

        monkeypatch.setattr(manager, "_probe_stop_writer", handoff)
        result = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 2)
    assert result["status"] == "canceled"
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
        if successor:
            assert store.active_turn(conn, SID)["id"] == next_tid
            assert not store.get_turn(conn, next_tid)["control_mode"]
    assert not _claim(manager, wait)
    manager.controller.command_handler.handle_stop.assert_not_awaited()


async def test_idle_after_probe_repairs_running_projection_without_an_adapter_retry(managers, monkeypatch):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)

    async def finish():
        await manager._terminalize_durable_turn_async(tid, "completed")
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_status="running"))

    monkeypatch.setattr(manager, "_probe_stop_writer", finish)
    result = await manager.cancel(SID, person_stop=True)
    assert result == {"ok": True, "status": "stale_released", "session_id": SID, "successor_running": False}
    with engine.connect() as conn:
        assert not manager._projected_running(conn, SID)
    manager.controller.command_handler.handle_stop.assert_not_awaited()


@pytest.mark.parametrize('handoff', ['message', 'message_at_claim', 'quota', 'web'])
async def test_stop_follows_the_unwritten_delivery_when_a_start_fails(managers, monkeypatch, handoff):
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT

    manager, _, engine, _, starts = managers
    quota_trial = handoff == 'quota'
    if handoff == 'web':
        # MESSAGE-DELIVERY-022: the re-claimed Web input must be unsent, not the one behind it.
        envelope = InputEnvelope(SID, None, InputSender('user', 'local'), 'user', InputProvenance('web_composer'),
                                 text='start', dispatch_text='start', message_kind='original')
        with engine.begin() as conn:
            reservation = admit_input(conn, envelope, delivery_id=store.new_delivery_id()).delivery
        original = (await manager.deliver(manager._request_from_delivery(reservation), context=_context())).turn_id
    elif quota_trial:
        source, _ = await _activate(manager)
        _cut(manager, source)
        original = _claim(manager, _observe(manager))
    else:
        original = (await manager.deliver(DeliveryRequest(SID, 'p3', 'start'), context=_context())).turn_id
    with engine.connect() as conn:
        delivery = store.get_turn(conn, original)['initial_delivery_id']

    async def fail_start():
        result = manager._settle_durable_prewrite_failure(
            original, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={'reason': SETTLED_BY_NO_TERMINAL_RESULT},
        )
        if result.get('successor_turn_id'):
            await manager._start_persisted_turn(result['successor_turn_id'])
        elif not quota_trial:
            await manager.drain_delivery_queue(SID)
        with engine.connect() as conn:
            if quota_trial:
                assert quota.pending(conn, SID)['state'] == 'queued'
            else:
                retry = store.active_turn(conn, SID)
                assert retry['id'] != original and retry['initial_delivery_id'] == delivery
        if handoff == 'web':
            queued = await manager.deliver(DeliveryRequest(SID, 'p3', 'next'), context=_context())
            assert queued.state == 'queued'
            manager._active_identity = lambda *_: None

    manager._active_identity = lambda backend, sid, tid: (tid, 'native')
    if handoff == 'message_at_claim':
        admit = manager._admit_p0

        async def retry_before_claim(*args, **kwargs):
            await fail_start()
            return await admit(*args, **kwargs)

        monkeypatch.setattr(manager, '_admit_p0', retry_before_claim)
    else:
        monkeypatch.setattr(manager, '_probe_stop_writer', fail_start)
    result = await manager.cancel(SID, person_stop=True)
    with engine.connect() as conn:
        if handoff == 'web':
            assert result['ok'] and 'successor_running' not in result
            assert store.get_delivery(conn, delivery)['state'] == 'retired'
            unsent, = store.list_queued(conn, SID, include_steering=True)
            assert unsent['id'] == reservation['id'] and unsent['unsent']
            owner = store.active_turn(conn, SID)
            assert starts[2:] == [(owner['id'], 'next')] and not owner['control_state']
            manager.controller.command_handler.handle_stop.assert_not_awaited()
        elif quota_trial:
            assert store.get_delivery(conn, delivery)['state'] == 'retired'
            assert result['status'] == 'canceled'
        else:
            assert store.active_turn(conn, SID)['control_state'] == 'pending'
            assert result['status'] == 'cancel_requested'


async def test_stop_follows_a_wait_claimed_during_the_press(managers, monkeypatch):
    manager, _, engine, _, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    original, _ = await _activate(manager, text='other work')

    async def claim_wait():
        await manager._terminalize_durable_turn_async(original, 'completed', settled_by='result')
        assert _claim(manager, wait)
        manager._active_identity = lambda *_: None

    monkeypatch.setattr(manager, '_probe_stop_writer', claim_wait)
    result = await manager.cancel(SID, person_stop=True)
    with engine.connect() as conn:
        assert result['ok'] and store.get_delivery(conn, wait.delivery_id)['state'] == 'retired'
        assert store.active_turn(conn, SID) is None
    manager.controller.command_handler.handle_stop.assert_not_awaited()


@pytest.mark.parametrize('successor_cut', [False, True])
async def test_first_wait_read_failure_cannot_hide_or_replace_the_wait(managers, monkeypatch, successor_cut):
    manager, _, engine, _, _ = managers
    if not successor_cut:
        source, _ = await _activate(manager)
        _cut(manager, source)
        wait = _observe(manager)
    original, _ = await _activate(manager, text='other work')
    pending = quota.pending

    async def handoff():
        await manager._terminalize_durable_turn_async(original, 'completed', settled_by='result')
        next_turn, _ = await _activate(manager, text='later')
        _cut(manager, next_turn)

    def fail_once(*args):
        monkeypatch.setattr(quota, 'pending', pending)
        raise RuntimeError('transient read failure')

    monkeypatch.setattr(quota, 'pending', fail_once)
    if successor_cut:
        monkeypatch.setattr(manager, '_probe_stop_writer', handoff)
    result = await manager.cancel(SID, person_stop=True)
    with engine.connect() as conn:
        if successor_cut:
            manager.controller.command_handler.handle_stop.assert_not_awaited()
            assert quota.pending(conn, SID)['state'] == 'queued'
        else:
            manager.controller.command_handler.handle_stop.assert_awaited_once()
            assert result['ok'] and store.get_delivery(conn, wait.delivery_id)['state'] == 'retired'


async def test_stop_follows_a_new_attempt_of_the_same_turn(managers, monkeypatch):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)

    async def reattempt():
        with engine.begin() as conn:
            owner = store.active_turn(conn, SID)
            assert store.cas_turn(conn, tid, expected_version=owner['version'], expected_states=('active',),
                                  values={'start_attempt_id': store.new_attempt_id()})

    monkeypatch.setattr(manager, '_probe_stop_writer', reattempt)
    assert (await manager.cancel(SID, person_stop=True))['status'] == 'cancel_requested'
    signal = manager.controller.command_handler.handle_stop
    signal.assert_awaited_once()
    assert signal.await_args.args[0].platform_specific['turn_token'] == tid


async def test_changed_owner_during_probe_does_not_wait_or_signal(managers, monkeypatch):
    manager, _, _, _, _ = managers
    tid, _ = await _activate(manager)

    async def handoff():
        await manager._terminalize_durable_turn_async(tid, "completed")
        await _activate(manager, text="successor")
        raise asyncio.TimeoutError

    monkeypatch.setattr(manager, "_probe_stop_writer", handoff)
    wait = AsyncMock()
    monkeypatch.setattr(manager, "_wait_for_stop_writer", wait)
    assert (await manager.cancel(SID, person_stop=True))["status"] == "stale_released"
    wait.assert_not_awaited()
    manager.controller.command_handler.handle_stop.assert_not_awaited()


async def test_failed_final_read_releases_the_note_and_trial_fence(managers, monkeypatch):
    manager, _, _, other, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    tid, _ = await _activate(manager, text="separate")
    cancel = manager._cancel_durable_owner

    async def fail_final_read(*args, **kwargs):
        result = await cancel(*args, **kwargs)
        monkeypatch.setattr(store, "active_turn", unreadable)
        return result

    def unreadable(*_):
        raise RuntimeError("owner read failed")

    monkeypatch.setattr(manager, "_cancel_durable_owner", fail_final_read)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
    await _recorded(manager, tid)
    assert not manager._early_stops and not manager._early_stop_waits


async def test_shutdown_flush_keeps_an_accepted_stop_through_terminal_commit(managers, monkeypatch):
    manager, _, engine, other, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    tid, _ = await _activate(manager, text="separate")
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
        waiter = manager._early_stops[tid].task
        # Latch the delivered end now and start its write only in the flush.
        complete = manager._complete_pending_terminal
        flush = asyncio.Event()

        async def pending(end):
            await flush.wait()
            return await complete(end)

        monkeypatch.setattr(manager, "_complete_pending_terminal", pending)
        terminal = manager._schedule_delivered_terminal_off_loop(
            session_id=SID, turn_id=tid, outcome="canceled", settled_by="stopped", evidence=None,
            fallback_agent_status=None,
        )
        shutdown = asyncio.create_task(manager.release_for_service_shutdown())
        await asyncio.wait_for(asyncio.gather(waiter, return_exceptions=True), 1)
    flush.set()
    await asyncio.wait_for(shutdown, 2)
    await terminal
    assert not manager._early_stops and not manager._early_stop_waits
    with engine.connect() as conn:
        row = store.get_turn(conn, tid)
        assert row["terminal_outcome"] == "canceled" and row["settled_by"] == "stopped"
        assert json.loads(row["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
        assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
    assert not _claim(manager, wait)


@pytest.mark.parametrize("shutdown", ["free", "busy", "different_attempt"])
async def test_shutdown_before_a_direct_turn_delivers_its_end(managers, shutdown, caplog):
    """MESSAGE-DELIVERY-327: restart continues the other direct Vibey Turn, not the stopped one."""
    from tests.test_session_delivery_fsm import _seed_session

    manager, restarted, engine, other, starts = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    wait = _observe(manager)
    _seed_session(engine, "neighbor")
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().values(agent_backend="vibey", agent_name="vibey", agent_variant="vibey"))

    # Keep the actual dispatched contexts, but deliver no end from either backend.
    holders = []

    async def project(sid, ctx, text, *, logical_turn_id, **kwargs):
        mark_backend_dispatch_attempted(ctx)
        holder = asyncio.create_task(asyncio.Event().wait())
        holders.append(holder)
        manager.in_flight[sid] = Turn(holder, ctx, logical_turn_id=logical_turn_id)
        manager.on_native_start(ctx, backend="vibey", runtime_key=sid, runtime_turn_id=logical_turn_id)

    manager._run = project
    try:
        tid = (await manager.deliver(DeliveryRequest(SID, "p3", "stop me"), context=_context())).turn_id
        next_request = DeliveryRequest("neighbor", "p3", "continue")
        neighbor = (await manager.deliver(next_request, context=_context("neighbor"))).turn_id
        with engine.connect() as conn:
            untouched = store.get_turn(conn, neighbor)
            assert not store.accepted_agent_run_ids_for_turn(conn, tid)
            assert not store.accepted_agent_run_ids_for_turn(conn, neighbor)
            assert untouched["state"] == store.get_turn(conn, tid)["state"] == "active"
        event.listen(engine, "checkout", lambda db, *_: db.execute("PRAGMA busy_timeout=25"))
        with other.connect() as lock:
            lock.exec_driver_sql("BEGIN IMMEDIATE")
            assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
            recorder = manager._early_stops[tid].task
            if shutdown == "different_attempt":
                manager.in_flight[SID].context.platform_specific["delivery_start_attempt_id"] = "another"
            if shutdown != "busy":
                lock.rollback()
            # No yield to the recorder between releasing the writer and shutdown.
            began = time.monotonic()
            released = await manager.release_for_service_shutdown()
            assert released == int(shutdown == "free") and recorder.done()
            if shutdown == "busy":
                assert time.monotonic() - began < 1
                assert f"SQLite still busy at shutdown; could not record Stop for Turn={tid}" in caplog.messages
        with engine.connect() as conn:
            assert store.get_turn(conn, neighbor) == untouched
            row = store.get_turn(conn, tid)
            if shutdown == "free":
                assert row["terminal_outcome"] == "canceled" and row["settled_by"] == "stopped"
                assert json.loads(row["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
                assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
            else:
                assert row["state"] == "active" and not row["control_mode"]
                assert quota.pending(conn, SID)["id"] == wait.delivery_id
    finally:
        for holder in holders:
            holder.cancel()
        await asyncio.gather(*holders, return_exceptions=True)

    starts.clear()
    await restarted.recover_durable_delivery_state(service_restart=True)
    if shutdown == "free":
        assert starts == [(neighbor, "")]
        assert not _claim(restarted, wait)
    else:
        assert sorted(starts) == sorted([(tid, ""), (neighbor, "")])


async def test_shutdown_retires_the_waiter_while_the_writer_is_held(managers):
    manager, _, _, other, _ = managers
    tid, _ = await _activate(manager)
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert (await manager.cancel(SID, person_stop=True))["ok"]
        task = manager._early_stops[tid].task
        await asyncio.wait_for(manager.release_for_service_shutdown(), 1)
        assert task.done() and not manager._early_stops
    manager.controller.command_handler.handle_stop.assert_awaited_once()


@pytest.mark.parametrize("running", [False, True], ids=["beside_turn", "running_continuation"])
async def test_can_continue_after_stop_includes_uncommitted_acceptance(managers, running):
    """A wait row can outlive acceptance, and a live continuation can outlive its wait row."""
    manager, reader, engine, other, _ = managers
    source, _ = await _activate(manager)
    _cut(manager, source)
    if running:
        tid = _claim(manager, _observe(manager))
        assert tid
        with engine.begin() as conn:
            assert store.bind_native_start(
                conn, tid, expected_version=store.get_turn(conn, tid)["version"],
                runtime_key="runtime", runtime_turn_id="active", native_turn_id=f"native-{tid}",
            )
            store.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "fixture"})
    else:
        tid, _ = await _activate(manager, text="separate")
    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        assert await manager.can_continue_after_stop(SID)
        assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
        assert await manager.has_quota_wait(SID) is not running
        assert not await manager.can_continue_after_stop(SID)
    await _recorded(manager, tid)
    assert not await manager.can_continue_after_stop(SID)
    assert not await reader.can_continue_after_stop(SID)  # durable evidence alone


async def test_continuation_check_does_not_treat_a_failed_read_as_stopped(managers, monkeypatch):
    def unavailable(*_):
        raise RuntimeError("unreadable wait")

    monkeypatch.setattr(quota, "pending", unavailable)
    with pytest.raises(RuntimeError, match="unreadable wait"):
        await managers[0].can_continue_after_stop(SID)
