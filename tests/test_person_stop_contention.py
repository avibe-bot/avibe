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
from storage.models import state_meta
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


async def test_free_writer_uses_the_ordinary_claim_before_signal(managers):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    claims = []

    async def interrupt(_):
        with engine.connect() as conn:
            claims.append(store.get_turn(conn, tid)["control_state"])
        return True

    manager.controller.command_handler.handle_stop = interrupt
    assert await manager.cancel(SID, person_stop=True) == {"ok": True, "session_id": SID, "status": "cancel_requested"}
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
