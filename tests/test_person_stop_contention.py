"""A held writer may delay recording a person's Stop, not reaching the live Agent."""

import asyncio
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
from tests.test_quota_continuation import SID, _claim, _cut, _observe, _web_stop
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


@pytest.mark.parametrize("brief_hold", [False, True])
async def test_free_writer_uses_the_ordinary_claim_before_signal(managers, brief_hold, monkeypatch):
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
    assert (await manager.cancel(SID, person_stop=True))["status"] == "cancel_requested"
    await manager.recover_durable_delivery_state(SID)
    agent.handle_stop.assert_awaited_once()
    payload = agent.handle_stop.await_args.args[0].context.platform_specific
    assert payload["turn_token"] == tid and not service.runtime_turn_is_current(
        payload["agent_runtime_turn_key"], payload["agent_runtime_turn_token"],
    )
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.parametrize("replacement", [False, True])
async def test_start_whose_native_bind_timed_out_is_already_running(managers, replacement):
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
            assert (await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1))["ok"]
            manager.controller.command_handler.handle_stop.assert_awaited_once_with(ctx)
        await _recorded(manager, tid)
        if replacement:
            manager._active_identity = lambda *_: (tid, "bound-late")
            await manager.schedule_native_start(ctx, backend="codex", runtime_key="key", runtime_turn_id="token")
            await manager._run_pending_interrupt(SID, tid)
        with engine.connect() as conn:
            saved = store.get_turn(conn, tid)
            assert saved["control_receipt_outcome"] == "accepted"
            if replacement:
                assert not store.person_stop_origin(saved) and not saved["control_successor_turn_id"]
                assert store.get_delivery(conn, prior["control_successor_delivery_id"])["priority"] == "p1"
        manager.controller.command_handler.handle_stop.assert_awaited_once()
    finally:
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)


@pytest.mark.parametrize("reason", ["refused", "not_active", "error"])
async def test_negative_probe_never_blocks_a_fresh_interrupt(managers, reason):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    attempted = asyncio.Event()
    calls = []

    async def interrupt(ctx):
        calls.append(ctx.platform_specific["turn_token"])
        if len(calls) == 1:
            attempted.set()
            if reason == "error":
                raise RuntimeError("adapter fault")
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
        await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
        generation.abort_session.assert_awaited_once()
        generation.prompt_async.assert_awaited_once()
        if followup == "short":
            return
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
            await probe()

        monkeypatch.setattr(manager, "_probe_stop_writer", handoff)
        result = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 2)
    assert result["status"] == ("stale_released" if successor else "canceled")
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait.delivery_id)["state"] == "retired"
        if successor:
            assert store.active_turn(conn, SID)["id"] == next_tid
            assert not store.get_turn(conn, next_tid)["control_mode"]
    assert not _claim(manager, wait)
    manager.controller.command_handler.handle_stop.assert_not_awaited()


async def test_idle_after_probe_repairs_running_projection_and_answers_not_in_flight(managers, monkeypatch):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)

    async def finish():
        await manager._terminalize_durable_turn_async(tid, "completed")
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_status="running"))

    monkeypatch.setattr(manager, "_probe_stop_writer", finish)
    result = await manager.cancel(SID, person_stop=True)
    assert result == {"ok": False, "code": "not_in_flight", "session_id": SID, "recovered_agent_status": True}
    with engine.connect() as conn:
        assert not manager._projected_running(conn, SID)
    manager.controller.command_handler.handle_stop.assert_not_awaited()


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
