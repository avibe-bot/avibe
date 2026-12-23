"""Focused tests for offloading _terminalize_durable_turn SQLite writes off the controller loop."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.controller import Controller
from core.native_dispatch_phase import DISPATCH_PHASE_ATTEMPTING, set_dispatch_phase
from core.run_settlement import SETTLED_BY_STOPPED, SETTLED_BY_TERMINAL_RESULT
from core.runtime_activation import RuntimeActivationRegistry, RuntimeActivationResolution
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.services.dispatch import TurnDispatchOutcome
from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
from core.session_turns import DeliveryRequest, SessionTurnManager, Turn
from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AGENT_RUNTIME_TURN_TOKEN
from modules.agents.service import AgentService
from modules.im import MessageContext
from storage import loop_writers, message_deliveries as delivery_store
from storage.agent_session_rows import create_agent_session_row
from storage.db import (
    create_sqlite_engine,
    dispose_cached_sqlite_engines,
    get_cached_sqlite_engine,
)
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, session_turns
from storage.workbench_sessions_service import get_session
from tests import hang_guard


@pytest.fixture
def isolated_terminal_census(monkeypatch, tmp_path: Path):
    """Prepare an isolated SQLite DB and bind loop_writers census to the test asyncio loop thread."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    dispose_cached_sqlite_engines()
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1").scalar_one()
    engine_b = create_sqlite_engine(tmp_path / "state" / "vibe.sqlite")

    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()
    try:
        yield tmp_path, engine, engine_b
    finally:
        loop_writers.unbind_loop_thread()
        engine_b.dispose()
        dispose_cached_sqlite_engines()


def _seed_session(engine, session_id: str, *, backend: str = "vibey", workdir: str = "/tmp") -> None:
    with engine.begin() as conn:
        create_agent_session_row(
            conn,
            session_id=session_id,
            scope_id=None,
            session_anchor=f"anchor-{session_id}",
            agent_backend=backend,
            agent_variant=backend,
            workdir=workdir,
        )


def _minimal_controller() -> Controller:
    ctrl = Controller.__new__(Controller)
    ctrl.runtime_work_supervisor = None
    ctrl._agent_status_seq_lock = threading.Lock()
    ctrl._agent_status_seq = {}
    ctrl._agent_status_inflight = {}
    ctrl._pending_session_binds = {}
    ctrl.config = SimpleNamespace(language="en")
    ctrl.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
    return ctrl


def _context(session_id: str, *, backend: str = "vibey") -> MessageContext:
    return MessageContext(
        user_id="U_term_perf",
        channel_id=session_id,
        platform="avibe",
        platform_specific={
            "workbench_session_id": session_id,
            "agent_session_id": session_id,
            "agent_session_target": {
                "id": session_id,
                "agent_backend": backend,
                "session_anchor": f"anchor-{session_id}",
            },
        },
    )


def _make_manager(ctrl: Controller, *, backend: str = "vibey") -> SessionTurnManager:
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend=backend))
    ctrl.session_turns = manager
    agent_service = AgentService(ctrl)
    ctrl.agent_service = agent_service
    ctrl.register_turn_sink = manager.register_turn_sink
    ctrl.get_turn_sink = manager.get_turn_sink
    ctrl.pop_turn_sink = manager.pop_turn_sink
    return manager


def test_async_turn_completion_and_successor_activation_record_zero_loop_writes(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """Live runner completion via on_terminal_delivery_complete + successor claim/launch
    must record ZERO controller-loop SQLite writes while preserving session.status -> turn.end
    ordering and durable terminal evidence (positive control proves sync path records a write)."""
    import core.session_turns as session_turns_module

    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_term_zero", backend="vibey", workdir=str(tmp_path))
    _seed_session(engine, "ses_term_sync_ctrl", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")

    dispatched: list[tuple[str, str]] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_done = asyncio.Event()
    events: list[tuple[str, str]] = []

    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: events.append((name, str((payload or {}).get("session_id") or ""))),
    )

    async def _fake_dispatch(_controller_arg, context, text, **_kwargs):
        turn_id = str(context.platform_specific["turn_token"])
        dispatched.append((turn_id, text))
        set_dispatch_phase(context, DISPATCH_PHASE_ATTEMPTING)
        context.platform_specific[AGENT_RUNTIME_TURN_KEY] = f"rt-{turn_id}"
        context.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = f"tok-{turn_id}"
        await manager.schedule_native_start(
            context, backend="vibey", runtime_key=f"rt-{turn_id}", runtime_turn_id=f"tok-{turn_id}",
        )
        if text == "turn-one":
            first_started.set()
            await release_first.wait()
        manager.on_terminal_result(
            context,
            is_error=False,
            terminal_evidence={"result_text": f"reply:{text}", "settles_run": True},
        )
        manager.on_terminal_delivery_complete(context)
        if text == "turn-two":
            second_done.set()
        return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

    monkeypatch.setattr(session_turns_module, "dispatch_turn_with_outcome", _fake_dispatch)

    loop_writers._totals.clear()

    async def _exercise() -> tuple[str, str]:
        first = await manager.deliver(
            DeliveryRequest(session_id="ses_term_zero", priority="p1", content="turn-one"),
            context=_context("ses_term_zero", backend="vibey"),
        )
        assert first.turn_id
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_term_zero", priority="p3", content="turn-two"),
            context=_context("ses_term_zero", backend="vibey"),
        )
        assert queued.state == "queued"

        first_runner = manager.in_flight["ses_term_zero"].task
        release_first.set()
        await asyncio.wait_for(first_runner, timeout=2.0)
        await asyncio.wait_for(second_done.wait(), timeout=2.0)
        if (entry := manager.in_flight.get("ses_term_zero")) is not None:
            await asyncio.wait_for(entry.task, timeout=2.0)
        await manager._drain_session_pending_terminals("ses_term_zero")
        return str(first.turn_id), str(queued.delivery_id)

    first_turn_id, queued_delivery_id = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Expected 0 controller-loop SQLite writes during async turn completion; got {loop_writers._totals}"
    )
    assert [text for _, text in dispatched] == ["turn-one", "turn-two"]
    second_turn_id = dispatched[1][0]
    with engine.connect() as conn:
        t1 = delivery_store.get_turn(conn, first_turn_id)
        t2 = delivery_store.get_turn(conn, second_turn_id)
        d2 = delivery_store.get_delivery(conn, queued_delivery_id)
        session = get_session(conn, "ses_term_zero")
    assert t1 is not None and t1["state"] == "terminal" and t1["terminal_outcome"] == "completed"
    assert json.loads(t1["terminal_evidence_json"])["result_text"] == "reply:turn-one"
    assert t2 is not None and t2["state"] == "terminal" and t2["terminal_outcome"] == "completed"
    assert d2 is not None and d2["state"] == "accepted" and d2["turn_id"] == second_turn_id
    assert session["agent_status"] == "idle"
    assert not manager._pending_terminals
    session_events = [name for name, sid in events if sid == "ses_term_zero" and name in {"session.status", "turn.end"}]
    assert session_events[-2:] == ["session.status", "turn.end"]

    # Positive control: synchronous _terminalize_durable_turn on the loop thread IS recorded by loop_writers.
    async def _seed_sync_control() -> str:
        ctrl_manager = _make_manager(_minimal_controller(), backend="vibey")
        ctrl_manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

        async def _noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(ctrl_manager, "_run", _noop)
        res = await ctrl_manager.deliver(
            DeliveryRequest(session_id="ses_term_sync_ctrl", priority="p1", content="sync control"),
            context=_context("ses_term_sync_ctrl", backend="vibey"),
        )
        tid = str(res.turn_id)
        ctx = _context("ses_term_sync_ctrl", backend="vibey")
        ctx.platform_specific["turn_token"] = tid
        await ctrl_manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        return tid

    t_ctrl = asyncio.run(_seed_sync_control())
    loop_writers._totals.clear()
    sync_res = manager._terminalize_durable_turn(t_ctrl, "completed", evidence_kind="terminal_reconciliation")
    assert sync_res["changed"] is True
    assert loop_writers._totals, "Positive control: sync _terminalize_durable_turn must appear in loop_writers"


def test_async_terminal_entrypoints_record_zero_loop_writes(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """terminalize_turn, on_native_terminal, stale cancel, and release_for_service_shutdown
    all run terminalization off the controller event loop with 0 loop writes."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    for sid in ("ses_explicit", "ses_native", "ses_cancel", "ses_shutdown"):
        _seed_session(engine, sid, backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    async def _seed_active_turn(session_id: str, runtime_turn_id: str) -> str:
        manager._active_identity = lambda _b, _s, tid: (tid, f"nt-{session_id}")
        admitted = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p1", content=f"work:{session_id}"),
            context=_context(session_id, backend="vibey"),
        )
        tid = str(admitted.turn_id)
        ctx = _context(session_id, backend="vibey")
        ctx.platform_specific["turn_token"] = tid
        await manager.schedule_native_start(
            ctx, backend="vibey", runtime_key=f"rk-{session_id}", runtime_turn_id=runtime_turn_id,
        )
        return tid

    async def _exercise() -> tuple[str, str, str, str]:
        t_explicit = await _seed_active_turn("ses_explicit", "rt-exp")
        t_native = await _seed_active_turn("ses_native", "rt-nat")
        t_cancel = await _seed_active_turn("ses_cancel", "rt-can")
        t_shutdown = await _seed_active_turn("ses_shutdown", "rt-shd")
        loop_writers._totals.clear()

        # 1. terminalize_turn
        assert await manager.terminalize_turn(t_explicit, outcome="completed") is True

        # 2. on_native_terminal (async off-loop task)
        native_ctx = _context("ses_native", backend="vibey")
        native_ctx.platform_specific["turn_token"] = t_native
        native_ctx.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = "rt-nat"
        native_task = manager.on_native_terminal(native_ctx, outcome="completed")
        assert native_task is not None
        await asyncio.wait_for(native_task, timeout=2.0)

        # 3. cancel (stale runtime gone -> async terminalize)
        manager._active_identity = lambda *_args: None
        cancel_res = await manager.cancel("ses_cancel")
        assert cancel_res["ok"] is True and cancel_res["status"] == "stale_released"

        # 4. release_for_service_shutdown with a pending terminal
        shutdown_ctx = _context("ses_shutdown", backend="vibey")
        shutdown_ctx.platform_specific["turn_token"] = t_shutdown
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_shutdown"] = Turn(task=holder, context=shutdown_ctx, logical_turn_id=t_shutdown)
        manager.on_terminal_result(shutdown_ctx, is_error=False, terminal_evidence={"result_text": "done"})
        manager.on_terminal_delivery_complete(shutdown_ctx)
        await manager.release_for_service_shutdown()
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        return t_explicit, t_native, t_cancel, t_shutdown

    t_explicit, t_native, t_cancel, t_shutdown = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Expected 0 loop SQLite writes across async terminal entrypoints; got {loop_writers._totals}"
    )
    with engine.connect() as conn:
        for tid in (t_explicit, t_native, t_cancel, t_shutdown):
            row = delivery_store.get_turn(conn, tid)
            assert row is not None and row["state"] == "terminal", f"{tid} not terminal: {row}"
    assert not manager._pending_terminals


def test_concurrent_competing_terminal_writers_serialize_cleanly_without_races(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """Two concurrent async terminal writers for the same Turn serialize via _turn_terminalize_lock:
    exactly one changes the row, delivered evidence wins, and no lock or pending entry leaks."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_compete", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    real_run_tx = manager._run_terminalize_transaction
    entered_worker = threading.Event()
    release_worker = threading.Event()
    tx_calls: list[str] = []

    def _gated_tx(**kwargs):
        tx_calls.append(str(kwargs.get("evidence_kind")))
        if len(tx_calls) == 1:
            entered_worker.set()
            assert release_worker.wait(timeout=2.0)
        return real_run_tx(**kwargs)

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _gated_tx)

    async def _exercise() -> tuple[str, dict, dict]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_compete", priority="p1", content="race"),
            context=_context("ses_compete", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_compete", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")

        loop_writers._totals.clear()
        w1 = asyncio.create_task(
            manager._terminalize_durable_turn_async(
                turn_id,
                "completed",
                settled_by=SETTLED_BY_TERMINAL_RESULT,
                evidence_kind="terminal_result",
                evidence={"result_text": "winner"},
            )
        )
        await asyncio.to_thread(entered_worker.wait, 2.0)

        w2 = asyncio.create_task(
            manager._terminalize_durable_turn_async(
                turn_id,
                "failed",
                settled_by=SETTLED_BY_STOPPED,
                evidence_kind="runner_release",
            )
        )
        await asyncio.sleep(0.02)
        assert not w2.done(), "Competing terminal writer must serialize behind active off-loop commit"

        release_worker.set()
        r1, r2 = await asyncio.wait_for(asyncio.gather(w1, w2), timeout=2.0)
        return turn_id, r1, r2

    turn_id, r1, r2 = asyncio.run(_exercise())
    assert r1["changed"] is True
    assert r2["changed"] is False
    assert tx_calls == ["terminal_result"]
    assert not manager._pending_terminals
    assert loop_writers._totals == {}
    with engine.connect() as conn:
        row = delivery_store.get_turn(conn, turn_id)
    assert row is not None and row["state"] == "terminal"
    assert row["terminal_evidence_kind"] == "terminal_result"
    assert json.loads(row["terminal_evidence_json"])["result_text"] == "winner"


def test_late_accepted_steer_receipt_during_offloop_terminalize_persists_with_zero_loop_writes(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """An ACCEPTED steer receipt arriving while off-loop terminalization is already in flight
    is persisted off-loop before _pending_terminals clears and materializes cleanly."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_late_steer", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    steer_entered = asyncio.Event()
    release_steer = asyncio.Event()

    async def _paused_steer(_backend, _req):
        steer_entered.set()
        await release_steer.wait()
        return steer_result(SteerOutcome.ACCEPTED, reason="accepted_mid_terminal")

    monkeypatch.setattr(manager, "_attempt_steer", _paused_steer)

    real_run_tx = manager._run_terminalize_transaction
    tx_entered = threading.Event()
    release_tx = threading.Event()

    def _paused_tx(**kwargs):
        if kwargs.get("evidence_kind") == "terminal_result":
            tx_entered.set()
            assert release_tx.wait(timeout=2.0)
        return real_run_tx(**kwargs)

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _paused_tx)

    async def _exercise() -> tuple[str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_late_steer", priority="p1", content="base"),
            context=_context("ses_late_steer", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_late_steer", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        ctrl.set_agent_status("ses_late_fail", "running")

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_late_steer"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)

        steer_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_late_steer", priority="p1", content="mid-terminal steer"),
                context=_context("ses_late_steer", backend="vibey"),
            )
        )
        await asyncio.wait_for(steer_entered.wait(), timeout=2.0)

        loop_writers._totals.clear()
        manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "done"})
        manager.on_terminal_delivery_complete(ctx)
        await asyncio.to_thread(tx_entered.wait, 2.0)

        # Steer returns ACCEPTED *after* the off-loop terminal tx already started!
        release_steer.set()
        await asyncio.sleep(0.02)
        pending = manager._pending_terminals[turn_id]
        assert pending.accepted_steers, "Accepted steer receipt must attach to in-flight pending terminal"

        release_tx.set()
        steer_res = await asyncio.wait_for(steer_task, timeout=2.0)
        await asyncio.wait_for(manager._join_terminal_cleanup(turn_id), timeout=2.0)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop("ses_late_steer", None)
        return turn_id, str(steer_res.delivery_id)

    turn_id, steer_delivery_id = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during late-steer terminalize: {loop_writers._totals}"
    assert not manager._pending_terminals
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        delivery = delivery_store.get_delivery(conn, steer_delivery_id)
    assert turn is not None and turn["state"] == "terminal"
    assert delivery is not None and delivery["state"] == "accepted" and delivery["turn_id"] == turn_id


def test_writer_lock_contention_retries_offloop_and_activates_successor(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """When SQLite is locked by another writer, off-loop _PendingDurableTerminal retries
    without blocking the controller loop and promotes the queued successor once released."""
    tmp_path, engine, engine_b = isolated_terminal_census
    _seed_session(engine, "ses_contend", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    started: list[str] = []

    async def _capture_run(_sid, _ctx, text, **_kwargs):
        started.append(text)

    monkeypatch.setattr(manager, "_run", _capture_run)

    async def _exercise() -> tuple[str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_contend", priority="p1", content="primary"),
            context=_context("ses_contend", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_contend", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")

        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_contend", priority="p3", content="queued-after-contention"),
            context=_context("ses_contend", backend="vibey"),
        )
        assert queued.state == "queued"

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_contend"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)

        blocker_held = threading.Event()
        release_blocker = threading.Event()

        def _hold_writer() -> None:
            with engine_b.connect() as blocker:
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
                blocker_held.set()
                assert release_blocker.wait(timeout=5.0)
                blocker.rollback()

        blocker_thread = threading.Thread(target=_hold_writer)
        blocker_thread.start()
        try:
            assert await asyncio.to_thread(blocker_held.wait, 2.0)
            loop_writers._totals.clear()
            manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "ok"})
            manager.on_terminal_delivery_complete(ctx)
            pending = manager._pending_terminals[turn_id]
            await asyncio.sleep(0.08)
            assert not pending.task.done(), "Contended off-loop terminal must keep retrying while locked"
            release_blocker.set()
            result = await asyncio.wait_for(pending.task, timeout=2.0)
            assert result["changed"] is True
            assert result["successor_turn_id"]
        finally:
            release_blocker.set()
            await asyncio.to_thread(blocker_thread.join, 5.0)

        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop("ses_contend", None)
        await manager._resume_post_terminal("ses_contend")
        return turn_id, str(queued.delivery_id)

    turn_id, queued_id = asyncio.run(_exercise())
    assert loop_writers._totals == {}
    assert not manager._pending_terminals
    assert started == ["primary", "queued-after-contention"]
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
        assert delivery_store.get_delivery(conn, queued_id)["state"] == "claimed"


@pytest.mark.parametrize("fence", ["generation_retired", "shutdown", "backend_drain", "reset"])
def test_mid_commit_fences_compensate_claimed_successor_offloop(
    isolated_terminal_census,
    monkeypatch,
    caplog,
    fence: str,
) -> None:
    """If runtime generation retires, shutdown clears resume_successors, backend drain engages,
    or conversation reset starts while an off-loop terminal tx claims a FIFO successor, the
    predecessor stays terminal, the successor is compensated back to queued, and 0 loop writes occur."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    session_id = f"ses_fence_{fence}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="codex")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    registry = RuntimeActivationRegistry()
    registry.bind_loop_thread()
    identity = registry.attach("codex", f"gen-{fence}")
    ctrl.agent_service.activation_registry = registry
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(authoritative=True, identity=identity)
    )

    real_run_tx = manager._run_terminalize_transaction
    tx_committed = threading.Event()
    allow_return = threading.Event()

    def _pause_after_commit(**kwargs):
        tx = real_run_tx(**kwargs)
        if kwargs.get("evidence_kind") == "terminal_result" and tx.result.get("successor_turn_id"):
            tx_committed.set()
            assert allow_return.wait(timeout=2.0)
        return tx

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _pause_after_commit)

    async def _exercise() -> tuple[str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p1", content="primary"),
            context=_context(session_id, backend="codex"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context(session_id, backend="codex")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="codex", runtime_key="rk", runtime_turn_id="rt")

        queued = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p3", content="queued-next"),
            context=_context(session_id, backend="codex"),
        )
        assert queued.state == "queued"

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight[session_id] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)

        loop_writers._totals.clear()
        manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "done"})
        manager.on_terminal_delivery_complete(ctx)
        pending = manager._pending_terminals[turn_id]
        await asyncio.to_thread(tx_committed.wait, 2.0)

        if fence == "generation_retired":
            assert registry.retire_if_current(identity, lambda: True) is True
        elif fence == "shutdown":
            pending.resume_successors = False
        elif fence == "backend_drain":
            manager.begin_backend_drain("codex")
        elif fence == "reset":
            manager._resetting_conversations.add(session_id)

        allow_return.set()
        result = await asyncio.wait_for(pending.task, timeout=2.0)
        assert result["changed"] is True
        assert result["successor_turn_id"] is None
        assert result["defer_queue_resume"] is True

        if fence == "reset":
            manager._resetting_conversations.discard(session_id)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop(session_id, None)
        return turn_id, str(queued.delivery_id)

    turn_id, queued_id = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during {fence} fence: {loop_writers._totals}"
    assert "off the controller loop" not in caplog.text
    assert not manager._pending_terminals
    with engine.connect() as conn:
        pred = delivery_store.get_turn(conn, turn_id)
        queued_row = delivery_store.get_delivery(conn, queued_id)
        active = delivery_store.active_turn(conn, session_id)
        session = get_session(conn, session_id)
    assert pred is not None and pred["state"] == "terminal"
    assert queued_row is not None and queued_row["state"] == "queued"
    assert active is None
    assert session["agent_status"] == "idle"
    if fence == "backend_drain":
        assert session_id in manager._deferred_restart_sessions.get("codex", set())


def test_recovery_joins_native_receipt_scheduled_after_initial_drain(isolated_terminal_census, monkeypatch):
    """MESSAGE-DELIVERY-017: identity alone must not publish acceptance ahead of the full receipt."""
    tmp_path, engine, _ = isolated_terminal_census
    sid = "ses_receipt"
    with engine.begin() as conn:
        create_agent_session_row(
            conn, session_id=sid, scope_id=None, session_anchor=f"anchor-{sid}", agent_backend="vibey",
            workdir=str(tmp_path), metadata={"backend_handoff": {"id": "switch"}},
        )
    manager = _make_manager(_minimal_controller())
    manager._active_identity = lambda *_: None
    manager._run = AsyncMock(return_value=None)
    published = []
    manager._publish_materialized_delivery = lambda mid, *_: published.append(mid)
    commit = manager._commit_native_start_db
    entered, release = threading.Event(), threading.Event()

    def paused_commit(**kwargs):
        entered.set()
        hang_guard.wait(release, "release native receipt")
        return commit(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", paused_commit)

    async def exercise():
        admitted = await manager.deliver(DeliveryRequest(session_id=sid, priority="p1", content="first"), context=_context(sid))
        tid = admitted.turn_id
        ctx = _context(sid)
        ctx.platform_specific.update({
            "turn_token": tid, "vibey_execution": {"agent_name": "original"}, BACKEND_HANDOFF_TURN_KEY: "switch",
        })
        manager._active_identity = lambda *_: (tid, "native")
        join = manager._join_session_native_start
        drained, resume, joining = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def observe_join(session):
            if drained.is_set():
                joining.set()
                await join(session)
            else:
                await join(session)
                drained.set()
                await resume.wait()

        monkeypatch.setattr(manager, "_join_session_native_start", observe_join)
        recovery = asyncio.create_task(manager.recover_durable_delivery_state(sid))
        await hang_guard.within(drained.wait(), "initial native-start drain")
        native = manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        try:
            await asyncio.to_thread(hang_guard.wait, entered, "native receipt writer")
            resume.set()
            recovery.add_done_callback(lambda _: joining.set())
            await hang_guard.within(joining.wait(), "per-owner join or premature recovery exit")
            assert not recovery.done() and not published
            assert sid in manager._inflight_admissions
        finally:
            release.set()
        await asyncio.gather(native, recovery)
        assert published == [admitted.delivery_id]
        with engine.connect() as conn:
            turn = delivery_store.get_turn(conn, tid)
            metadata = conn.execute(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid)).scalar_one()
        assert (turn["state"], turn["runtime_key"], turn["runtime_turn_id"], turn["native_turn_id"]) == (
            "active", "rk", "rt", "native",
        )
        assert delivery_store.recorded_execution(turn) == {"agent_name": "original"}
        assert json.loads(metadata)["backend_handoff"]["accepted"] is True

    asyncio.run(exercise())


@pytest.mark.parametrize("gate", ["admission", "owner_read", "terminal_read"])
def test_recovery_and_persisted_start_have_one_owner(isolated_terminal_census, monkeypatch, gate):
    """MESSAGE-DELIVERY-017: start and restart replay exclude each other in both orders."""
    tmp_path, engine, _ = isolated_terminal_census
    sid = "ses_start_race"
    _seed_session(engine, sid, workdir=str(tmp_path))
    manager = _make_manager(_minimal_controller())
    manager._active_identity = lambda *_: None
    manager._run = AsyncMock(return_value=None)
    start = manager._start_persisted_turn

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        request = DeliveryRequest(session_id=sid, priority="p1", content="once")

        async def pause_start(tid, **kwargs):
            entered.set()
            await release.wait()
            return await start(tid, **kwargs)

        if gate == "admission":
            monkeypatch.setattr(manager, "_start_persisted_turn", pause_start)
            launch = asyncio.create_task(manager.deliver(request, context=_context(sid)))
            await hang_guard.within(entered.wait(), "committed admission")
        else:
            # Leave a committed claim for the independent runtime-work launcher.
            monkeypatch.setattr(manager, "_start_persisted_turn", AsyncMock(return_value=False))
            await manager.deliver(request, context=_context(sid))
            monkeypatch.setattr(manager, "_start_persisted_turn", start)
        with engine.connect() as conn:
            turn = delivery_store.active_turn(conn, sid)
        tid, attempt = turn["id"], turn["start_attempt_id"]
        assert sid not in manager._inflight_admissions

        def terminalize():
            return manager._terminalize_durable_turn_async(
                tid, "not_written", session_id=sid, skip_if_live_start=True,
                expected_start_attempt_id=attempt, resume_successors=False,
            )

        if gate != "admission":
            run = manager._run_off_loop

            async def pause_first_read(operation):
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                return await run(operation)

            monkeypatch.setattr(manager, "_run_off_loop", pause_first_read)
            if gate == "terminal_read":
                terminal = asyncio.create_task(terminalize())
                await hang_guard.within(entered.wait(), "terminal owner read")
                assert manager._defer_for_pending_terminal(sid)
                assert not manager._defer_for_pending_terminal("unrelated")
                assert not await start(tid)
                release.set()
                assert (await terminal)["changed"]
                manager._run.assert_not_awaited()
                return
            launch = asyncio.create_task(start(tid, read_owner_off_loop=True))
            await hang_guard.within(entered.wait(), "off-loop start owner read")

        assert manager._start_is_live(sid, tid, attempt)
        assert await manager.recover_durable_delivery_state(sid, service_restart=True) == []
        assert await terminalize() == {"changed": False}
        with engine.connect() as conn:
            row = delivery_store.get_turn(conn, tid)
            assert conn.execute(select(session_turns.c.id).where(session_turns.c.session_id == sid)).scalars().all() == [tid]
        assert row["state"] == "starting" and row["start_receipt_outcome"] is None
        release.set()
        await launch
        manager._run.assert_awaited_once()

    asyncio.run(exercise())
    assert not manager._pending_start_turns and not manager._inflight_terminals


def test_deliver_send_now_recovery_and_reset_join_inflight_offloop_terminalize(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """Happens-before barriers: deliver, send_now, recover_durable_delivery_state, and
    _drain_session_pending_terminals all wait for an in-flight off-loop terminal commit."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_barriers", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda *_: None

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    real_run_tx = manager._run_terminalize_transaction
    tx_entered = threading.Event()
    release_tx = threading.Event()

    def _paused_tx(**kwargs):
        if kwargs.get("evidence_kind") == "terminal_result":
            tx_entered.set()
            assert release_tx.wait(timeout=2.0)
        return real_run_tx(**kwargs)

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _paused_tx)

    async def _exercise() -> tuple[str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_barriers", priority="p1", content="first"),
            context=_context("ses_barriers", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}") if tid == turn_id else None
        ctx = _context("ses_barriers", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        ctrl.set_agent_status("ses_late_fail", "running")

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_barriers"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)

        manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "done"})
        manager.on_terminal_delivery_complete(ctx)
        assert await asyncio.to_thread(tx_entered.wait, 2.0)

        # Observe the real terminal barrier, then order only the *next* admission:
        # recovery inspects the terminal owner before the no-op runner's new claim.
        barrier = manager._inflight_terminals[turn_id].done
        wait, admit = barrier.wait, manager._admit_p1
        waiting, recover_done = asyncio.Event(), asyncio.Event()
        waiters = set()

        async def observe_wait():
            waiters.add(asyncio.current_task())
            if len(waiters) == 4:
                waiting.set()
            return await wait()

        async def admit_after_recovery(*args, **kwargs):
            await recover_done.wait()
            return await admit(*args, **kwargs)

        monkeypatch.setattr(barrier, "wait", observe_wait)
        monkeypatch.setattr(manager, "_admit_p1", admit_after_recovery)
        deliver_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_barriers", priority="p1", content="after-terminal"),
                context=_context("ses_barriers", backend="vibey"),
            )
        )
        send_now_task = asyncio.create_task(manager.send_now("ses_barriers"))
        recover_task = asyncio.create_task(manager.recover_durable_delivery_state(session_id="ses_barriers"))
        recover_task.add_done_callback(lambda _: recover_done.set())
        reset_drain_task = asyncio.create_task(manager._drain_session_pending_terminals("ses_barriers"))
        await asyncio.wait_for(waiting.wait(), timeout=2.0)
        assert waiters == {deliver_task, send_now_task, recover_task, reset_drain_task}
        assert not deliver_task.done()
        assert not send_now_task.done()
        assert not recover_task.done()
        assert not reset_drain_task.done()

        release_tx.set()
        new_res, send_now_res, _rec, _drain = await asyncio.wait_for(
            asyncio.gather(deliver_task, send_now_task, recover_task, reset_drain_task),
            timeout=2.0,
        )
        assert new_res.state == "claimed" and new_res.turn_id != turn_id
        assert send_now_res["ok"] is True

        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop("ses_barriers", None)
        return turn_id, str(new_res.turn_id)

    old_turn_id, new_turn_id = asyncio.run(_exercise())
    assert not manager._pending_terminals
    with engine.connect() as conn:
        old_row = delivery_store.get_turn(conn, old_turn_id)
        new_row = delivery_store.get_turn(conn, new_turn_id)
    assert old_row is not None and old_row["state"] == "terminal"
    assert new_row is not None and new_row["state"] == "starting"


def test_delivered_terminal_arriving_mid_read_is_adopted_before_write(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """If on_terminal_delivery_complete inserts a delivered _PendingDurableTerminal while
    a non-delivered _terminalize_durable_turn_async is suspended in _read_observed_and_binding,
    the re-read adopts the delivered evidence instead of overwriting it with runner_release."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_mid_read", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    real_get_turn = delivery_store.get_turn
    read_entered = threading.Event()
    release_read = threading.Event()
    paused_once = False

    def _paused_get_turn(conn, tid):
        nonlocal paused_once
        result = real_get_turn(conn, tid)
        if not paused_once and threading.current_thread() is not threading.main_thread() and result is not None:
            paused_once = True
            read_entered.set()
            assert release_read.wait(timeout=2.0)
        return result

    async def _exercise() -> str:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_mid_read", priority="p1", content="base"),
            context=_context("ses_mid_read", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_mid_read", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        ctrl.set_agent_status("ses_late_fail", "running")

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_mid_read"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)

        monkeypatch.setattr(delivery_store, "get_turn", _paused_get_turn)
        loop_writers._totals.clear()
        non_delivered = asyncio.create_task(
            manager._terminalize_durable_turn_async(
                turn_id,
                "failed",
                settled_by=SETTLED_BY_STOPPED,
                evidence_kind="runner_release",
            )
        )
        await asyncio.to_thread(read_entered.wait, 2.0)

        # Delivered outcome arrives on the loop while the non-delivered caller is mid-read!
        manager.on_terminal_result(
            ctx,
            is_error=False,
            terminal_evidence={"result_text": "delivered-wins", "settles_run": True},
        )
        manager.on_terminal_delivery_complete(ctx)
        assert turn_id in manager._pending_terminals

        release_read.set()
        await asyncio.wait_for(non_delivered, timeout=2.0)
        await asyncio.wait_for(manager._join_terminal_cleanup(turn_id), timeout=2.0)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop("ses_mid_read", None)
        return turn_id

    turn_id = asyncio.run(_exercise())
    assert loop_writers._totals == {}
    assert not manager._pending_terminals
    with engine.connect() as conn:
        row = delivery_store.get_turn(conn, turn_id)
    assert row is not None and row["state"] == "terminal"
    assert row["terminal_outcome"] == "completed"
    assert row["terminal_evidence_kind"] == "terminal_result"
    assert json.loads(row["terminal_evidence_json"])["result_text"] == "delivered-wins"


def test_direct_non_pending_terminalize_is_tracked_by_shutdown_and_defer_barriers(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """A direct non-pending _terminalize_durable_turn_async (e.g. terminalize_turn) is tracked
    in _inflight_terminals: _defer_for_pending_terminal returns True, _join_session_terminal waits,
    and release_for_service_shutdown fences resume_successors and compensates any claimed successor."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_direct_track", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    real_run_tx = manager._run_terminalize_transaction
    tx_committed = threading.Event()
    allow_return = threading.Event()

    def _pause_after_commit(**kwargs):
        tx = real_run_tx(**kwargs)
        if kwargs.get("evidence_kind") == "explicit_terminalize" and tx.result.get("successor_turn_id"):
            tx_committed.set()
            assert allow_return.wait(timeout=2.0)
        return tx

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _pause_after_commit)

    async def _exercise() -> tuple[str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_direct_track", priority="p1", content="primary"),
            context=_context("ses_direct_track", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_direct_track", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")

        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_direct_track", priority="p3", content="queued-after-direct"),
            context=_context("ses_direct_track", backend="vibey"),
        )
        assert queued.state == "queued"

        loop_writers._totals.clear()
        direct_task = asyncio.create_task(manager.terminalize_turn(turn_id, outcome="completed"))
        await asyncio.to_thread(tx_committed.wait, 2.0)

        # Direct non-pending terminalize has NO _pending_terminals entry, yet barriers must still see it!
        assert turn_id not in manager._pending_terminals
        assert manager._defer_for_pending_terminal("ses_direct_track") is True
        join_task = asyncio.create_task(manager._join_session_terminal("ses_direct_track"))
        shutdown_task = asyncio.create_task(manager.release_for_service_shutdown())
        await asyncio.sleep(0.02)
        assert not join_task.done()
        assert not shutdown_task.done()

        allow_return.set()
        changed, _joined, _released = await asyncio.wait_for(
            asyncio.gather(direct_task, join_task, shutdown_task),
            timeout=2.0,
        )
        assert changed is True
        assert manager._defer_for_pending_terminal("ses_direct_track") is False
        return turn_id, str(queued.delivery_id)

    turn_id, queued_id = asyncio.run(_exercise())
    assert loop_writers._totals == {}
    assert not manager._inflight_terminals
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
        assert delivery_store.get_delivery(conn, queued_id)["state"] == "queued"
        assert delivery_store.active_turn(conn, "ses_direct_track") is None
        assert get_session(conn, "ses_direct_track")["agent_status"] == "idle"


@pytest.mark.parametrize("comp_succeeds", [True, False])
def test_mid_commit_fence_always_suppresses_successor_and_publishes_queue_on_compensation(
    isolated_terminal_census,
    monkeypatch,
    comp_succeeds: bool,
) -> None:
    """Even when _compensate_terminal_successor_claim fails transiently, successor_turn_id is
    cleared and defer_queue_resume=True; when compensation succeeds, queue.updated is published."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    session_id = f"ses_comp_{comp_succeeds}"
    _seed_session(engine, session_id, backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    queue_updates: list[str] = []
    monkeypatch.setattr(manager, "_publish_queue_update", lambda sid: queue_updates.append(sid))

    real_run_tx = manager._run_terminalize_transaction
    tx_committed = threading.Event()
    allow_return = threading.Event()

    def _pause_after_commit(**kwargs):
        tx = real_run_tx(**kwargs)
        if kwargs.get("evidence_kind") == "terminal_result" and tx.result.get("successor_turn_id"):
            tx_committed.set()
            assert allow_return.wait(timeout=2.0)
        return tx

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _pause_after_commit)
    if not comp_succeeds:
        monkeypatch.setattr(
            manager,
            "_compensate_terminal_successor_claim",
            lambda **_kwargs: (False, None, False),
        )

    async def _exercise() -> dict:
        admitted = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p1", content="primary"),
            context=_context(session_id, backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context(session_id, backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p3", content="queued"),
            context=_context(session_id, backend="vibey"),
        )

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight[session_id] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)
        manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "done"})
        manager.on_terminal_delivery_complete(ctx)
        pending = manager._pending_terminals[turn_id]
        await asyncio.to_thread(tx_committed.wait, 2.0)
        pending.resume_successors = False
        allow_return.set()
        result = await asyncio.wait_for(pending.task, timeout=2.0)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop(session_id, None)
        return result

    result = asyncio.run(_exercise())
    assert result["changed"] is True
    assert result["successor_turn_id"] is None
    assert result["defer_queue_resume"] is True
    if comp_succeeds:
        assert session_id in queue_updates
    else:
        assert queue_updates == []


def test_post_commit_late_steer_fence_failure_still_publishes_and_latches_result(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """If persisting a late-arriving accepted_steer fence fails after the predecessor Turn
    already committed terminal, publish() and pending cleanup must still complete cleanly."""
    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_late_fail", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    events: list[str] = []
    inbox_publishes: list[str] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: events.append(name) if (payload or {}).get("session_id") == "ses_late_fail" else None,
    )
    orig_inbox_publish = manager._publish_terminal_inbox_update
    monkeypatch.setattr(
        manager,
        "_publish_terminal_inbox_update",
        lambda sid: (inbox_publishes.append(sid), orig_inbox_publish(sid)),
    )

    real_run_tx = manager._run_terminalize_transaction
    tx_committed = threading.Event()
    allow_return = threading.Event()

    def _pause_after_commit(**kwargs):
        tx = real_run_tx(**kwargs)
        if kwargs.get("evidence_kind") == "terminal_result":
            tx_committed.set()
            assert allow_return.wait(timeout=2.0)
        return tx

    monkeypatch.setattr(manager, "_run_terminalize_transaction", _pause_after_commit)
    monkeypatch.setattr(
        manager,
        "_persist_accepted_steer_fences",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("injected fence error")),
    )

    async def _exercise() -> dict:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_late_fail", priority="p1", content="base"),
            context=_context("ses_late_fail", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_late_fail", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        ctrl.set_agent_status("ses_late_fail", "running")

        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_late_fail"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)
        manager.on_terminal_result(ctx, is_error=False, terminal_evidence={"result_text": "committed"})
        manager.on_terminal_delivery_complete(ctx)
        pending = manager._pending_terminals[turn_id]
        await asyncio.to_thread(tx_committed.wait, 2.0)

        # Inject a late accepted steer right after commit, before _persist_accepted_steer_fences runs.
        pending.accepted_steers[("deliv-late", "att-late")] = {"reason": "late"}
        allow_return.set()
        result = await asyncio.wait_for(pending.task, timeout=2.0)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        manager.in_flight.pop("ses_late_fail", None)
        return result

    result = asyncio.run(_exercise())
    assert result["changed"] is True
    assert not manager._pending_terminals
    assert "session.status" in events
    assert inbox_publishes == ["ses_late_fail"]


def test_direct_settlement_without_result_retires_one_shot_job_on_loop_under_cancellation(
    isolated_terminal_census,
    monkeypatch,
) -> None:
    """Direct non-pending _terminalize_durable_turn_async with SETTLEMENTS_WITHOUT_RESULT runs
    run settlement off-loop, calls _retire_one_shot_job on the loop thread, and finishes publishing
    even when the caller task is cancelled while settlement runs off-loop."""
    from storage.models import agent_runs

    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_settle_cancel", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    async def _noop_run(*_args, **_kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)

    settle_entered = threading.Event()
    release_settle = threading.Event()
    settle_threads: list[int] = []
    retire_threads: list[int] = []
    retired_ids: list[str] = []
    events: list[str] = []

    def _settle_from_turn(run_ids, *, retire_job: bool = True, **_kwargs):
        assert retire_job is False
        settle_threads.append(threading.get_ident())
        settle_entered.set()
        assert release_settle.wait(timeout=2.0)
        return ["one-shot-task-1"]

    def _retire_one_shot(task_id: str) -> None:
        retire_threads.append(threading.get_ident())
        retired_ids.append(task_id)

    ctrl.scheduled_task_service = SimpleNamespace(
        settle_agent_runs_from_terminal_turn=_settle_from_turn,
        _retire_one_shot_job=_retire_one_shot,
    )
    inbox_publishes: list[str] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: events.append(name) if (payload or {}).get("session_id") == "ses_settle_cancel" else None,
    )
    orig_inbox_publish = manager._publish_terminal_inbox_update
    monkeypatch.setattr(
        manager,
        "_publish_terminal_inbox_update",
        lambda sid: (inbox_publishes.append(sid), orig_inbox_publish(sid)),
    )

    async def _exercise() -> int:
        loop_tid = threading.get_ident()
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_settle_cancel", priority="p1", content="run work"),
            context=_context("ses_settle_cancel", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_settle_cancel", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        await manager.schedule_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
        ctrl.set_agent_status("ses_settle_cancel", "running")

        with engine.begin() as conn:
            initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]
            conn.execute(
                agent_runs.insert().values(
                    id="run-settle-cancel",
                    run_type="agent_run",
                    status="running",
                    cancel_requested=0,
                    session_id="ses_settle_cancel",
                    delivery_id=initial["id"],
                    metadata_json="{}",
                    created_at="2026-08-01T00:00:00Z",
                    updated_at="2026-08-01T00:00:00Z",
                )
            )

        loop_writers._totals.clear()
        task = asyncio.create_task(
            manager._terminalize_durable_turn_async(
                turn_id,
                "canceled",
                settled_by=SETTLED_BY_STOPPED,
                evidence_kind="runner_release",
            )
        )
        await asyncio.to_thread(settle_entered.wait, 2.0)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done(), "Owned post-commit settlement must land despite caller cancellation"
        release_settle.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        return loop_tid, turn_id

    loop_tid, turn_id = asyncio.run(_exercise())
    assert loop_writers._totals == {}
    assert settle_threads and settle_threads[0] != loop_tid
    assert retire_threads == [loop_tid]
    assert retired_ids == ["one-shot-task-1"]
    assert "session.status" in events
    assert inbox_publishes == ["ses_settle_cancel"]
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"


def test_agent_initiated_holder_terminalizes_offloop_with_zero_loop_writes(
    isolated_terminal_census,
) -> None:
    """register_agent_initiated_turn's async _holder offloads terminalization off the controller
    loop both when on_terminal_delivery_complete runs and on direct holder fallback."""
    from core.message_context import resolve_turn_sink_key

    tmp_path, engine, _engine_b = isolated_terminal_census
    _seed_session(engine, "ses_ai_offloop", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = _make_manager(ctrl, backend="vibey")

    async def _exercise() -> str:
        ctx = _context("ses_ai_offloop", backend="vibey")
        assert manager.register_agent_initiated_turn(ctx) is True
        await asyncio.sleep(0)
        turn_id = str(ctx.platform_specific["turn_token"])
        holder = manager.in_flight["ses_ai_offloop"].task
        sink = manager.get_turn_sink(resolve_turn_sink_key(ctrl, ctx))
        assert sink is not None

        # Clear census after registration so we strictly measure terminalization.
        loop_writers._totals.clear()
        manager.on_terminal_result(
            ctx,
            is_error=False,
            terminal_evidence={"result_text": "agent-initiated-offloop", "settles_run": True},
        )
        sink["settled_by"] = SETTLED_BY_TERMINAL_RESULT
        sink["done_event"].set()
        await asyncio.wait_for(asyncio.gather(holder, return_exceptions=True), timeout=2.0)
        return turn_id

    turn_id = asyncio.run(_exercise())
    assert loop_writers._totals == {}, (
        f"Expected 0 loop SQLite writes during agent-initiated holder terminalization; got {loop_writers._totals}"
    )
    assert not manager._pending_terminals
    assert not manager._inflight_terminals
    with engine.connect() as conn:
        row = delivery_store.get_turn(conn, turn_id)
    assert row is not None and row["state"] == "terminal"
    assert row["terminal_evidence_kind"] == "agent_initiated_terminal"
    assert json.loads(row["terminal_evidence_json"])["result_text"] == "agent-initiated-offloop"
