"""SQLite may delay one control, not the controller carrying another person's Stop."""

import asyncio
import threading
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest
from storage import db, message_deliveries as store
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate, _context, _fsm_schema_template, _row, _seed_session, managers,
)

SID = "ses_fsm"
OTHER = "ses_neighbor"


async def test_acceptance_between_start_owner_reads_does_not_log_or_restart(managers, monkeypatch, caplog):
    # A completed acceptance before either read cannot expose a mixed snapshot.
    manager, reader, engine, _, starts = managers
    tid = (await manager.deliver(DeliveryRequest(SID, "p3", "once"), context=_context())).turn_id
    assert starts == [(tid, "once")]
    initial = store.initial_deliveries_for_turn
    observed = []

    def accept_before_messages(conn, turn_id):
        if not observed:
            assert turn_id == tid
            monkeypatch.setattr(store, "initial_deliveries_for_turn", initial)
            receipt = manager._commit_native_start_db(
                session_id=SID, logical_turn_id=tid, runtime_key="runtime", runtime_turn_id="turn",
                native_turn_id="native", execution=None, handoff_id="",
            )
            assert receipt and receipt[0][0]["state"] == "accepted"
        rows = initial(conn, turn_id)
        observed.extend(row["state"] for row in rows)
        return rows

    monkeypatch.setattr(store, "initial_deliveries_for_turn", accept_before_messages)
    assert not await reader._start_persisted_turn(tid, context=_context())
    assert "durable Turn has no exact start-attempt owner" not in caplog.text
    assert observed == ["claimed"]
    assert _turn(engine, tid)["state"] == "active"
    assert starts == [(tid, "once")]


@contextmanager
def _writer(engine):
    """A real WAL writer, independently released even if the controller stalls."""
    start, ready, release = threading.Event(), threading.Event(), threading.Event()

    def hold():
        if start.wait(5):
            with engine.connect() as lock:
                lock.exec_driver_sql("BEGIN IMMEDIATE")
                ready.set()
                release.wait(2)
            release.set()

    def begin():
        start.set()
        assert ready.wait(2)

    watchdog = threading.Thread(target=hold)
    watchdog.start()
    try:
        yield begin, release
    finally:
        release.set()
        start.set()
        watchdog.join(5)
        assert not watchdog.is_alive()


def _pending(engine, tid):
    with engine.begin() as conn:
        turn = store.get_turn(conn, tid)
        assert store.cas_turn(
            conn, tid, expected_version=turn["version"], expected_states=("active",),
            values={"control_state": "pending", "control_mode": "stop_only",
                    "control_attempt_id": store.new_attempt_id(), "control_expected_native_turn_id": turn["native_turn_id"]},
        )


def _turn(engine, tid):
    with engine.connect() as conn:
        return store.get_turn(conn, tid)


async def _eventually(check):
    async with asyncio.timeout(1):
        while not check():
            await asyncio.sleep(0.01)


async def _pending_steer(manager, engine, tid):
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    queued = await manager.deliver(DeliveryRequest(SID, "p3", "steer me"), context=_context())
    with engine.begin() as conn:
        assert store.open_pending_steer_batch(
            conn, deliveries=[store.get_delivery(conn, queued.delivery_id)],
            turn_id=tid, attempt_id=store.new_attempt_id(),
        )
    return queued


@pytest.mark.parametrize("writer", ["receipt", "unavailable", "pending", "steer"])
async def test_neighbor_stop_during_a_real_control_begin(managers, writer, monkeypatch):
    manager, _, engine, other, _ = managers
    _seed_session(engine, OTHER)
    ctx = _context(OTHER)
    neighbor = (await manager.deliver(DeliveryRequest(OTHER, "p3", "neighbor"), context=ctx)).turn_id
    ctx.platform_specific["turn_token"] = neighbor
    tid, _ = await _activate(manager)
    await manager.schedule_native_start(ctx, backend="codex", runtime_key="neighbor", runtime_turn_id="neighbor")
    if writer == "steer":
        queued = await _pending_steer(manager, engine, tid)
    else:
        _pending(engine, tid)
    calls = []

    async def stop(context):
        calls.append(context.platform_specific["turn_token"])
        if writer == "receipt" and calls[-1] == tid:
            hold()
        return True

    manager.controller.command_handler.handle_stop = stop
    with _writer(other) as (hold, released):
        if writer == "unavailable":
            target = manager._interrupt_target

            def unavailable(session_id, turn_id):
                if turn_id == tid:
                    hold()
                    return None, None, "runtime_owner_unavailable"
                return target(session_id, turn_id)

            monkeypatch.setattr(manager, "_interrupt_target", unavailable)
        elif writer != "receipt":
            hold()
        if writer == "steer":
            action = manager._run_pending_steers(SID, tid, _context())
        else:
            action = manager._run_pending_interrupt(SID, tid)
        began = time.monotonic()
        foreground = asyncio.create_task(action)
        await asyncio.sleep(0)
        returned_inline = foreground.done()
        answer = await manager.cancel(OTHER, person_stop=True)
        elapsed = time.monotonic() - began
        print(f"Neighbor Stop: {writer} {elapsed:.3f} s")
        assert elapsed < 1 and not released.is_set(), (writer, elapsed)
        assert returned_inline, "recovery gained a suspension point"
        assert answer["ok"] and calls.count(neighbor) == 1
        if writer in {"receipt", "unavailable"}:
            assert _turn(engine, tid)["control_state"] == "interrupting"
            assert not await manager._run_pending_interrupt(SID, tid)
        else:
            assert tid not in calls
    await asyncio.wait_for(foreground, 1)
    if writer == "steer":
        await _eventually(lambda: _row(engine, queued.delivery_id)["state"] == "accepted")
        manager._steer.assert_awaited_once()
        assert manager._steer.await_args.args[1].text == "steer me"
    else:
        expected = "unknown" if writer == "unavailable" else "accepted"
        await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == expected)
    assert calls.count(tid) == (0 if writer in {"unavailable", "steer"} else 1)
    await _eventually(lambda: _turn(engine, neighbor)["control_receipt_outcome"] == "accepted")


@pytest.mark.parametrize("outcome", ["accepted", "refused", "unknown", "not_active"])
async def test_receipt_survives_caller_cancellation(managers, outcome):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    signals = []

    async def interrupt(ctx):
        signals.append(ctx.platform_specific["turn_token"])
        hold()
        ctx.platform_specific["stop_failure_reason"] = outcome
        return outcome == "accepted"

    manager.controller.command_handler.handle_stop = interrupt
    with _writer(other) as (hold, released):
        task = asyncio.create_task(manager.deliver(DeliveryRequest(SID, "p0", None), context=_context()))
        await asyncio.sleep(0)
        assert not task.done() and not released.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not await manager._run_pending_interrupt(SID, tid)
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == outcome)
    if outcome == "not_active":
        await _eventually(lambda: _turn(engine, tid)["state"] == "terminal")
    assert signals == [tid]


@pytest.mark.parametrize("person,accepted", [(True, True), (True, False), (False, True)])
async def test_busy_receipt_bounds_only_the_caller(managers, monkeypatch, person, accepted):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    monkeypatch.setattr(db, "SQLITE_BUSY_TIMEOUT_MS", 80)
    signals = []

    async def interrupt(ctx):
        hold()
        signals.append(time.monotonic())
        ctx.platform_specific["stop_failure_reason"] = "refused"
        return accepted

    manager.controller.command_handler.handle_stop = interrupt
    with _writer(other) as (hold, released):
        async with asyncio.timeout(1):
            if person and accepted:
                result = await manager.cancel(SID, person_stop=True)
                assert result == {"ok": True, "session_id": SID, "status": "cancel_requested", "interrupt_accepted": True}
            elif person:
                result = await manager.cancel(SID, person_stop=True)
                assert not result["ok"] and result["code"] == "stop_unknown"
            else:
                with pytest.raises(OperationalError) as busy:
                    await manager.cancel(SID, person_stop=person)
                assert db._is_sqlite_busy(busy.value)
        assert not released.is_set() and time.monotonic() - signals[0] >= 0.07
        assert _turn(engine, tid)["control_state"] == "interrupting"
        assert not await manager._run_pending_interrupt(SID, tid)
    expected = "accepted" if accepted else "refused"
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == expected
                      and tid not in manager._dispatching_interrupts)
    assert len(signals) == 1


async def test_writable_shutdown_keeps_the_receipt_after_recovery_returns(managers):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    _pending(engine, tid)

    async def refuse(ctx):
        hold()
        ctx.platform_specific["stop_failure_reason"] = "refused"
        return False

    manager.controller.command_handler.handle_stop = AsyncMock(side_effect=refuse)
    with _writer(other) as (hold, released):
        assert await manager._run_pending_interrupt(SID, tid)
        await asyncio.sleep(0)
        assert not released.is_set() and _turn(engine, tid)["control_state"] == "interrupting"
    await manager.release_for_service_shutdown()
    assert _turn(engine, tid)["control_receipt_outcome"] == "refused"
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    assert not manager._dispatching_interrupts


async def test_recovered_reservation_does_not_wait_for_or_repeat_the_receipt(managers):
    """A recovery caller can reach the receipt through a normal P0 admission too."""
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    with engine.begin() as conn:
        reserved = manager._insert_delivery(
            conn, DeliveryRequest(SID, "p0", "replace"), priority="p0", state="reserved",
        )
    observations, _ = manager.scan_runtime_delivery_recovery(limit=5, occupied=frozenset())
    observation = next(item for item in observations if item.delivery_id == reserved["id"])

    async def refuse(ctx):
        hold()
        ctx.platform_specific["stop_failure_reason"] = "refused"
        return False

    manager.controller.command_handler.handle_stop = AsyncMock(side_effect=refuse)
    with _writer(other) as (hold, released):
        recovery = asyncio.create_task(manager.recover_runtime_delivery_observation(observation))
        await asyncio.sleep(0)
        assert recovery.done() and recovery.result() and not released.is_set()
        assert _row(engine, reserved["id"])["state"] == "interrupt_waiting"
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "refused")
    assert _row(engine, reserved["id"])["state"] == "queued"
    manager.controller.command_handler.handle_stop.assert_awaited_once()


async def test_shutdown_does_not_wait_for_a_pending_adapter(managers):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    _pending(engine, tid)
    entered, answer = asyncio.Event(), asyncio.Event()

    async def interrupt(_ctx):
        entered.set()
        await answer.wait()
        return True

    manager.controller.command_handler.handle_stop = interrupt
    with _writer(other) as (hold, released):
        hold()
        assert not await manager._run_pending_interrupt(SID, tid) and not released.is_set()
    await asyncio.wait_for(entered.wait(), 1)
    try:
        await asyncio.wait_for(manager.release_for_service_shutdown(), 1)
    finally:
        answer.set()
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")


@pytest.mark.parametrize("change", ["bind", "rebind", "supersede"])
async def test_same_interrupt_survives_a_control_owner_update(managers, change):
    manager, _, engine, other, _ = managers
    if change == "bind":
        tid = (await manager.deliver(DeliveryRequest(SID, "p3", "first"), context=_context())).turn_id
    else:
        tid, _ = await _activate(manager)
    if change != "bind":
        manager.controller.command_handler.handle_stop.return_value = False
    replacement = await manager.deliver(DeliveryRequest(SID, "p0", "next"), context=_context())
    before = _turn(engine, tid)
    if change != "bind":
        assert before["control_state"] == "reconciling"
    manager.controller.command_handler.handle_stop = AsyncMock(return_value=True)
    observations, _ = manager.scan_runtime_delivery_recovery(limit=5, occupied=frozenset())
    observed = next(item for item in observations if item.predecessor_turn_id == tid)
    with _writer(other) as (hold, released):
        hold()
        handled = await manager.recover_runtime_delivery_observation(observed)
        assert not released.is_set()
    if change == "bind":
        # No await between the bind and the next hold: a premature wake
        # on the starting Turn would swallow the one from the real owner.
        manager._active_identity = lambda *_: (tid, "native")
        _, interrupt, _ = manager._commit_native_start_db(
            session_id=SID, logical_turn_id=tid, runtime_key="k", runtime_turn_id="r",
            native_turn_id="native", execution=None, handoff_id="",
        )
        assert interrupt
        with _writer(other) as (hold, released):
            hold()
            assert not await manager._run_pending_interrupt(SID, tid) and not released.is_set()
    elif change == "rebind":
        with engine.begin() as conn:
            assert store.rebind_restored_native_generation(
                conn, tid, expected_version=before["version"], expected_native_turn_id=before["native_turn_id"],
                restored_native_turn_id="new-native",
            )
        manager._active_identity = lambda *_: (tid, "new-native")
    else:
        joined = await manager.deliver(DeliveryRequest(SID, "p0", None, person_stop=True), context=_context())
        assert joined.reason == "joined_unconfirmed_interrupt"
        assert _row(engine, replacement.delivery_id)["state"] == "queued"
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")
    assert handled is (change != "bind")
    assert _turn(engine, tid)["control_attempt_id"] == before["control_attempt_id"]
    manager.controller.command_handler.handle_stop.assert_awaited_once()


@pytest.mark.parametrize("phase", ["signaling", "recording"])
async def test_deferred_interrupt_joins_the_early_stop_once(managers, phase, monkeypatch):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    _pending(engine, tid)
    entered, answer, woke = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    original = manager._run_pending_interrupt

    async def stop(ctx):
        calls.append(ctx.platform_specific["turn_token"])
        if len(calls) == 1:
            entered.set()
            await answer.wait()
        return True

    async def observe(*args, **kwargs):
        result = await original(*args, **kwargs)
        if kwargs.get("retry_control") and (tid in manager._early_stops if phase == "recording" else released.is_set()):
            woke.set()
        return result

    manager.controller.command_handler.handle_stop = stop
    monkeypatch.setattr(manager, "_run_pending_interrupt", observe)
    with _writer(other) as (hold, released):
        hold()
        assert not await manager._run_pending_interrupt(SID, tid)
        press = asyncio.create_task(manager.cancel(SID, person_stop=True))
        await asyncio.wait_for(entered.wait(), 1)
        if phase == "recording":
            answer.set()
            assert (await press)["interrupt_accepted"]
            await asyncio.wait_for(woke.wait(), 1)
        assert not released.is_set()
    if phase == "signaling":
        try:
            await asyncio.wait_for(woke.wait(), 1)
        finally:
            answer.set()
            assert (await press)["interrupt_accepted"]
    assert calls == [tid]
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")
    assert calls == [tid]


async def test_not_active_during_shutdown_is_confirmed_and_consumed_on_restart(managers):
    manager, restarted, engine, other, starts = managers
    tid, _ = await _activate(manager)
    signaled = asyncio.Event()

    async def inactive(ctx):
        hold()
        ctx.platform_specific["stop_failure_reason"] = "not_active"
        signaled.set()
        return False

    manager.controller.command_handler.handle_stop = inactive
    with _writer(other) as (hold, released):
        press = asyncio.create_task(manager.cancel(SID, person_stop=True))
        await asyncio.wait_for(signaled.wait(), 1)
        assert not released.is_set() and not press.done()
    await manager.release_for_service_shutdown()
    result = await press
    assert _turn(engine, tid)["control_receipt_outcome"] == "not_active"
    await restarted.recover_durable_delivery_state(SID, service_restart=True)
    turn = _turn(engine, tid)
    assert (turn["state"], turn["terminal_outcome"], turn["settled_by"]) == ("terminal", "canceled", "adapter_not_active")
    from tests.test_person_stop_row import _rows
    with engine.connect() as conn:
        assert len(_rows(conn)) == 1
    assert len(starts) == 1 and result["ok"] and result["status"] == "cancel_requested"


async def test_deferred_steer_whose_turn_ended_arrives_once(managers):
    manager, _, engine, other, starts = managers
    tid, _ = await _activate(manager)
    queued = await _pending_steer(manager, engine, tid)
    with _writer(other) as (hold, released):
        hold()
        await manager._run_pending_steers(SID, tid, _context())
        assert not released.is_set()
    # Commit the terminal before the waiting task can run its first step.
    manager._terminalize_durable_turn(tid, "completed", settled_by="result", evidence_kind="result")
    await manager._resume_durable_session(SID)
    await _eventually(lambda: not manager._control_writers)
    row = _row(engine, queued.delivery_id)
    assert row["state"] == "claimed" and row["turn_id"] != tid
    assert starts == [(tid, "primary"), (row["turn_id"], "steer me")]
    manager._steer.assert_not_awaited()


@pytest.mark.parametrize("kind", ["interrupt", "steer", "reservation"])
async def test_recovery_with_rows_has_no_new_suspension(managers, kind, monkeypatch):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    after_receipt = asyncio.Event()
    if kind == "interrupt":
        _pending(engine, tid)
    elif kind == "steer":
        queued = await _pending_steer(manager, engine, tid)
        finish = manager._finish_steer

        async def observe(*args, **kwargs):
            result = await finish(*args, **kwargs)
            asyncio.get_running_loop().call_soon(after_receipt.set)
            return result

        manager._finish_steer = observe
    else:
        with engine.begin() as conn:
            reserved = manager._insert_delivery(
                conn, DeliveryRequest(SID, "p0", "replace"), priority="p0", state="reserved",
            )

    async def recover():
        await manager.recover_durable_delivery_state(SID)
        assert not after_receipt.is_set()

    # Master already awaits browser handover reconciliation for each live Turn.
    # Observe the same loop step that returns from that real worker.
    from storage.browser_handover_receipts import reconcile

    reconciled = asyncio.Event()
    to_thread = asyncio.to_thread

    async def observe_worker(func, *args, **kwargs):
        result = await to_thread(func, *args, **kwargs)
        if func is reconcile:
            reconciled.set()
        return result

    monkeypatch.setattr(asyncio, "to_thread", observe_worker)
    task = asyncio.create_task(recover())
    async with asyncio.timeout(2):
        await reconciled.wait()
    if kind == "steer":
        # Base already awaits the off-loop steer receipt, but reaches the
        # adapter after reconciliation and returns in the receipt's last step.
        manager._steer.assert_awaited_once()
    else:
        assert task.done()
    await task
    if kind == "steer":
        assert _row(engine, queued.delivery_id)["state"] == "accepted"
    else:
        manager.controller.command_handler.handle_stop.assert_awaited_once()
        assert _turn(engine, tid)["control_receipt_outcome"] == "accepted"
        if kind == "reservation":
            assert _row(engine, reserved["id"])["state"] == "interrupt_waiting"


async def test_quiet_recovery_completes_in_one_loop_step(managers):
    manager, *_ = managers
    for scope in (None, SID):
        recovery = asyncio.create_task(manager.recover_durable_delivery_state(scope, service_restart=True))
        await asyncio.sleep(0)
        assert recovery.done() and recovery.result() == []
