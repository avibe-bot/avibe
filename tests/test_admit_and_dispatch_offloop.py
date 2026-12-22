"""Focused tests for offloading _admit_p1, _admit_p3, _promote_fifo_head, and _dispatch_async SQLite writes."""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from core import internal_server
from core.controller import Controller
from core.runtime_activation import RuntimeActivationRegistry, RuntimeActivationResolution
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SessionTurnManager
from modules.agents.service import AgentService
from modules.agents.vibey.agent import VibeyAgent
from modules.im import MessageContext
from storage import loop_writers, message_deliveries as delivery_store, workbench_sessions_service
from storage.agent_session_rows import create_agent_session_row, reserve_write_lock
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.settings_service import upsert_scope


@pytest.fixture
def isolated_admit_census(monkeypatch, tmp_path: Path):
    """Prepare an isolated SQLite DB and bind loop_writers census to the test asyncio loop thread."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    dispose_cached_sqlite_engines()
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1").scalar_one()

    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()
    try:
        yield tmp_path, engine
    finally:
        loop_writers.unbind_loop_thread()
        dispose_cached_sqlite_engines()


def _seed_session(
    engine,
    session_id: str,
    *,
    backend: str = "codex",
    workdir: str = "/tmp",
    scope_id: str | None = None,
) -> None:
    with engine.begin() as conn:
        create_agent_session_row(
            conn,
            session_id=session_id,
            scope_id=scope_id,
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


def _context(session_id: str, *, backend: str = "codex") -> MessageContext:
    return MessageContext(
        user_id="U_admit_perf",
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


def _make_manager(
    ctrl: Controller,
    *,
    backend: str = "codex",
    with_activation: bool = False,
) -> tuple[SessionTurnManager, RuntimeActivationRegistry | None, object | None]:
    manager = SessionTurnManager(ctrl, build_context=lambda sid: _context(sid, backend=backend))
    ctrl.session_turns = manager
    registry: RuntimeActivationRegistry | None = None
    identity = None
    if with_activation:
        registry = RuntimeActivationRegistry()
        registry.bind_loop_thread()
        identity = registry.attach(backend, f"resource-{backend}")
        ctrl.runtime_activation = registry
    agent_service = AgentService(ctrl, activation_registry=registry)
    if with_activation:
        agent_service.runtime_activation_identity_for_session_binding = (
            lambda *_args, **_kwargs: RuntimeActivationResolution(
                authoritative=True,
                identity=identity,
            )
        )
    ctrl.agent_service = agent_service
    ctrl.register_turn_sink = manager.register_turn_sink
    ctrl.get_turn_sink = manager.get_turn_sink
    ctrl.pop_turn_sink = manager.pop_turn_sink
    return manager, registry, identity


def _reserve_delivery(
    engine,
    *,
    session_id: str,
    scope_id: str | None,
    text: str,
    priority: str = "p1",
    state: str = "reserved",
    native_message_id: str | None = None,
) -> dict:
    with engine.begin() as conn:
        delivery_id = delivery_store.new_delivery_id()
        return delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id=session_id,
            priority=priority,
            state=state,
            snapshot=delivery_store.message_snapshot(
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text=text,
                native_message_id=native_message_id,
            ),
            dispatch_text=text,
            history_event={"kind": "reserve", "priority": priority, "state": state},
        )


class _ObservedDeliveryLock:
    """Async context manager that signals when a caller enters a contended delivery lock."""

    def __init__(self, lock: asyncio.Lock, on_contended: asyncio.Event) -> None:
        self._lock = lock
        self._on_contended = on_contended

    async def __aenter__(self) -> None:
        if self._lock.locked():
            self._on_contended.set()
        await self._lock.acquire()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._lock.release()


def _observe_contended_delivery_lock(
    monkeypatch: pytest.MonkeyPatch,
    manager: SessionTurnManager,
    session_id: str,
) -> asyncio.Event:
    contended = asyncio.Event()
    real_delivery_lock = manager._session_delivery_lock

    def _wrapped_delivery_lock(sid: str):
        lock = real_delivery_lock(sid)
        if sid == session_id:
            return _ObservedDeliveryLock(lock, contended)
        return lock

    monkeypatch.setattr(manager, "_session_delivery_lock", _wrapped_delivery_lock)
    return contended


def _observe_join_all_admissions(
    monkeypatch: pytest.MonkeyPatch,
    manager: SessionTurnManager,
) -> asyncio.Event:
    joining = asyncio.Event()
    real_join_all = manager._join_all_delivery_admissions

    async def _wrapped_join_all(*, fence_shutdown: bool = False) -> None:
        joining.set()
        await real_join_all(fence_shutdown=fence_shutdown)

    monkeypatch.setattr(manager, "_join_all_delivery_admissions", _wrapped_join_all)
    return joining


def test_admit_p1_and_p3_with_live_activation_generation_record_zero_loop_writes(
    isolated_admit_census,
    monkeypatch,
    caplog,
) -> None:
    """_admit_p1 (fresh start, active steer, pending steer) and _admit_p3 (fresh start, queued)
    must record ZERO controller-loop SQLite writes even with a live RuntimeActivationRegistry
    generation attached, and never log an off-loop boundary error."""
    tmp_path, engine = isolated_admit_census
    _seed_session(engine, "ses_p1_live", backend="codex", workdir=str(tmp_path))
    _seed_session(engine, "ses_p3_live", backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    async def _accept_steer(_backend, _req):
        return steer_result(SteerOutcome.ACCEPTED, reason="steered")

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)
    monkeypatch.setattr(manager, "_attempt_steer", _accept_steer)

    with caplog.at_level(logging.ERROR, logger="core.runtime_activation"):
        loop_writers._totals.clear()

        async def _exercise() -> None:
            # 1. _admit_p1 fresh turn start with live activation identity (previously took sync hold_if_current!)
            p1_start = await manager.deliver(
                DeliveryRequest(session_id="ses_p1_live", priority="p1", content="p1 first"),
                context=_context("ses_p1_live", backend="codex"),
            )
            assert p1_start.state == "claimed"
            assert p1_start.turn_id
            assert started_turns == [p1_start.turn_id]

            # 2. _admit_p1 onto starting turn -> _observe_active_delivery_turn_async binds native -> active steer
            p1_steer = await manager.deliver(
                DeliveryRequest(session_id="ses_p1_live", priority="p1", content="p1 steer"),
                context=_context("ses_p1_live", backend="codex"),
            )
            assert p1_steer.state == "accepted"

            # 3. _admit_p3 queued behind active turn
            p3_queued = await manager.deliver(
                DeliveryRequest(session_id="ses_p1_live", priority="p3", content="p3 queued"),
                context=_context("ses_p1_live", backend="codex"),
            )
            assert p3_queued.state == "queued"

            # 4. _admit_p3 fresh turn start on an idle session with live activation identity
            p3_start = await manager.deliver(
                DeliveryRequest(session_id="ses_p3_live", priority="p3", content="p3 first"),
                context=_context("ses_p3_live", backend="codex"),
            )
            assert p3_start.state == "claimed"
            assert p3_start.turn_id
            assert started_turns[-1] == p3_start.turn_id

            # 5. _admit_p1 pending steer when active identity is not yet available
            manager._active_identity = lambda _b, _s, _tid: None
            p1_pending = await manager.deliver(
                DeliveryRequest(session_id="ses_p3_live", priority="p1", content="p1 pending"),
                context=_context("ses_p3_live", backend="codex"),
            )
            assert p1_pending.state == "pending_steer"

        asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during _admit_p1/_admit_p3: {loop_writers._totals}"
    assert "off the controller loop" not in caplog.text

    # Positive control: a real synchronous write on the loop thread IS recorded by loop_writers.
    with engine.begin() as conn:
        reserve_write_lock(conn)
    assert loop_writers._totals, "Positive control expected loop_writers to record a sync loop write"


def test_promote_fifo_head_start_and_steer_record_zero_loop_writes(
    isolated_admit_census,
    monkeypatch,
    caplog,
) -> None:
    """_promote_fifo_head (via empty P1 / send_now) must record ZERO controller-loop SQLite writes
    both when promoting a queued head into a fresh Turn (with live activation identity) and when
    steering an active Turn."""
    tmp_path, engine = isolated_admit_census
    _seed_session(engine, "ses_fifo_start", backend="codex", workdir=str(tmp_path))
    _seed_session(engine, "ses_fifo_steer", backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)
    manager._active_identity = lambda _b, _s, tid: (tid, f"native-{tid}")

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    async def _accept_steer(_backend, _req):
        return steer_result(SteerOutcome.ACCEPTED, reason="steered")

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)
    monkeypatch.setattr(manager, "_attempt_steer", _accept_steer)

    queued_idle = _reserve_delivery(
        engine,
        session_id="ses_fifo_start",
        scope_id=None,
        text="promote idle head",
        priority="p3",
        state="queued",
    )

    with caplog.at_level(logging.ERROR, logger="core.runtime_activation"):
        loop_writers._totals.clear()

        async def _exercise() -> None:
            # 1. Promote queued head on idle session -> claims & starts a fresh Turn off-loop
            promoted = await manager.deliver(
                DeliveryRequest(
                    session_id="ses_fifo_start",
                    priority="p1",
                    content=None,
                    expected_delivery_id=str(queued_idle["id"]),
                ),
                context=_context("ses_fifo_start", backend="codex"),
            )
            assert promoted.state == "claimed"
            assert promoted.turn_id
            assert started_turns == [promoted.turn_id]

            # 2. Start an active turn on ses_fifo_steer, queue a P3 delivery, then promote via send_now
            first = await manager.deliver(
                DeliveryRequest(session_id="ses_fifo_steer", priority="p1", content="running"),
                context=_context("ses_fifo_steer", backend="codex"),
            )
            assert first.state == "claimed" and first.turn_id
            queued_busy = await manager.deliver(
                DeliveryRequest(session_id="ses_fifo_steer", priority="p3", content="promote to steer"),
                context=_context("ses_fifo_steer", backend="codex"),
            )
            assert queued_busy.state == "queued"

            send_now_res = await manager.send_now(
                "ses_fifo_steer",
                expected_delivery_id=str(queued_busy.delivery_id),
            )
            assert send_now_res["ok"] is True
            assert send_now_res["status"] == "accepted"

        asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during _promote_fifo_head: {loop_writers._totals}"
    assert "off the controller loop" not in caplog.text


def test_dispatch_async_active_queued_and_archived_record_zero_loop_writes(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """POST /internal/dispatch_async must record ZERO controller-loop SQLite writes across:
    active fresh start, busy queued admission, and archived-session reserved-delivery retirement."""
    tmp_path, engine = isolated_admit_census
    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_dispatch_offloop",
            now="2026-12-15T14:00:00Z",
        )
    _seed_session(engine, "ses_disp_active", backend="codex", workdir=str(tmp_path), scope_id=scope_id)
    _seed_session(engine, "ses_disp_arch", backend="codex", workdir=str(tmp_path), scope_id=scope_id)

    d_start = _reserve_delivery(engine, session_id="ses_disp_active", scope_id=scope_id, text="dispatch first")
    d_queue = _reserve_delivery(
        engine, session_id="ses_disp_active", scope_id=scope_id, text="dispatch queued", priority="p3"
    )
    d_arch = _reserve_delivery(engine, session_id="ses_disp_arch", scope_id=scope_id, text="dispatch archived")
    with engine.begin() as conn:
        workbench_sessions_service.archive_session(conn, "ses_disp_arch")

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)
    ctrl.config = SimpleNamespace(language="en", runtime=SimpleNamespace(default_cwd=str(tmp_path)))
    ctrl.message_handler = SimpleNamespace(handle_user_message=AsyncMock(return_value=None))
    ctrl.emit_agent_message = AsyncMock(return_value=None)
    ctrl._session_id_from_context = lambda ctx: (
        str((getattr(ctx, "platform_specific", None) or {}).get("agent_session_id") or "") or None
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)
    monkeypatch.setattr(internal_server, "get_cached_sqlite_engine", lambda: engine)

    app = internal_server.create_app(ctrl)
    transport = httpx.ASGITransport(app=app)

    loop_writers._totals.clear()

    async def _exercise() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_start = await client.post(
                "/internal/dispatch_async",
                json={
                    "session_id": "ses_disp_active",
                    "text": "dispatch first",
                    "user_message_id": d_start["id"],
                },
            )
            r_queue = await client.post(
                "/internal/dispatch_async",
                json={
                    "session_id": "ses_disp_active",
                    "text": "dispatch queued",
                    "user_message_id": d_queue["id"],
                },
            )
            r_arch = await client.post(
                "/internal/dispatch_async",
                json={
                    "session_id": "ses_disp_arch",
                    "text": "dispatch archived",
                    "user_message_id": d_arch["id"],
                },
            )
        return r_start, r_queue, r_arch

    r_start, r_queue, r_arch = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during _dispatch_async: {loop_writers._totals}"
    assert r_start.status_code == 202
    assert r_start.json()["ok"] is True
    assert r_start.json()["delivery_state"] == "claimed"
    assert r_start.json()["queued"] is False
    assert len(started_turns) == 1

    assert r_queue.status_code == 202
    assert r_queue.json()["ok"] is True
    assert r_queue.json()["delivery_state"] == "queued"
    assert r_queue.json()["queued"] is True

    assert r_arch.status_code == 409
    assert r_arch.json()["code"] == "session_archived"
    with engine.connect() as conn:
        retired = delivery_store.get_delivery(conn, str(d_arch["id"]))
    assert retired is not None and retired["state"] == "retired"


def test_concurrent_same_session_admit_p1_serializes_and_records_zero_loop_writes(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """Two concurrent _admit_p1 calls on the same idle session serialize cleanly:
    the first starts a Turn and the second becomes a pending_steer, with 0 loop writes."""
    tmp_path, engine = isolated_admit_census
    _seed_session(engine, "ses_p1_race", backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)
    manager._active_identity = lambda _b, _s, _tid: None

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    loop_writers._totals.clear()

    async def _exercise() -> tuple:
        t1 = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_p1_race", priority="p1", content="first p1"),
                context=_context("ses_p1_race", backend="codex"),
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)
        t2_waiting = _observe_contended_delivery_lock(monkeypatch, manager, "ses_p1_race")
        t2 = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_p1_race", priority="p1", content="second p1"),
                context=_context("ses_p1_race", backend="codex"),
            )
        )
        await asyncio.wait_for(t2_waiting.wait(), timeout=5.0)
        assert not t2.done()
        release.set()
        return await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)

    r1, r2 = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during concurrent _admit_p1: {loop_writers._totals}"
    assert r1.state == "claimed" and r1.turn_id
    assert r2.state == "pending_steer" and r2.turn_id == r1.turn_id
    assert started_turns == [r1.turn_id]


@pytest.mark.parametrize("mode", ["p0", "p1", "p3", "promote_fifo"])
def test_concurrent_reset_during_offloop_admit_joins_compensates_and_resumes(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When _reset_bot_conversation starts while an off-loop admission tx is in flight,
    reset waits for the admission barrier, the admission compensates its newly claimed Turn
    back to queued without starting it, and reset succeeds and resumes cleanly afterward."""
    tmp_path, engine = isolated_admit_census
    session_id = "ses_main"
    _seed_session(engine, session_id, backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="vibey", with_activation=False)

    fake_vibey = object.__new__(VibeyAgent)
    reset_calls: list[str] = []

    async def _fake_reset_conversation(sid: str, *, notice: str, stopped_turn_id=None):
        reset_calls.append(sid)
        return {
            "ok": True,
            "changed": False,
            "message": {"id": f"msg_reset_{mode}", "created_at": "2026-12-15T14:00:00Z"},
        }

    fake_vibey.reset_conversation = _fake_reset_conversation
    ctrl.agent_service.agents["vibey"] = fake_vibey

    started_before_reset: list[str] = []
    resumed_after_reset: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_before_reset.append(turn_id)
        return True

    async def _fake_resume(sid: str) -> None:
        resumed_after_reset.append(sid)

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)
    monkeypatch.setattr(manager, "_resume_post_terminal", _fake_resume)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for reset race",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    loop_writers._totals.clear()

    async def _exercise() -> tuple:
        if mode != "promote_fifo":
            req = DeliveryRequest(session_id=session_id, priority=mode, content=f"reset race {mode}")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )

        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="vibey")))
        assert await asyncio.to_thread(entered.wait, 5.0)

        reset_joining = asyncio.Event()
        real_join_admission = manager._join_session_delivery_admission

        async def _observed_join_admission(sid: str | None) -> None:
            if sid == session_id:
                reset_joining.set()
            await real_join_admission(sid)

        monkeypatch.setattr(manager, "_join_session_delivery_admission", _observed_join_admission)

        reset_task = asyncio.create_task(manager.reset_bot_conversation(session_id, notice="reset"))
        await asyncio.wait_for(reset_joining.wait(), timeout=5.0)
        assert session_id in manager._resetting_conversations
        assert not reset_task.done(), "reset must wait on _join_session_delivery_admission"

        release.set()
        admit_res, reset_res = await asyncio.wait_for(
            asyncio.gather(admit_task, reset_task),
            timeout=5.0,
        )
        return admit_res, reset_res

    admit_res, reset_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during reset race ({mode}): {loop_writers._totals}"
    assert reset_res["ok"] is True
    assert reset_calls == [session_id]
    assert started_before_reset == []
    assert resumed_after_reset == [session_id]
    if mode == "promote_fifo":
        assert admit_res.state == "refused" and admit_res.reason == "claim_lost"
    else:
        assert admit_res.state == "queued" and admit_res.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


@pytest.mark.parametrize("mode", ["p0", "p1", "p3", "promote_fifo"])
def test_concurrent_shutdown_during_offloop_admit_fences_and_compensates(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """release_for_service_shutdown joins in-flight off-loop admissions with fence_shutdown=True,
    causing any newly claimed Turn to compensate back to queued without launching."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_shut_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for shutdown race",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    loop_writers._totals.clear()

    async def _exercise() -> tuple:
        if mode != "promote_fifo":
            req = DeliveryRequest(session_id=session_id, priority=mode, content=f"shutdown race {mode}")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )

        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        assert await asyncio.to_thread(entered.wait, 5.0)

        shutdown_joining = _observe_join_all_admissions(monkeypatch, manager)
        shutdown_task = asyncio.create_task(manager.release_for_service_shutdown())
        await asyncio.wait_for(shutdown_joining.wait(), timeout=5.0)
        assert manager._shutting_down is True
        assert manager._inflight_admissions[session_id].shutdown_fenced is True
        assert not shutdown_task.done(), "release_for_service_shutdown must join in-flight admission"

        release.set()
        admit_res, released = await asyncio.wait_for(
            asyncio.gather(admit_task, shutdown_task),
            timeout=5.0,
        )
        return admit_res, released

    admit_res, released = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during shutdown race ({mode}): {loop_writers._totals}"
    assert released == 0
    assert started_turns == []
    assert not manager._inflight_admissions
    if mode == "promote_fifo":
        assert admit_res.state == "refused" and admit_res.reason == "claim_lost"
    else:
        assert admit_res.state == "queued" and admit_res.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


@pytest.mark.parametrize("mode", ["p0", "p1", "p3", "promote_fifo"])
def test_concurrent_generation_retirement_during_offloop_admit_compensates_without_blocking(
    isolated_admit_census,
    monkeypatch,
    caplog,
    mode: str,
) -> None:
    """When RuntimeActivationRegistry.retire_if_current runs on the loop while an admission
    is writing off-loop, retirement completes immediately and the losing claim
    compensates back to queued without starting a Turn."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_retire_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for retire race",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    with caplog.at_level(logging.ERROR, logger="core.runtime_activation"):
        loop_writers._totals.clear()

        async def _exercise():
            if mode != "promote_fifo":
                req = DeliveryRequest(session_id=session_id, priority=mode, content=f"retire race {mode}")
            else:
                req = DeliveryRequest(
                    session_id=session_id,
                    priority="p1",
                    content=None,
                    expected_delivery_id=queued_id,
                )

            admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
            await asyncio.to_thread(entered.wait, 2.0)

            # Retirement runs on the loop thread and returns immediately without waiting for SQLite I/O.
            assert registry.retire_if_current(identity, lambda: True) is True
            release.set()
            return await asyncio.wait_for(admit_task, timeout=2.0)

        admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during retire race ({mode}): {loop_writers._totals}"
    assert "off the controller loop" not in caplog.text
    assert started_turns == []
    if mode == "promote_fifo":
        assert admit_res.state == "refused" and admit_res.reason == "claim_lost"
    else:
        assert admit_res.state == "queued" and admit_res.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


def test_concurrent_admit_p3_with_live_activation_preserves_fifo_and_zero_loop_writes(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """Concurrent _admit_p3 admissions on an idle session with live activation preserve FIFO
    ordering, start exactly one Turn, keep later arrivals queued, and record 0 loop writes."""
    tmp_path, engine = isolated_admit_census
    _seed_session(engine, "ses_p3_fifo", backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    loop_writers._totals.clear()

    async def _exercise() -> list:
        tasks = [
            asyncio.create_task(
                manager.deliver(
                    DeliveryRequest(session_id="ses_p3_fifo", priority="p3", content=f"msg-{idx}"),
                    context=_context("ses_p3_fifo", backend="codex"),
                )
            )
            for idx in range(4)
        ]
        return await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)

    results = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during concurrent _admit_p3: {loop_writers._totals}"
    claimed = [r for r in results if r.state == "claimed"]
    queued = [r for r in results if r.state == "queued"]
    assert len(claimed) == 1
    assert len(queued) == 3
    assert started_turns == [claimed[0].turn_id]
    with engine.connect() as conn:
        fifo_prefix = delivery_store.claimable_fifo_prefix(conn, "ses_p3_fifo")
    assert len(fifo_prefix) == 3


def test_shutdown_fences_lock_queued_and_newly_arriving_admissions(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """P1-1: release_for_service_shutdown sets manager-level _shutting_down so admissions
    already queued on _session_delivery_lock or arriving after shutdown begins never start a Turn."""
    tmp_path, engine = isolated_admit_census
    session_id = "ses_shut_queued"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    loop_writers._totals.clear()

    async def _exercise():
        t_first = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p1", content="first in flight"),
                context=_context(session_id, backend="codex"),
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)

        # Second admission is waiting on _session_delivery_lock (not yet in _inflight_admissions).
        queued_on_lock = _observe_contended_delivery_lock(monkeypatch, manager, session_id)
        t_queued = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p1", content="queued on lock"),
                context=_context(session_id, backend="codex"),
            )
        )
        await asyncio.wait_for(queued_on_lock.wait(), timeout=5.0)
        assert not t_queued.done()

        shutdown_joining = _observe_join_all_admissions(monkeypatch, manager)
        shutdown_task = asyncio.create_task(manager.release_for_service_shutdown())
        await asyncio.wait_for(shutdown_joining.wait(), timeout=5.0)
        assert manager._shutting_down is True
        assert manager._inflight_admissions[session_id].shutdown_fenced is True
        assert not shutdown_task.done()

        release.set()
        res_first, res_queued, released = await asyncio.wait_for(
            asyncio.gather(t_first, t_queued, shutdown_task),
            timeout=5.0,
        )

        # A third admission arriving after shutdown also stays queued and starts nothing.
        res_after = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p3", content="after shutdown"),
            context=_context(session_id, backend="codex"),
        )
        return res_first, res_queued, res_after, released

    res_first, res_queued, res_after, released = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during shutdown lock-queue race: {loop_writers._totals}"
    assert released == 0
    assert started_turns == []
    assert res_first.state == "queued" and res_first.turn_id is None
    assert res_queued.state == "queued" and res_queued.turn_id is None
    assert res_after.state == "queued" and res_after.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None


def test_admit_p0_joins_inflight_offloop_admission(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """P1-2: _admit_p0 joins an in-flight off-loop admission before taking its writer lock so
    P0 Replace/Stop observes the committed start Turn instead of racing it."""
    tmp_path, engine = isolated_admit_census
    session_id = "ses_p0_join"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        p1_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p1", content="initial p1"),
                context=_context(session_id, backend="codex"),
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)

        p0_joining = asyncio.Event()
        real_join_admission = manager._join_session_delivery_admission

        async def _observed_join_admission(sid: str | None) -> None:
            if sid == session_id:
                p0_joining.set()
            await real_join_admission(sid)

        monkeypatch.setattr(manager, "_join_session_delivery_admission", _observed_join_admission)

        p0_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p0", content="urgent replace"),
                context=_context(session_id, backend="codex"),
            )
        )
        await asyncio.wait_for(p0_joining.wait(), timeout=5.0)
        assert not p0_task.done(), "_admit_p0 must wait for in-flight off-loop admission"

        release.set()
        return await asyncio.wait_for(asyncio.gather(p1_task, p0_task), timeout=5.0)

    p1_res, p0_res = asyncio.run(_exercise())

    assert p1_res.turn_id is not None
    assert p0_res.state in {"claimed", "interrupt_waiting"}
    # If P0 cancelled the pre-write starting turn cleanly, P0 owns the active turn;
    # no stranded waiting successor without an active owner.
    with engine.connect() as conn:
        active = delivery_store.active_turn(conn, session_id)
    assert active is not None


@pytest.mark.parametrize("mode", ["p1", "promote_fifo"])
def test_backend_drain_fences_and_compensates_admit_p1_and_promote_fifo(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """P1-3: backend drain prevents _admit_p1 and _promote_fifo_head from leaving an unstarted
    Turn in state='starting' (where release_for_backend_refresh would retire the user input),
    compensates mid-commit claims back to queued, and records _deferred_restart_sessions."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_drain_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for drain race",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    loop_writers._totals.clear()

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="drain race p1")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)

        manager.begin_backend_drain("codex")
        release.set()
        first_res = await asyncio.wait_for(admit_task, timeout=2.0)

        # Follow-up admission while already draining must also stay queued without starting.
        second_res = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p1", content="already draining"),
            context=_context(session_id, backend="codex"),
        )
        return first_res, second_res

    first_res, second_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during drain race ({mode}): {loop_writers._totals}"
    assert started_turns == []
    assert session_id in manager._deferred_restart_sessions.get("codex", set())
    if mode == "promote_fifo":
        assert first_res.state == "refused" and first_res.reason == "claim_lost"
    else:
        assert first_res.state == "queued" and first_res.turn_id is None
    assert second_res.state == "queued" and second_res.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


@pytest.mark.parametrize("mode", ["p0", "p1", "p3", "promote_fifo"])
def test_post_compensation_publishes_queue_update(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """P2-1: when a mid-commit fence compensates a newly claimed Turn back to queued,
    the controller loop publishes queue.updated so queued work is visible immediately."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_qpub_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for publish wake",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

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
        if mode != "promote_fifo":
            req = DeliveryRequest(session_id=session_id, priority=mode, content=f"wake {mode}")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        assert await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        release.set()
        result = await asyncio.wait_for(admit_task, timeout=2.0)
        if mode == "p0":
            assert result.queue_update_published

    asyncio.run(_exercise())

    assert ("queue.updated", {"session_id": session_id}) in published


@pytest.mark.parametrize("phase", ["before_resolution", "before_claim", "failed_compensation"])
def test_p0_fenced_start_reports_only_committed_queue_and_schedules_recovery(
    isolated_admit_census, monkeypatch, phase,
):
    """An idle generation retiring on either side of claim must not strand or falsely start P0."""
    tmp_path, engine = isolated_admit_census
    sid = "ses_p0_retire"
    _seed_session(engine, sid, backend="codex", workdir=str(tmp_path))
    manager, registry, identity = _make_manager(_minimal_controller(), with_activation=True)
    assert registry is not None and identity is not None
    published, rechecks = [], []
    monkeypatch.setattr(manager, "_publish_queue_update", published.append)
    monkeypatch.setattr(manager, "_schedule_delivery_recovery_recheck", lambda: rechecks.append(True))
    monkeypatch.setattr(manager, "_start_persisted_turn", AsyncMock())
    if phase == "before_resolution":
        assert registry.retire_if_current(identity, lambda: True)
    elif phase == "before_claim":
        resolve = manager._resolve_off_loop_start_owner

        async def retire_before(*args):
            result = await resolve(*args)
            assert registry.retire_if_current(identity, lambda: True)
            return result

        monkeypatch.setattr(manager, "_resolve_off_loop_start_owner", retire_before)
    else:
        transaction = manager._control_transaction

        async def retire_after(*args):
            result = await transaction(*args)
            assert registry.retire_if_current(identity, lambda: True)
            return result

        monkeypatch.setattr(manager, "_control_transaction", retire_after)
        monkeypatch.setattr(manager, "_compensate_retired_start_claim", lambda _: False)

    loop_writers._totals.clear()
    result = asyncio.run(manager.deliver(DeliveryRequest(sid, "p0", "urgent"), context=_context(sid, backend="codex")))
    assert not loop_writers._totals
    manager._start_persisted_turn.assert_not_awaited()
    assert result.admission == ""
    assert rechecks == [True]
    if phase != "failed_compensation":
        assert result.state == "queued" and result.queue_update_published
        assert published == [sid]
    else:
        assert result.state == "claimed" and result.turn_id
        assert not result.queue_update_published and not published


def test_restore_points_fenced_rejects_committed_starting_turn_before_in_flight_registration(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """P2-2: restore_points._fenced fails closed with PointError('busy') when a durable
    starting Turn is already committed in SQLite even before manager.in_flight[sid] is registered."""
    from contextlib import asynccontextmanager

    from core.handlers import restore_points

    tmp_path, engine = isolated_admit_census
    session_id = "ses_rp_window"
    _seed_session(engine, session_id, backend="vibey", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="vibey", with_activation=False)

    # Simulate _start_persisted_turn pausing before registering manager.in_flight[session_id].
    async def _pause_before_in_flight(_turn_id: str, *, context=None, **_kwargs) -> bool:
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _pause_before_in_flight)

    @asynccontextmanager
    async def _held(_sid: str, *, wait: bool = False):
        yield object()

    fake_adapter = SimpleNamespace(_held=_held)
    op_called = False

    def _forbidden_op():
        nonlocal op_called
        op_called = True
        return {}

    loop_writers._totals.clear()

    async def _exercise() -> None:
        admitted = await manager.deliver(
            DeliveryRequest(session_id=session_id, priority="p1", content="committed starting"),
            context=_context(session_id, backend="vibey"),
        )
        assert admitted.state == "claimed" and admitted.turn_id
        assert session_id not in manager.in_flight
        assert session_id not in manager._inflight_admissions

        with pytest.raises(restore_points.PointError, match="busy"):
            await restore_points._fenced(manager, fake_adapter, session_id, _forbidden_op)

    asyncio.run(_exercise())

    assert op_called is False
    assert loop_writers._totals == {}, f"Unexpected loop writes during restore_points check: {loop_writers._totals}"


def test_recovery_observation_and_start_persisted_turn_join_inflight_admission_before_launch(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """Codex P2: recover_runtime_delivery_observation and _start_persisted_turn must join
    _inflight_admissions and revalidate the persisted Turn before launching native work,
    so a mid-commit generation retirement that compensates the Turn back to queued can
    never race a recovery launch."""
    from core.session_turns import RuntimeDeliveryObservation

    tmp_path, engine = isolated_admit_census
    session_id = "ses_recover_fence"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None

    launched: list[str] = []

    async def _forbid_run(_sid, _ctx, _text, **kwargs):
        launched.append(str(kwargs.get("logical_turn_id") or ""))

    monkeypatch.setattr(manager, "_run", _forbid_run)

    # Pause right inside _compensate_retired_start_claim AFTER the starting Turn committed
    # (so recovery can observe the committed starting Turn while _inflight_admissions is live).
    tx_committed_turn_id: list[str] = []
    comp_entered = threading.Event()
    allow_comp = threading.Event()
    real_compensate = manager._compensate_retired_start_claim

    def _paused_compensate(turn_id: str) -> bool:
        tx_committed_turn_id.append(turn_id)
        comp_entered.set()
        assert allow_comp.wait(timeout=5.0)
        return real_compensate(turn_id)

    monkeypatch.setattr(manager, "_compensate_retired_start_claim", _paused_compensate)

    real_claim = manager._claim_start_batch
    claim_done = threading.Event()
    allow_confirm = threading.Event()

    def _pause_before_confirm(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        claim_done.set()
        assert allow_confirm.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _pause_before_confirm)

    loop_writers._totals.clear()

    async def _exercise():
        admit_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p1", content="recover race"),
                context=_context(session_id, backend="codex"),
            )
        )
        assert await asyncio.to_thread(claim_done.wait, 5.0)
        # Retire the generation while the claim write is in flight, then let commit land
        # and pause right before compensation writes.
        assert registry.retire_if_current(identity, lambda: True) is True
        allow_confirm.set()
        assert await asyncio.to_thread(comp_entered.wait, 5.0)

        committed_turn_id = tx_committed_turn_id[0]
        with engine.connect() as conn:
            turn_row = delivery_store.get_turn(conn, committed_turn_id)
            delivery_row = (
                delivery_store.get_delivery(conn, str(turn_row["initial_delivery_id"]))
                if turn_row is not None
                else None
            )
        assert turn_row is not None and turn_row["state"] == "starting"
        assert delivery_row is not None and delivery_row["state"] == "claimed"

        observation = RuntimeDeliveryObservation(
            kind="starting_turn",
            session_id=session_id,
            delivery_id=str(delivery_row["id"]),
            delivery_state=str(delivery_row["state"]),
            delivery_version=int(delivery_row["version"]),
            delivery_attempt_id=delivery_row.get("attempt_id"),
            delivery_target_turn_id=delivery_row.get("current_target_turn_id"),
            delivery_expected_native_turn_id=delivery_row.get("expected_native_turn_id"),
            turn_id=committed_turn_id,
            turn_state="starting",
            turn_version=int(turn_row["version"]),
            start_attempt_id=str(turn_row["start_attempt_id"]),
            native_turn_id=turn_row.get("native_turn_id"),
        )
        recover_joining = asyncio.Event()
        direct_start_joining = asyncio.Event()
        real_join_admission = manager._join_session_delivery_admission

        async def _observed_join_admission(sid: str | None) -> None:
            if sid == session_id:
                current = asyncio.current_task()
                if current is recover_task:
                    recover_joining.set()
                elif current is direct_start_task:
                    direct_start_joining.set()
            await real_join_admission(sid)

        monkeypatch.setattr(manager, "_join_session_delivery_admission", _observed_join_admission)

        recover_task = asyncio.create_task(manager.recover_runtime_delivery_observation(observation))
        direct_start_task = asyncio.create_task(
            manager._start_persisted_turn(
                committed_turn_id,
                expected_start_attempt_id=str(turn_row["start_attempt_id"]),
                read_owner_off_loop=True,
            )
        )
        await asyncio.wait_for(
            asyncio.gather(recover_joining.wait(), direct_start_joining.wait()),
            timeout=5.0,
        )
        assert not recover_task.done(), "recover_runtime_delivery_observation must wait on _inflight_admissions"
        assert not direct_start_task.done(), "_start_persisted_turn must wait on _inflight_admissions"

        allow_comp.set()
        admit_res, recover_res, direct_res = await asyncio.wait_for(
            asyncio.gather(admit_task, recover_task, direct_start_task),
            timeout=5.0,
        )
        return admit_res, recover_res, direct_res

    admit_res, recover_res, direct_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, f"Unexpected loop writes during recovery fence race: {loop_writers._totals}"
    assert admit_res.state == "queued" and admit_res.turn_id is None
    assert recover_res is False
    assert direct_res is False
    assert launched == []
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_failed_compensation_write_during_drain_preserves_turn_id_and_recovers_on_drain_end(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When a mid-commit fence triggers compensation and the second SQLite write fails,
    callers must NOT clear turn_id to None, must NOT emit queue.updated, must NOT launch
    during drain, and must hand the surviving starting Turn to end_backend_drain recovery."""
    from sqlalchemy.exc import OperationalError

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_comp_fail_drain_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    def _fail_compensation_write(*_args, **_kwargs):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_write_terminal_snapshot", _fail_compensation_write)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for failed comp drain",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="comp fail p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="comp fail p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        manager.begin_backend_drain("codex")
        release.set()
        admit_res = await asyncio.wait_for(admit_task, timeout=2.0)

        assert admit_res.state == "claimed"
        assert admit_res.turn_id is not None
        assert started_turns == []
        assert ("queue.updated", {"session_id": session_id}) not in published
        assert session_id in manager._deferred_restart_sessions.get("codex", set())
        with engine.connect() as conn:
            surviving = delivery_store.active_turn(conn, session_id)
            row = delivery_store.get_delivery(conn, str(admit_res.delivery_id))
        assert surviving is not None and surviving["id"] == admit_res.turn_id and surviving["state"] == "starting"
        assert row is not None and row["state"] == "claimed" and row["turn_id"] == admit_res.turn_id

        await manager.end_backend_drain("codex")
        return admit_res

    admit_res = asyncio.run(_exercise())
    assert started_turns == [admit_res.turn_id]


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_failed_compensation_write_on_idle_cleanup_recovers_immediately_on_fresh_generation(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When compensation fails on a solely retired runtime generation and a fresh generation
    is already available, the surviving starting Turn is immediately handed to
    _resume_durable_session instead of returning claimed with turn_id=None."""
    from sqlalchemy.exc import OperationalError

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_comp_fail_idle_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    def _fail_compensation_write(*_args, **_kwargs):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_write_terminal_snapshot", _fail_compensation_write)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for failed comp idle",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="idle fail p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="idle fail p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())
    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during failed-comp idle recovery ({mode}): {loop_writers._totals}"
    )
    assert admit_res.state == "claimed"
    assert admit_res.turn_id is not None
    assert started_turns == [admit_res.turn_id]
    assert ("queue.updated", {"session_id": session_id}) not in published


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_idle_cleanup_race_compensates_and_immediately_wakes_on_fresh_generation(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When a human send or Send Now races runtime idle cleanup (the only fence is the
    retired generation, and cleanup evicts it), compensation releases the retired Turn
    and the off-loop wake immediately launches a fresh Turn with zero controller-loop writes."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_idle_wake_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for idle wake",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    claimed_turn_ids: list[str] = []
    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if result is not None and "turn" in result:
            claimed_turn_ids.append(str(result["turn"]["id"]))
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="idle wake p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="idle wake p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during idle cleanup wake ({mode}): {loop_writers._totals}"
    )
    assert len(claimed_turn_ids) == 2
    retired_turn_id, fresh_turn_id = claimed_turn_ids
    assert retired_turn_id != fresh_turn_id
    assert admit_res.state == "claimed"
    assert admit_res.turn_id == fresh_turn_id
    assert started_turns == [fresh_turn_id]
    assert ("queue.updated", {"session_id": session_id}) not in published
    with engine.connect() as conn:
        retired_turn = delivery_store.get_turn(conn, retired_turn_id)
        active = delivery_store.active_turn(conn, session_id)
    assert retired_turn is not None and retired_turn["state"] == "terminal"
    assert active is not None and active["id"] == fresh_turn_id


def test_submit_does_not_publish_duplicate_queue_update_after_compensation(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """submit() must publish queue.updated at most once when compensation requeues a delivery."""
    tmp_path, engine = isolated_admit_census
    session_id = "ses_submit_single_qpub"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, _registry, _identity = _make_manager(ctrl, backend="codex", with_activation=True)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        submit_task = asyncio.create_task(
            manager.submit(
                session_id,
                _context(session_id, backend="codex"),
                "submit drain race",
                delivery_intent="steer",
            )
        )
        await asyncio.to_thread(entered.wait, 2.0)
        manager.begin_backend_drain("codex")
        release.set()
        return await asyncio.wait_for(submit_task, timeout=2.0)

    res = asyncio.run(_exercise())
    assert res.route == "enqueued"
    assert published.count(("queue.updated", {"session_id": session_id})) == 1


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_pre_commit_idle_cleanup_retirement_immediately_wakes_on_fresh_generation(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When idle cleanup retires AND evicts the observed generation AFTER
    _resolve_off_loop_start_owner succeeds but BEFORE the off-loop admission tx
    claims a Turn, the admission still immediately wakes off-loop on a fresh
    generation instead of stranding the delivery queued (or returning claim_lost)."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_precommit_idle_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for pre-commit idle retire",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    real_resolve = manager._resolve_off_loop_start_owner
    retired_once = False

    async def _retire_right_after_first_resolve(sid: str, backend: str):
        nonlocal retired_once
        start_owner, activation_registry = await real_resolve(sid, backend)
        if not retired_once:
            retired_once = True
            assert registry.retire_if_current(identity, lambda: True) is True
            current_identity[0] = None
        return start_owner, activation_registry

    monkeypatch.setattr(manager, "_resolve_off_loop_start_owner", _retire_right_after_first_resolve)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="precommit p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="precommit p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        return await manager.deliver(req, context=_context(session_id, backend="codex"))

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during pre-commit idle wake ({mode}): {loop_writers._totals}"
    )
    assert admit_res.state == "claimed"
    assert admit_res.turn_id is not None
    assert started_turns == [admit_res.turn_id]
    assert ("queue.updated", {"session_id": session_id}) not in published
    with engine.connect() as conn:
        active = delivery_store.active_turn(conn, session_id)
    assert active is not None and active["id"] == admit_res.turn_id


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_wake_claim_with_declined_start_returns_live_committed_state_without_queue_update(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When post-compensation wake claims a fresh Turn T2 but _start_persisted_turn(T2)
    returns False (e.g. a drain/reset arrived before launch), callers must return the
    live committed Delivery state (claimed, turn_id=T2) without emitting queue.updated
    or falling back to stale queued / refused:claim_lost."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_wake_declined_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    declined_starts: list[str] = []

    async def _decline_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        declined_starts.append(turn_id)
        return False

    monkeypatch.setattr(manager, "_start_persisted_turn", _decline_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for wake declined start",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    claimed_turn_ids: list[str] = []
    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if result is not None and "turn" in result:
            claimed_turn_ids.append(str(result["turn"]["id"]))
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="wake declined p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="wake declined p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes when wake start declined ({mode}): {loop_writers._totals}"
    )
    assert len(claimed_turn_ids) == 2
    retired_turn_id, fresh_turn_id = claimed_turn_ids
    assert declined_starts == [fresh_turn_id]
    assert admit_res.state == "claimed"
    assert admit_res.turn_id == fresh_turn_id
    assert admit_res.turn_id != retired_turn_id
    assert ("queue.updated", {"session_id": session_id}) not in published


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_optional_wake_sqlite_error_preserves_durable_receipt_and_notifies_queue(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """[P2-A] A transient SQLite error inside the optional post-compensation wake must
    never escape to callers or discard the already-durable compensated queued receipt."""
    from sqlalchemy.exc import OperationalError

    from core.runtime_work import RuntimeWorkLane

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_wake_err_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    scheduled_rechecks: list[tuple[RuntimeWorkLane, float]] = []
    ctrl.runtime_work_supervisor = SimpleNamespace(
        notify_lane_after=lambda lane, delay: scheduled_rechecks.append((lane, delay)),
    )
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    def _fail_wake_claim(*_args, **_kwargs):
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_claim_fifo_batch_in_transaction", _fail_wake_claim)

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for wake error",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="wake err p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="wake err p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during wake error fallback ({mode}): {loop_writers._totals}"
    )
    assert started_turns == []
    assert published.count(("queue.updated", {"session_id": session_id})) == 1
    assert admit_res.queue_update_published is True
    assert (RuntimeWorkLane.SESSION_DELIVERIES, 1.0) in scheduled_rechecks
    if mode == "promote_fifo":
        assert admit_res.state == "refused" and admit_res.reason == "claim_lost"
    else:
        assert admit_res.state == "queued" and admit_res.turn_id is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, session_id) is None
        head = delivery_store.ordering_head(conn, session_id)
    assert head is not None and head["state"] == "queued"


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_competing_sender_claims_compensated_delivery_before_wake_returns_live_claimed_state(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """[P2-B] When sender A loses its generation, compensates back to queued, and waiting
    sender B acquires _session_delivery_lock first and claims both A and B in one FIFO Turn,
    sender A reloads its live row and returns claimed + B's turn_id with zero stale queue.updated."""
    tmp_path, engine = isolated_admit_census
    session_id = f"ses_competing_b_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="sender A queued",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=5.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req_a = DeliveryRequest(session_id=session_id, priority="p1", content="sender A p1")
        elif mode == "p3":
            req_a = DeliveryRequest(session_id=session_id, priority="p3", content="sender A p3")
        else:
            req_a = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        task_a = asyncio.create_task(manager.deliver(req_a, context=_context(session_id, backend="codex")))
        assert await asyncio.to_thread(entered.wait, 5.0)

        # Sender B queues directly behind A on _session_delivery_lock while A is still inside its tx.
        sender_b_waiting = _observe_contended_delivery_lock(monkeypatch, manager, session_id)
        task_b = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p3", content="sender B"),
                context=_context(session_id, backend="codex"),
            )
        )
        await asyncio.wait_for(sender_b_waiting.wait(), timeout=5.0)
        assert not task_b.done()

        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=5.0)

    loop_writers._totals.clear()
    res_a, res_b = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during competing sender wake ({mode}): {loop_writers._totals}"
    )
    assert len(started_turns) == 1
    winning_turn_id = started_turns[0]
    assert res_a.state == "claimed"
    assert res_a.turn_id == winning_turn_id
    assert res_b.state == "claimed"
    assert res_b.turn_id == winning_turn_id
    assert ("queue.updated", {"session_id": session_id}) not in published
    with engine.connect() as conn:
        batch = delivery_store.initial_deliveries_for_turn(conn, winning_turn_id)
    assert [str(row["id"]) for row in batch] == [str(res_a.delivery_id), str(res_b.delivery_id)]


def test_failed_compensation_with_pinned_retired_identity_schedules_delivery_recovery_recheck(
    isolated_admit_census,
    monkeypatch,
) -> None:
    """[P3] When compensation fails and the retired runtime identity is still pinned,
    preserve turn_id without launching or emitting queue.updated, and schedule a bounded
    supervisor delivery-lane recheck so recovery does not wait for the 30s periodic scan."""
    from sqlalchemy.exc import OperationalError

    from core.runtime_work import RuntimeWorkLane

    tmp_path, engine = isolated_admit_census
    session_id = "ses_comp_fail_pinned"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    scheduled_rechecks: list[tuple[RuntimeWorkLane, float]] = []
    ctrl.runtime_work_supervisor = SimpleNamespace(
        notify_lane_after=lambda lane, delay: scheduled_rechecks.append((lane, delay)),
    )
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    def _fail_compensation_write(*_args, **_kwargs):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_write_terminal_snapshot", _fail_compensation_write)

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        admit_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id=session_id, priority="p1", content="pinned comp fail"),
                context=_context(session_id, backend="codex"),
            )
        )
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}
    assert admit_res.state == "claimed"
    assert admit_res.turn_id is not None
    assert started_turns == []
    assert ("queue.updated", {"session_id": session_id}) not in published
    assert scheduled_rechecks == [(RuntimeWorkLane.SESSION_DELIVERIES, 1.0)]


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_wake_launch_sqlite_error_preserves_committed_turn_receipt_and_schedules_recovery(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """A transient SQLite error inside _start_persisted_turn (e.g. _read_start_owner)
    during the optional wake must not escape to callers: return the live committed Turn
    receipt, emit no stale queue.updated, and schedule a delivery recovery recheck."""
    from sqlalchemy.exc import OperationalError

    from core.runtime_work import RuntimeWorkLane

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_wake_launch_err_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    scheduled_rechecks: list[tuple[RuntimeWorkLane, float]] = []
    ctrl.runtime_work_supervisor = SimpleNamespace(
        notify_lane_after=lambda lane, delay: scheduled_rechecks.append((lane, delay)),
    )
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    def _fail_read_start_owner(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_read_start_owner", _fail_read_start_owner)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for wake launch error",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    claimed_turn_ids: list[str] = []
    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if result is not None and "turn" in result:
            claimed_turn_ids.append(str(result["turn"]["id"]))
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="wake launch err p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="wake launch err p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during wake launch error ({mode}): {loop_writers._totals}"
    )
    assert len(claimed_turn_ids) == 2
    retired_turn_id, fresh_turn_id = claimed_turn_ids
    assert admit_res.state == "claimed"
    assert admit_res.turn_id == fresh_turn_id
    assert admit_res.turn_id != retired_turn_id
    assert ("queue.updated", {"session_id": session_id}) not in published
    assert (RuntimeWorkLane.SESSION_DELIVERIES, 1.0) in scheduled_rechecks


@pytest.mark.parametrize("mode", ["p3", "p1"])
def test_wake_starting_older_separate_segment_never_fabricates_turn_id_on_reload_failure(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """When post-compensation wake launches an older separate FIFO segment (T_old) leaving
    the new Delivery still queued, a transient failure on the final reload must NOT fabricate
    a claimed receipt carrying T_old: return queued with turn_id=None and emit queue.updated."""
    from sqlalchemy.exc import OperationalError

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_older_seg_reload_fail_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    older_head = _reserve_delivery(
        engine,
        session_id=session_id,
        scope_id=None,
        text="older separate segment",
        priority="p3",
        state="queued",
        native_message_id="nat_older_head_1",
    )

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    def _fail_reload(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_committed_delivery_result", _fail_reload)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch
    paused_once = False

    def _paused_claim(*args, **kwargs):
        nonlocal paused_once
        result = real_claim(*args, **kwargs)
        if not paused_once:
            paused_once = True
            entered.set()
            assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        req = DeliveryRequest(
            session_id=session_id,
            priority=mode,
            content=f"newer {mode} input",
            native_message_id=f"nat_newer_{mode}",
        )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during older-segment wake reload failure ({mode}): {loop_writers._totals}"
    )
    assert len(started_turns) == 1
    older_turn_id = started_turns[0]
    assert admit_res.delivery_id != older_head["id"]
    assert admit_res.state == "queued"
    assert admit_res.turn_id is None
    assert admit_res.turn_id != older_turn_id
    assert admit_res.queue_update_published is True
    assert published.count(("queue.updated", {"session_id": session_id})) == 1
    with engine.connect() as conn:
        older_row = delivery_store.get_delivery(conn, str(older_head["id"]))
        newer_row = delivery_store.get_delivery(conn, str(admit_res.delivery_id))
    assert older_row is not None and older_row["state"] == "claimed" and older_row["turn_id"] == older_turn_id
    assert newer_row is not None and newer_row["state"] == "queued" and newer_row["turn_id"] is None


@pytest.mark.parametrize("mode", ["p1", "p3", "promote_fifo"])
def test_failed_compensation_recovery_reload_error_preserves_launched_turn_receipt(
    isolated_admit_census,
    monkeypatch,
    mode: str,
) -> None:
    """After failed compensation followed by successful off-loop idle recovery, a transient
    store error on the post-launch reload must NOT escape after the Turn already launched:
    return the durable claimed + turn_id receipt cleanly with zero controller-loop writes."""
    from sqlalchemy.exc import OperationalError

    tmp_path, engine = isolated_admit_census
    session_id = f"ses_rec_reload_fail_{mode}"
    _seed_session(engine, session_id, backend="codex", workdir=str(tmp_path))

    ctrl = _minimal_controller()
    manager, registry, identity = _make_manager(ctrl, backend="codex", with_activation=True)
    assert registry is not None and identity is not None
    current_identity = [identity]
    ctrl.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )

    started_turns: list[str] = []

    async def _fake_start(turn_id: str, *, context=None, **_kwargs) -> bool:
        started_turns.append(turn_id)
        return True

    monkeypatch.setattr(manager, "_start_persisted_turn", _fake_start)

    def _fail_compensation_write(*_args, **_kwargs):
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_write_terminal_snapshot", _fail_compensation_write)

    def _fail_reload(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    monkeypatch.setattr(manager, "_committed_delivery_result", _fail_reload)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda name, payload: published.append((name, dict(payload or {}))),
    )

    queued_id: str | None = None
    if mode == "promote_fifo":
        queued_row = _reserve_delivery(
            engine,
            session_id=session_id,
            scope_id=None,
            text="queued for rec reload fail",
            priority="p3",
            state="queued",
        )
        queued_id = str(queued_row["id"])

    entered = threading.Event()
    release = threading.Event()
    real_claim = manager._claim_start_batch

    def _paused_claim(*args, **kwargs):
        result = real_claim(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=2.0)
        return result

    monkeypatch.setattr(manager, "_claim_start_batch", _paused_claim)

    async def _exercise():
        if mode == "p1":
            req = DeliveryRequest(session_id=session_id, priority="p1", content="rec reload fail p1")
        elif mode == "p3":
            req = DeliveryRequest(session_id=session_id, priority="p3", content="rec reload fail p3")
        else:
            req = DeliveryRequest(
                session_id=session_id,
                priority="p1",
                content=None,
                expected_delivery_id=queued_id,
            )
        admit_task = asyncio.create_task(manager.deliver(req, context=_context(session_id, backend="codex")))
        await asyncio.to_thread(entered.wait, 2.0)
        assert registry.retire_if_current(identity, lambda: True) is True
        current_identity[0] = None
        release.set()
        return await asyncio.wait_for(admit_task, timeout=2.0)

    loop_writers._totals.clear()
    admit_res = asyncio.run(_exercise())

    assert loop_writers._totals == {}, (
        f"Unexpected loop writes during post-recovery reload error ({mode}): {loop_writers._totals}"
    )
    assert len(started_turns) == 1
    assert admit_res.state == "claimed"
    assert admit_res.turn_id == started_turns[0]
    assert ("queue.updated", {"session_id": session_id}) not in published


