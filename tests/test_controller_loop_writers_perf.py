"""Focused tests for Perf Round 2 PR-3: controller-loop SQLite writer offloading & cache tuning."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.controller import Controller
from core.runtime_work import RuntimeWorkSupervisor
from core.session_titles import backfill_agent_session_title, persist_and_publish_session_title
from core.session_turns import DeliveryRequest, SessionTurnManager
from core.services.agent_steering import SteerOutcome, result as steer_result
from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AGENT_RUNTIME_TURN_TOKEN, AgentRequest, BaseAgent
from modules.agents.service import AgentService
from modules.im import MessageContext
from storage import loop_writers, message_deliveries as delivery_store
from storage.agent_session_rows import create_agent_session_row
from storage.db import (
    SQLITE_CACHE_SIZE_PRAGMA,
    create_sqlite_engine,
    dispose_cached_sqlite_engines,
    get_cached_sqlite_engine,
)
from storage.importer import ensure_sqlite_state
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.sessions_service import SQLiteSessionsService
from storage.workbench_sessions_service import get_session


@pytest.fixture
def isolated_loop_census(monkeypatch, tmp_path: Path):
    """Prepare a clean isolated SQLite state DB and loop-writer census bound to the test loop thread."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    dispose_cached_sqlite_engines()
    ensure_sqlite_state()
    # Warm the pooled writable engine once before starting the census, matching
    # steady-state controller runtime after boot.
    warm_engine = get_cached_sqlite_engine()
    with warm_engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1").scalar_one()

    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()
    try:
        yield tmp_path, warm_engine
    finally:
        loop_writers.unbind_loop_thread()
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


def _minimal_controller(*, supervisor: RuntimeWorkSupervisor | None = None) -> Controller:
    ctrl = Controller.__new__(Controller)
    ctrl.runtime_work_supervisor = supervisor
    ctrl._agent_status_seq_lock = threading.Lock()
    ctrl._agent_status_seq = {}
    ctrl._pending_session_binds = {}
    return ctrl


def _context(session_id: str, *, backend: str = "vibey") -> MessageContext:
    return MessageContext(
        user_id="U_perf",
        channel_id=session_id,
        platform="avibe",
        platform_specific={
            "agent_session_id": session_id,
            "agent_session_target": {
                "id": session_id,
                "agent_backend": backend,
                "session_anchor": f"anchor-{session_id}",
            },
        },
    )


def _site_names() -> set[str]:
    return {
        frames[0][2]
        for frames in loop_writers._totals
        if frames
    }


def test_sqlite_cache_size_pragma_on_writable_and_readonly_connections(isolated_loop_census) -> None:
    """PRAGMA cache_size = -4096 applies to rw and ro engines without loop-writer accounting."""
    _tmp_path, rw_engine = isolated_loop_census
    loop_writers._totals.clear()

    with rw_engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA cache_size").scalar_one() == SQLITE_CACHE_SIZE_PRAGMA == -4096

    ro_engine = create_sqlite_engine(read_only=True)
    try:
        with ro_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA cache_size").scalar_one() == -4096
    finally:
        ro_engine.dispose()

    assert loop_writers._totals == {}


def test_set_agent_status_uses_cached_engine_and_async_offload_preserves_latest_order(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """set_agent_status reuses the cached engine; async offload writes off-loop and latest status wins."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_status_order", workdir=str(tmp_path))

    # Sync set_agent_status must not create/dispose fresh engines outside migration lock.
    def _forbid_fresh_engine(*_args, **_kwargs):
        raise AssertionError("set_agent_status must reuse get_cached_sqlite_engine")

    monkeypatch.setattr("storage.db.create_sqlite_engine", _forbid_fresh_engine)
    ctrl = _minimal_controller()
    ctrl.set_agent_status("ses_status_order", "running")
    with engine.connect() as conn:
        assert get_session(conn, "ses_status_order")["agent_status"] == "running"

    # Now verify async off-loop path records 0 loop writes and preserves latest-status-wins order.
    loop_writers._totals.clear()
    first_entered = threading.Event()
    release_first = threading.Event()
    real_write = ctrl._write_agent_status
    write_order: list[str] = []

    def _gated_write(session_id: str, status: str, *, expected_seq: int | None = None) -> None:
        if status == "running":
            first_entered.set()
            assert release_first.wait(timeout=2.0)
        write_order.append(status)
        real_write(session_id, status, expected_seq=expected_seq)

    monkeypatch.setattr(ctrl, "_write_agent_status", _gated_write)

    async def _exercise() -> None:
        # Reset to idle first so both writes would otherwise mutate.
        await ctrl.set_agent_status_async("ses_status_order", "idle")
        write_order.clear()
        t_running = asyncio.create_task(ctrl.set_agent_status_async("ses_status_order", "running"))
        await asyncio.to_thread(first_entered.wait, 2.0)
        t_idle = asyncio.create_task(ctrl.set_agent_status_async("ses_status_order", "idle"))
        await asyncio.sleep(0.02)
        release_first.set()
        await asyncio.gather(t_running, t_idle)

    asyncio.run(_exercise())

    with engine.connect() as conn:
        assert get_session(conn, "ses_status_order")["agent_status"] == "idle"
    assert loop_writers._totals == {}
    assert write_order[-1] == "idle"


def test_session_titles_use_cached_engine_and_backfill_offloads_non_cli_backends(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """Both persist/backfill reuse cached engines and _maybe_backfill_session_title offloads non-CLI backends."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_title_vibey", backend="vibey", workdir=str(tmp_path))
    _seed_session(engine, "ses_title_direct", backend="vibey", workdir=str(tmp_path))

    def _forbid_fresh_engine(*_args, **_kwargs):
        raise AssertionError("session_titles must reuse get_cached_sqlite_engine outside migration lock")

    monkeypatch.setattr("core.session_titles.create_sqlite_engine", _forbid_fresh_engine)

    class _DummyVibeyAgent(BaseAgent):
        name = "vibey"

        async def handle_message(self, request: AgentRequest) -> None:
            return None

    ctrl = _minimal_controller()
    ctrl.config = SimpleNamespace()
    ctrl.im_client = SimpleNamespace()
    ctrl.settings_manager = SimpleNamespace(sessions=None)
    agent = _DummyVibeyAgent(ctrl)
    request = AgentRequest(
        context=_context("ses_title_vibey", backend="vibey"),
        message="Fix SQLite",
        user_message="Fix SQLite",
        working_path=str(tmp_path),
        base_session_id="ses_title_vibey",
        composite_session_id=f"ses_title_vibey:{tmp_path}",
        session_key="avibe::scope-perf",
    )

    loop_writers._totals.clear()

    async def _run() -> None:
        before = set(asyncio.all_tasks())
        agent._maybe_backfill_session_title(request, "vibey-native-1")
        created = [t for t in asyncio.all_tasks() if t not in before]
        assert created
        await asyncio.gather(*created)

    asyncio.run(_run())

    assert loop_writers._totals == {}
    with engine.connect() as conn:
        assert get_session(conn, "ses_title_vibey")["title"] == "Fix SQLite"

    # Also verify migration-lock safety: under sqlite_migration_lock, session_titles uses private engine.
    monkeypatch.undo()
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    db_path = tmp_path / "state" / "vibe.sqlite"
    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        updated = persist_and_publish_session_title(
            agent_session_id="ses_title_direct",
            backend="vibey",
            native_session_id="vibey-native-2",
            title="Migrated Title",
            db_path=db_path,
        )
        assert updated is not None and updated["title"] == "Migrated Title"
    assert backfill_agent_session_title(
        agent_session_id="ses_title_direct",
        backend="vibey",
        native_session_id="vibey-native-2",
        working_path=str(tmp_path),
        fallback_first_user_message="Ignored",
    ) is None


def test_bind_agent_session_by_id_offloads_with_strict_per_session_fifo_order(
    isolated_loop_census,
) -> None:
    """Reserved-session binds run off-loop with 0 loop writes and strict per-session FIFO ordering."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_bind_1", backend="vibey", workdir=str(tmp_path))
    service = SQLiteSessionsService(tmp_path / "state" / "vibe.sqlite")
    try:
        ctrl = _minimal_controller()
        ctrl.config = SimpleNamespace()
        ctrl.im_client = SimpleNamespace()
        ctrl.settings_manager = SimpleNamespace(sessions=service)

        class _BindAgent(BaseAgent):
            name = "vibey"

            async def handle_message(self, request: AgentRequest) -> None:
                return None

        agent = _BindAgent(ctrl)
        agent.sessions = SimpleNamespace(
            bind_agent_session_by_id=lambda sid, native, **kw: service.bind_agent_session_by_id(
                session_id=sid,
                native_session_id=native,
                **kw,
            )
        )

        # Verify 0 loop writes on real SQLite bind_agent_session_by_id.
        loop_writers._totals.clear()
        ctx = _context("ses_bind_1", backend="vibey")

        async def _run_real_bind() -> None:
            ret = agent._bind_reserved_workbench_session(
                ctx,
                "native-offloop-1",
                working_path=str(tmp_path),
                vibe_agent_backend="vibey",
            )
            assert ret == "ses_bind_1"
            assert ctx.platform_specific["agent_session_id"] == "ses_bind_1"
            await ctrl.flush_session_bind("ses_bind_1")

        asyncio.run(_run_real_bind())
        assert loop_writers._totals == {}
        with engine.connect() as conn:
            assert get_session(conn, "ses_bind_1")["native_session_id"] == "native-offloop-1"

        # Verify strict per-session FIFO ordering when two binds overlap.
        first_started = threading.Event()
        release_first = threading.Event()
        order: list[str] = []

        def _op1() -> None:
            order.append("op1-start")
            first_started.set()
            assert release_first.wait(timeout=2.0)
            order.append("op1-end")

        def _op2() -> None:
            order.append("op2-start")
            order.append("op2-end")

        async def _run_ordered() -> None:
            ctrl.schedule_session_bind("ses_bind_1", _op1)
            await asyncio.to_thread(first_started.wait, 2.0)
            ctrl.schedule_session_bind("ses_bind_1", _op2)
            await asyncio.sleep(0.02)
            assert order == ["op1-start"]
            release_first.set()
            await ctrl.flush_session_bind("ses_bind_1")

        asyncio.run(_run_ordered())
        assert order == ["op1-start", "op1-end", "op2-start", "op2-end"]
    finally:
        service.close()


def test_session_turn_manager_hot_writers_record_zero_loop_writes(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """Full P1 start + validate_start + _run status + on_native_start + P1 steer + _finish_steer + P3 queue
    records ZERO controller-loop SQLite writes for every offloaded hot site."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_hot_loop", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager
    agent_service = AgentService(ctrl)
    ctrl.agent_service = agent_service

    # Stub _run's inner dispatch so the turn stays open until we release it.
    import core.session_turns as session_turns_module
    from core.services.dispatch import TurnDispatchOutcome

    dispatch_entered = asyncio.Event()
    release_dispatch = asyncio.Event()
    dispatched_contexts: list[MessageContext] = []

    async def _fake_dispatch(controller_arg, context, text, **kwargs):
        dispatched_contexts.append(context)
        dispatch_entered.set()
        await release_dispatch.wait()
        return TurnDispatchOutcome(error=None, settled_by="terminal_result")

    monkeypatch.setattr(session_turns_module, "dispatch_turn_with_outcome", _fake_dispatch)

    # Stub active steer identity + steer execution for the active Turn.
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")

    async def _accept_steer(_backend, _req):
        return steer_result(SteerOutcome.ACCEPTED, reason="steered")

    monkeypatch.setattr(manager, "_attempt_steer", _accept_steer)

    loop_writers._totals.clear()

    async def _exercise() -> None:
        # 1. P1 admission -> _start_persisted_turn -> validate_start -> _run -> set_agent_status_async
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_hot_loop", priority="p1", content="first turn"),
            context=_context("ses_hot_loop", backend="vibey"),
        )
        assert admitted.turn_id
        turn_id = admitted.turn_id
        await asyncio.wait_for(dispatch_entered.wait(), timeout=2.0)

        # 2. AgentService.mark_runtime_turn_started -> SessionTurnManager.schedule_native_start
        turn_ctx = dispatched_contexts[0]
        turn_ctx.platform_specific[AGENT_RUNTIME_TURN_KEY] = "rt-key-hot"
        turn_ctx.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = "rt-tok-hot"
        gate = agent_service._get_turn_gate("rt-key-hot")
        gate.token = "rt-tok-hot"
        gate.backend = "vibey"
        gate.context = turn_ctx
        agent_service.mark_runtime_turn_started(turn_ctx)
        await manager._join_pending_native_start(turn_id)

        with engine.connect() as conn:
            active = delivery_store.get_turn(conn, turn_id)
            assert active is not None and active["state"] == "active"

        # 3. P1 steer onto active turn -> _admit_p1 -> _dispatch_steer_batch -> _finish_steer
        steered = await manager.deliver(
            DeliveryRequest(session_id="ses_hot_loop", priority="p1", content="steer now"),
            context=_context("ses_hot_loop", backend="vibey"),
        )
        assert steered.state == "accepted"

        # 4. P3 queue behind active turn -> _admit_p3
        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_hot_loop", priority="p3", content="queued next"),
            context=_context("ses_hot_loop", backend="vibey"),
        )
        assert queued.state == "queued"

        # Cleanly end the running task without running terminalization inside this census check.
        offloaded_sites_before_end = set(_site_names())
        assert offloaded_sites_before_end == set(), (
            f"Unexpected controller-loop SQLite writes on offloaded hot paths: {loop_writers._totals}"
        )

        # Cancel and clean up the fake runner task.
        in_flight = manager.in_flight.get("ses_hot_loop")
        release_dispatch.set()
        if in_flight is not None:
            await asyncio.wait_for(in_flight.task, timeout=2.0)

    asyncio.run(_exercise())


def test_schedule_native_start_enforces_happens_before_with_fast_terminal_and_steer(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """A fast terminal result or P1 steer arriving while on_native_start is in flight must wait for
    native start to commit before terminalizing or steering (no start_acceptance_unproven or deadlock)."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_hb_term", backend="vibey", workdir=str(tmp_path))
    _seed_session(engine, "ses_hb_steer", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager
    agent_service = AgentService(ctrl)
    ctrl.agent_service = agent_service

    # Avoid spawning real backend dispatches.
    async def _noop_run(session_id, context, text, **kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")

    real_commit = manager._commit_native_start_db
    entered = threading.Event()
    release = threading.Event()

    def _paused_commit(**kwargs):
        entered.set()
        assert release.wait(timeout=2.0)
        return real_commit(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", _paused_commit)

    async def _exercise_fast_terminal() -> None:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_hb_term", priority="p1", content="fast turn"),
            context=_context("ses_hb_term", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_hb_term", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        ctx.platform_specific[AGENT_RUNTIME_TURN_KEY] = "rt-key-term"
        ctx.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = "rt-tok-term"
        gate = agent_service._get_turn_gate("rt-key-term")
        gate.token = "rt-tok-term"
        gate.backend = "vibey"
        gate.context = ctx

        agent_service.mark_runtime_turn_started(ctx)
        await asyncio.to_thread(entered.wait, 2.0)

        # Terminal result lands BEFORE on_native_start's off-loop DB commit finishes!
        manager._finish_durable_terminal_result(
            "ses_hb_term",
            turn_id,
            is_error=False,
            settled_by="terminal_result",
        )
        assert turn_id in manager._pending_terminals
        release.set()
        result = await asyncio.wait_for(manager._join_terminal_cleanup(turn_id), timeout=2.0)
        assert result.get("changed") is True
        with engine.connect() as conn:
            row = delivery_store.get_turn(conn, turn_id)
            assert row is not None
            assert row["state"] == "terminal"
            assert row["terminal_outcome"] == "completed"
            assert row["start_receipt_outcome"] == "accepted"

    asyncio.run(_exercise_fast_terminal())

    # Now test P1 steer arriving while on_native_start is in flight.
    entered.clear()
    release.clear()

    async def _accept_steer(_backend, _req):
        return steer_result(SteerOutcome.ACCEPTED, reason="ok")

    monkeypatch.setattr(manager, "_attempt_steer", _accept_steer)

    async def _exercise_steer_join() -> None:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_hb_steer", priority="p1", content="base turn"),
            context=_context("ses_hb_steer", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_hb_steer", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        ctx.platform_specific[AGENT_RUNTIME_TURN_KEY] = "rt-key-steer"
        ctx.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = "rt-tok-steer"
        gate = agent_service._get_turn_gate("rt-key-steer")
        gate.token = "rt-tok-steer"
        gate.backend = "vibey"
        gate.context = ctx

        agent_service.mark_runtime_turn_started(ctx)
        await asyncio.to_thread(entered.wait, 2.0)

        steer_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_hb_steer", priority="p1", content="mid-start steer"),
                context=_context("ses_hb_steer", backend="vibey"),
            )
        )
        await asyncio.sleep(0.02)
        assert not steer_task.done()
        release.set()
        steer_res = await asyncio.wait_for(steer_task, timeout=2.0)
        assert steer_res.state == "accepted"
        assert steer_res.turn_id == turn_id

    asyncio.run(_exercise_steer_join())


@pytest.mark.parametrize("busy, meanwhile, tries_made, recorded", [
    (3, None, 4, True), (4, None, 4, False), (1, "p0", 2, True), (1, "p3", 2, True), (9, "p3", 2, False)])
def test_a_busy_database_does_not_cost_a_turn_the_record_of_its_start(isolated_loop_census, monkeypatch, busy, meanwhile, tries_made, recorded):
    """Until it is on record, no other program than Vibey may speak in that Turn, and what it writes instead reaches nobody.
    ``meanwhile``: a Stop, or his next words. They wait for no pause: it is written once more at once, and not again."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_busy", backend="codex", workdir=str(tmp_path))
    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="codex"))
    ctrl.session_turns = manager

    async def _noop_run(session_id, context, text, **kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)
    monkeypatch.setattr(manager, "NATIVE_START_RECORD_RETRY_DELAYS", (600.0,) * 3 if meanwhile else (0.01,) * 3)
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")
    real, tries = manager._commit_native_start_db, []

    def _busy(**kwargs):
        tries.append(1)
        if len(tries) <= busy:
            raise OperationalError("BEGIN IMMEDIATE", (), sqlite3.OperationalError("database is locked"))
        return real(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", _busy)

    async def _exercise() -> str:
        admitted = await manager.deliver(DeliveryRequest(session_id="ses_busy", priority="p1", content="Hello"), context=_context("ses_busy", backend="codex"))
        context = _context("ses_busy", backend="codex")
        context.platform_specific["turn_token"] = str(admitted.turn_id)
        start = manager.schedule_native_start(context, backend="codex", runtime_key="key", runtime_turn_id="runtime")
        if meanwhile:
            while not tries:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)  # It pauses.
            await asyncio.wait_for(manager.deliver(DeliveryRequest(session_id="ses_busy", priority=meanwhile, content=None if meanwhile == "p0" else "And?"),
                                                   context=_context("ses_busy", backend="codex")), 30)
        await start
        return str(admitted.turn_id)

    turn_id = asyncio.run(_exercise())
    with engine.connect() as conn:
        assert (delivery_store.get_turn(conn, turn_id)["start_receipt_outcome"] == "accepted") is recorded
    assert len(tries) == tries_made



def test_concurrent_same_session_p3_admissions_preserve_fifo_without_deadlock(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """Concurrent P3 admissions on the same session serialize cleanly and do not deadlock with start."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_fifo_lock", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager

    started_texts: list[str] = []

    async def _capture_run(session_id, context, text, **kwargs):
        started_texts.append(text)
        # Re-enter deliver() concurrently while starting would have deadlocked if
        # _session_delivery_lock were still held across _start_persisted_turn.
        return None

    monkeypatch.setattr(manager, "_run", _capture_run)

    real_insert = manager._insert_delivery
    first_inserted = threading.Event()
    release_first = threading.Event()

    def _gated_insert(conn, request, *, priority, state):
        row = real_insert(conn, request, priority=priority, state=state)
        if request.content == "first-msg":
            first_inserted.set()
            assert release_first.wait(timeout=2.0)
        return row

    monkeypatch.setattr(manager, "_insert_delivery", _gated_insert)

    async def _exercise() -> None:
        t1 = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fifo_lock", priority="p3", content="first-msg"),
                context=_context("ses_fifo_lock", backend="vibey"),
            )
        )
        await asyncio.to_thread(first_inserted.wait, 2.0)
        t2 = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fifo_lock", priority="p3", content="second-msg"),
                context=_context("ses_fifo_lock", backend="vibey"),
            )
        )
        await asyncio.sleep(0.02)
        assert not t2.done()
        release_first.set()
        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
        assert r1.state == "claimed"
        assert r2.state == "queued"
        assert started_texts == ["first-msg"]

    asyncio.run(_exercise())


def test_recover_and_shutdown_join_pending_native_starts(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """recover_durable_delivery_state and release_for_service_shutdown join in-flight schedule_native_start."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_rec_ns", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager
    agent_service = AgentService(ctrl)
    ctrl.agent_service = agent_service

    async def _noop_run(session_id, context, text, **kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")

    real_commit = manager._commit_native_start_db
    entered = threading.Event()
    release = threading.Event()

    def _paused_commit(**kwargs):
        entered.set()
        assert release.wait(timeout=2.0)
        return real_commit(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", _paused_commit)

    async def _exercise() -> None:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_rec_ns", priority="p1", content="recover me"),
            context=_context("ses_rec_ns", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_rec_ns", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id
        ctx.platform_specific[AGENT_RUNTIME_TURN_KEY] = "rt-rec"
        ctx.platform_specific[AGENT_RUNTIME_TURN_TOKEN] = "tok-rec"
        gate = agent_service._get_turn_gate("rt-rec")
        gate.token = "tok-rec"
        gate.backend = "vibey"
        gate.context = ctx

        agent_service.mark_runtime_turn_started(ctx)
        await asyncio.to_thread(entered.wait, 2.0)

        rec_task = asyncio.create_task(manager.recover_durable_delivery_state(session_id="ses_rec_ns"))
        shutdown_task = asyncio.create_task(manager.release_for_service_shutdown())
        await asyncio.sleep(0.02)
        assert not rec_task.done()
        assert not shutdown_task.done()

        release.set()
        await asyncio.wait_for(asyncio.gather(rec_task, shutdown_task), timeout=2.0)
        with engine.connect() as conn:
            row = delivery_store.get_turn(conn, turn_id)
            assert row is not None
            assert row["runtime_key"] == "rt-rec"
            assert row["runtime_turn_id"] == "tok-rec"
            assert row["start_receipt_outcome"] == "accepted"

    asyncio.run(_exercise())


def test_run_aborts_launch_if_turn_terminalized_during_status_write(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """If Stop terminalizes a Turn while _run awaits set_agent_status_async('running'),
    _run must revalidate and abort without launching _runner or dispatching."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_run_abort", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager

    import core.session_turns as session_turns_module

    dispatched: list[str] = []

    async def _forbid_dispatch(*_args, **_kwargs):
        dispatched.append("dispatched")
        raise AssertionError("stopped Turn must never reach dispatch")

    monkeypatch.setattr(session_turns_module, "dispatch_turn_with_outcome", _forbid_dispatch)

    status_entered = threading.Event()
    release_status = threading.Event()
    real_write = ctrl._write_agent_status
    paused_once = False

    def _paused_running_write(session_id: str, status: str, *, expected_seq: int | None = None) -> None:
        nonlocal paused_once
        if status == "running" and not paused_once:
            paused_once = True
            status_entered.set()
            assert release_status.wait(timeout=2.0)
        real_write(session_id, status, expected_seq=expected_seq)

    monkeypatch.setattr(ctrl, "_write_agent_status", _paused_running_write)

    async def _exercise() -> None:
        deliver_task = asyncio.create_task(
            manager.deliver(
                # Use Harness work here: an unwritten person input is supposed
                # to launch again under a new Turn (MESSAGE-DELIVERY-022).
                DeliveryRequest(session_id="ses_run_abort", priority="p1", content="stop before launch", source="harness"),
                context=_context("ses_run_abort", backend="vibey"),
            )
        )
        await asyncio.to_thread(status_entered.wait, 2.0)
        assert "ses_run_abort" not in manager.in_flight

        cancel_res = await manager.cancel("ses_run_abort")
        assert cancel_res.get("ok") is True

        release_status.set()
        await asyncio.wait_for(deliver_task, timeout=2.0)
        await asyncio.sleep(0.02)

        assert dispatched == []
        assert "ses_run_abort" not in manager.in_flight
        with engine.connect() as conn:
            assert get_session(conn, "ses_run_abort")["agent_status"] == "idle"
            assert delivery_store.active_turn(conn, "ses_run_abort") is None

    asyncio.run(_exercise())


def test_admit_p3_compensates_if_backend_drain_engages_during_off_loop_write(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """If begin_backend_drain engages while _admit_p3 is writing off-loop, the claimed Turn is compensated."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_drain_race", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager

    started: list[str] = []

    async def _capture_run(session_id, context, text, **kwargs):
        started.append(text)

    monkeypatch.setattr(manager, "_run", _capture_run)

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise() -> None:
        task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_drain_race", priority="p3", content="drain race"),
                context=_context("ses_drain_race", backend="vibey"),
            )
        )
        await asyncio.to_thread(entered.wait, 2.0)
        manager._draining_backends.add("vibey")
        release.set()

        res = await asyncio.wait_for(task, timeout=2.0)
        assert res.state == "queued"
        assert started == []
        assert "ses_drain_race" in manager._deferred_restart_sessions.get("vibey", set())
        with engine.connect() as conn:
            assert delivery_store.active_turn(conn, "ses_drain_race") is None

    asyncio.run(_exercise())


def test_sync_set_agent_status_cannot_be_overwritten_by_stale_inflight_async_write(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """A newer sync set_agent_status('idle') cannot be overwritten by a stale in-flight async 'running' write,
    and per-session sequence bookkeeping prunes cleanly when idle."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_sync_async_race", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    entered = threading.Event()
    release = threading.Event()

    import storage.agent_session_rows as asr

    real_reserve = asr.reserve_write_lock
    paused_once = False

    def _paused_reserve(conn) -> None:
        nonlocal paused_once
        if threading.current_thread() is not threading.main_thread() and not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=2.0)
        real_reserve(conn)

    monkeypatch.setattr(asr, "reserve_write_lock", _paused_reserve)

    async def _exercise() -> None:
        async_task = asyncio.create_task(ctrl.set_agent_status_async("ses_sync_async_race", "running"))
        await asyncio.to_thread(entered.wait, 2.0)

        # Sync write supersedes the in-flight async write while the async worker waits before lock.
        ctrl.set_agent_status("ses_sync_async_race", "idle")
        release.set()
        await asyncio.wait_for(async_task, timeout=2.0)

    asyncio.run(_exercise())

    with engine.connect() as conn:
        assert get_session(conn, "ses_sync_async_race")["agent_status"] == "idle"
    assert ctrl._agent_status_seq == {}
    assert ctrl._agent_status_inflight == {}


def test_deferred_terminalize_preserves_guard_args_and_cancelled_native_start_cleans_up(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """Deferring _terminalize_durable_turn behind pending_start preserves expected_start_attempt_id,
    and cancelling a scheduled native start before it runs removes its _pending_native_starts entry."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_guard_args", backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend="vibey"))
    ctrl.session_turns = manager

    async def _noop_run(session_id, context, text, **kwargs):
        return None

    monkeypatch.setattr(manager, "_run", _noop_run)
    manager._active_identity = lambda _backend, _sid, tid: (tid, f"native-{tid}")

    real_commit = manager._commit_native_start_db
    entered = threading.Event()
    release = threading.Event()

    def _paused_commit(**kwargs):
        entered.set()
        assert release.wait(timeout=2.0)
        return real_commit(**kwargs)

    monkeypatch.setattr(manager, "_commit_native_start_db", _paused_commit)

    async def _exercise() -> None:
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_guard_args", priority="p1", content="guarded"),
            context=_context("ses_guard_args", backend="vibey"),
        )
        turn_id = str(admitted.turn_id)
        ctx = _context("ses_guard_args", backend="vibey")
        ctx.platform_specific["turn_token"] = turn_id

        # 1. Cancel a scheduled native start BEFORE its coroutine even starts executing.
        cancelled_task = manager.schedule_native_start(
            ctx, backend="vibey", runtime_key="rt-cancel", runtime_turn_id="tok-cancel"
        )
        assert cancelled_task is not None
        assert turn_id in manager._pending_native_starts
        cancelled_task.cancel()
        await asyncio.gather(cancelled_task, return_exceptions=True)
        assert turn_id not in manager._pending_native_starts

        # 2. Schedule real native start, defer a mismatched-attempt terminalization behind it.
        task = manager.schedule_native_start(
            ctx, backend="vibey", runtime_key="rt-real", runtime_turn_id="tok-real"
        )
        assert task is not None
        await asyncio.to_thread(entered.wait, 2.0)
        deferred = manager._terminalize_durable_turn(
            turn_id,
            "not_written",
            settled_by="pre_write_failure",
            evidence_kind="guard_test",
            expected_start_attempt_id="wrong-attempt-id",
        )
        assert deferred.get("contended") is True
        release.set()
        final = await asyncio.wait_for(manager._join_terminal_cleanup(turn_id), timeout=2.0)
        assert final.get("changed") is False
        with engine.connect() as conn:
            row = delivery_store.get_turn(conn, turn_id)
            assert row is not None and row["state"] == "active"

    asyncio.run(_exercise())


def test_schedule_session_bind_survives_cancelled_predecessor_and_drains(
    isolated_loop_census,
) -> None:
    """Cancelling an earlier queued session bind does not cancel the chained successor bind."""
    ctrl = _minimal_controller()
    first_started = threading.Event()
    release_first = threading.Event()
    second_ran = threading.Event()

    def _op1() -> None:
        first_started.set()
        release_first.wait(timeout=2.0)

    def _op2() -> None:
        second_ran.set()

    async def _exercise() -> None:
        t1 = ctrl.schedule_session_bind("ses_bind_cancel", _op1)
        assert t1 is not None
        await asyncio.to_thread(first_started.wait, 2.0)
        t2 = ctrl.schedule_session_bind("ses_bind_cancel", _op2)
        assert t2 is not None
        t1.cancel()
        release_first.set()
        await asyncio.wait_for(ctrl.drain_pending_session_binds(), timeout=2.0)
        assert second_ran.is_set()
        assert ctrl._pending_session_binds == {}

    asyncio.run(_exercise())


def test_title_backfill_preloads_imports_skips_cli_providers_for_vibey_and_pins_db_path(
    isolated_loop_census,
    monkeypatch,
) -> None:
    """Off-loop title backfill skips native CLI provider loading for vibey, snapshots db_path
    at schedule time so later AVIBE_HOME changes cannot redirect it, and avoids creating missing DBs."""
    import sys

    from core.session_titles import preload_backfill_imports
    from modules.agents.native_sessions.providers import DEFAULT_PROVIDER_SPECS
    from modules.agents.native_sessions.service import AgentNativeSessionService

    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_title_pin", backend="vibey", workdir=str(tmp_path))

    missing_db = tmp_path / "never-created.sqlite"
    assert (
        backfill_agent_session_title(
            agent_session_id="ses_title_pin",
            backend="vibey",
            native_session_id="vibey-native-missing",
            working_path=str(tmp_path),
            fallback_first_user_message="Should not create file",
            db_path=missing_db,
        )
        is None
    )
    assert not missing_db.exists()

    def _forbid_native_providers(self):
        raise AssertionError("non-CLI backend must not load native CLI session providers")

    monkeypatch.setattr(AgentNativeSessionService, "get_title", _forbid_native_providers)

    class _VibeyBackfillAgent(BaseAgent):
        name = "vibey"

        async def handle_message(self, request: AgentRequest) -> None:
            return None

    other_home = tmp_path / "other-home"
    other_home.mkdir()
    ctrl = SimpleNamespace(
        config=SimpleNamespace(),
        im_client=SimpleNamespace(),
        settings_manager=SimpleNamespace(sessions=None),
        runtime_work_supervisor=None,
    )
    agent = _VibeyBackfillAgent(ctrl)
    request = AgentRequest(
        context=_context("ses_title_pin", backend="vibey"),
        message="Pin title",
        user_message="Pin title",
        working_path=str(tmp_path),
        base_session_id="ses_title_pin",
        composite_session_id=f"ses_title_pin:{tmp_path}",
        session_key="avibe::scope_perf",
    )

    async def _exercise() -> None:
        agent._maybe_backfill_session_title(request, "vibey-native-pin")
        # Mutate AVIBE_HOME immediately after scheduling (simulating test teardown).
        monkeypatch.setenv("AVIBE_HOME", str(other_home))
        pending = list(getattr(agent, "_title_backfill_tasks", ()))
        assert len(pending) == 1
        await asyncio.wait_for(asyncio.gather(*pending), timeout=2.0)

    asyncio.run(_exercise())

    with engine.connect() as conn:
        assert get_session(conn, "ses_title_pin")["title"] == "Pin title"
    assert not (other_home / "state" / "vibe.sqlite").exists()

    # Preloading for a CLI backend warms provider modules on the caller thread.
    preload_backfill_imports("claude")
    for spec in DEFAULT_PROVIDER_SPECS:
        assert spec.module_path in sys.modules


def test_codex_reserved_session_bind_stays_synchronous_for_immediate_runtime_marker(
    isolated_loop_census,
) -> None:
    """Codex requires native_session_id to be committed synchronously before
    set_agent_session_runtime_marker() runs on the very next line."""
    tmp_path, engine = isolated_loop_census
    _seed_session(engine, "ses_codex_sync_bind", backend="codex", workdir=str(tmp_path))

    from config import paths as config_paths
    from storage.sessions_service import SQLiteSessionsService

    store = SQLiteSessionsService(config_paths.get_sqlite_state_path())
    scheduled_calls: list[str] = []

    class _RecordingController(Controller):
        def schedule_session_bind(self, session_id: str, bind_fn):  # type: ignore[override]
            scheduled_calls.append(session_id)
            return super().schedule_session_bind(session_id, bind_fn)

    ctrl = _RecordingController.__new__(_RecordingController)
    ctrl.config = SimpleNamespace()
    ctrl.im_client = SimpleNamespace()
    ctrl.settings_manager = SimpleNamespace(
        sessions=SimpleNamespace(
            bind_agent_session_by_id=lambda sid, nid, **kw: store.bind_agent_session_by_id(
                session_id=sid, native_session_id=nid, **kw
            )
        )
    )
    ctrl.runtime_work_supervisor = None

    class _CodexBindAgent(BaseAgent):
        name = "codex"

        async def handle_message(self, request: AgentRequest) -> None:
            return None

    agent = _CodexBindAgent(ctrl)
    ctx = _context("ses_codex_sync_bind", backend="codex")

    async def _exercise() -> None:
        bound = agent._bind_reserved_workbench_session(ctx, "thread-sync-1", working_path=str(tmp_path))
        assert bound == "ses_codex_sync_bind"
        assert scheduled_calls == []
        # Immediate synchronous marker write must succeed without awaiting any scheduled task.
        persisted = store.set_agent_session_runtime_marker(
            "ses_codex_sync_bind",
            backend="codex",
            native_session_id="thread-sync-1",
            key="codex_prompt_strategy",
            value={"thread_id": "thread-sync-1", "strategy": "fallback"},
        )
        assert persisted is True

    asyncio.run(_exercise())


def test_agent_service_error_path_cancellation_during_bind_flush_releases_runtime_gate() -> None:
    """Cancelling AgentService.handle_message while flushing a pending session bind
    inside the error handler must still execute release_runtime_turn()."""
    from modules.agents.service import AgentService

    flush_entered = asyncio.Event()
    flush_release = asyncio.Event()
    released_keys: list[str] = []

    class _SlowFlushController(Controller):
        async def flush_session_bind(self, session_id: str) -> None:  # type: ignore[override]
            flush_entered.set()
            await flush_release.wait()

    ctrl = _SlowFlushController.__new__(_SlowFlushController)
    ctrl.config = SimpleNamespace()
    ctrl.im_client = SimpleNamespace()
    ctrl.settings_manager = SimpleNamespace(sessions=None)
    ctrl.session_turns = None
    ctrl.backend_restart_coordinator = None
    ctrl.emit_agent_message = None

    class _FailingAgent(BaseAgent):
        name = "vibey"

        async def handle_message(self, request: AgentRequest) -> None:
            raise RuntimeError("boom")

    service = AgentService(ctrl)
    service.agents["vibey"] = _FailingAgent(ctrl)
    service.default_agent = "vibey"

    real_release = service.release_runtime_turn

    def _track_release(context) -> None:
        released_keys.append(str((context.platform_specific or {}).get("agent_runtime_turn_key") or ""))
        real_release(context)

    service.release_runtime_turn = _track_release  # type: ignore[method-assign]

    req = AgentRequest(
        context=_context("ses_err_cancel_flush", backend="vibey"),
        message="hello",
        user_message="hello",
        working_path="/tmp",
        base_session_id="ses_err_cancel_flush",
        composite_session_id="ses_err_cancel_flush:/tmp",
        session_key="avibe::scope_perf",
    )

    async def _exercise() -> None:
        task = asyncio.create_task(service.handle_message("vibey", req))
        await asyncio.wait_for(flush_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert released_keys and released_keys[0]
        gate = service._turn_gates[released_keys[0]]
        assert not gate.lock.locked()
        assert gate.token == ""

    asyncio.run(_exercise())
