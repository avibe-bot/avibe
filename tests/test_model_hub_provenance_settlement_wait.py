"""Focused regression tests for Model Hub provenance settlement waiting.

Protects the post-#5548 timing boundary where terminal delivery becomes visible
while off-loop durable terminal persistence yields before ``_settle_model_hub_turn``
publishes exact turn provenance into ``BoundedProvenanceStore``.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.handlers.model_hub import provenance as provenance_mod
from core.handlers.model_hub.provenance import (
    PROVENANCE_SETTLEMENT_WAIT_SECONDS,
    BoundedProvenanceStore,
    TurnCorrelationRegistry,
)
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.service_usage_probe import _ModelHubUsageAndProbeMixin
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from core.session_turns import SessionTurnManager, _TERMINAL_RESULT_LATCH_KEY
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_resolution import _service
from tests.test_model_hub_routing_modes import _sparse_config


def _in_memory_service(
    known_turn: dict[str, tuple[str, str | None]],
) -> tuple[_ModelHubUsageAndProbeMixin, TurnCorrelationRegistry, list[dict]]:
    records: list[dict] = []
    store = BoundedProvenanceStore(None)  # type: ignore[arg-type]
    store._read = lambda: records.copy()  # type: ignore[method-assign]
    store._write = lambda rows: records.__setitem__(slice(None), rows)  # type: ignore[method-assign]
    registry = TurnCorrelationRegistry(store)
    service = _ModelHubUsageAndProbeMixin()
    service.provenance = store
    service.correlation = registry
    service._known_turn = lambda turn_id: known_turn.get(turn_id, (None, None))  # type: ignore[method-assign]
    return service, registry, records


def _record_served_hub_trace(
    registry: TurnCorrelationRegistry,
    turn_id: str,
    *,
    backend: str = "claude",
    scope: str = "proc",
) -> None:
    token = registry.credentials(backend, scope, turn_id)
    assert (
        registry.begin_gateway_request(
            backend=backend,
            token=token,
            requested_model_id="claude-opus-5",
        )
        == turn_id
    )
    registry.begin_attempt(
        turn_id,
        source_id="src_hub01",
        resolved_model_id="gpt-6-astra",
        channel="hub",
        via_mapping=True,
    )
    registry.finish_attempt(
        turn_id,
        outcome=SimpleNamespace(stream_started=True, response_correlation_ids=()),
        decision=SimpleNamespace(action="return", error_code=None),
    )


def _wire_session_turn_manager(
    registry: TurnCorrelationRegistry,
    *,
    session_id: str,
    turn_id: str,
) -> tuple[SessionTurnManager, SimpleNamespace]:
    runtime = SimpleNamespace(
        mark_turn_finishing=registry.mark_turn_finishing,
        settle_turn=lambda tid, *, settled_by, ts, mode=None: registry.settle(
            tid, settled_by=settled_by, ts=ts
        ),
    )
    controller = SimpleNamespace(
        model_hub_runtime=runtime,
        _session_id_from_context=lambda _ctx: session_id,
    )
    manager = SessionTurnManager()
    manager.controller = controller
    manager.in_flight = {
        session_id: SimpleNamespace(
            logical_turn_id=turn_id,
            task=asyncio.current_task(),
            cancel_settled_by=None,
            finishing=False,
            terminal_is_error=False,
        )
    }
    manager._pending_terminals = {}
    manager._pop_context_flag = lambda *_a: True
    manager._end_show_checkpoint = lambda *_a: None
    manager._durable_schema_available = lambda: True
    manager._sqlite_engine = lambda: SimpleNamespace(connect=contextlib.nullcontext)
    manager.get_turn_sink = lambda _k: {"settled_by": SETTLED_BY_TERMINAL_RESULT}
    manager._join_pending_native_start = AsyncMock()
    manager.TERMINAL_WRITE_RETRY_SECONDS = 1
    manager._terminalize_durable_turn = lambda *_a, **_kw: {"changed": True}
    return manager, runtime


def test_5548_off_loop_delivery_race_waits_for_settlement_and_returns_served() -> None:
    """Reproduces the exact #5548 off-loop persistence window via RPC and SessionTurnManager."""

    async def run() -> None:
        turn_id = "turn_5548_race"
        service, registry, records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id)
        manager, _runtime = _wire_session_turn_manager(
            registry, session_id="ses_race", turn_id=turn_id
        )
        persistence_started = asyncio.Event()
        release_persistence = asyncio.Event()

        async def off_loop_worker(*_a, **_kw) -> dict[str, bool]:
            persistence_started.set()
            await release_persistence.wait()
            manager._pending_terminals.pop(turn_id, None)
            return {"changed": True}

        manager._terminalize_durable_turn_async = off_loop_worker  # type: ignore[method-assign]

        context = SimpleNamespace(
            platform_specific={
                "turn_token": turn_id,
                _TERMINAL_RESULT_LATCH_KEY: {
                    "session_id": "ses_race",
                    "logical_turn_id": turn_id,
                    "settled_by": SETTLED_BY_TERMINAL_RESULT,
                },
            }
        )
        # Delivery completes and schedules off-loop terminal persistence before runner settles Hub.
        manager.on_terminal_delivery_complete(context)
        assert registry._traces[turn_id].finishing is True

        # Start two concurrent RPC readers while the runner is yielding inside _join_terminal_cleanup.
        reader_a = asyncio.create_task(
            dispatch_model_hub_rpc(service, "get_turn_provenance", {"turn_id": turn_id})
        )
        reader_b = asyncio.create_task(
            dispatch_model_hub_rpc(service, "get_turn_provenance", {"turn_id": turn_id})
        )
        await persistence_started.wait()
        await asyncio.sleep(0)

        # Readers are parked event-driven awaiting settlement (no speculative record yet).
        assert not reader_a.done()
        assert not reader_b.done()
        assert records == []
        assert len(registry._settlement_waiters.get(turn_id, ())) == 2

        # Allow off-loop durable write to finish, join it, then settle Hub provenance (#2735 order).
        release_persistence.set()
        await manager._join_terminal_cleanup(turn_id)
        assert records == []
        assert not reader_a.done()

        registry.settle(
            turn_id,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )

        result_a, result_b = await asyncio.gather(reader_a, reader_b)
        assert result_a["outcome"] == "served"
        assert result_a["served"]["source_id"] == "src_hub01"
        assert result_a == result_b
        assert len(records) == 1
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_on_terminal_result_marks_finishing_before_delivery_yields() -> None:
    """Latching terminal result before message persistence/indicator cleanup closes the early read gap."""

    async def run() -> None:
        turn_id = "turn_latch_early"
        service, registry, _records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id)
        manager, _runtime = _wire_session_turn_manager(
            registry, session_id="ses_latch", turn_id=turn_id
        )
        manager.is_active_emit = lambda _ctx: True  # type: ignore[method-assign]
        context = SimpleNamespace(platform_specific={"turn_token": turn_id})

        assert registry._traces[turn_id].finishing is False
        manager.on_terminal_result(
            context,
            is_error=False,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
        )
        assert registry._traces[turn_id].finishing is True

        reader = asyncio.create_task(
            service.get_turn_provenance_async(turn_id, settlement_wait_seconds=2.0)
        )
        await asyncio.sleep(0)
        assert not reader.done()

        registry.settle(
            turn_id,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )
        record = await reader
        assert record["outcome"] == "served"
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_ambiguous_finishing_trace_wakes_immediately_and_preserves_409() -> None:
    """When settle() discards an ambiguous trace without writing, waiters wake immediately with exact 409."""

    async def run() -> None:
        turn_id = "turn_ambiguous"
        service, registry, records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id)
        registry._traces[turn_id].ambiguous = True
        registry.mark_turn_finishing(turn_id)

        started = time.monotonic()
        reader = asyncio.create_task(
            service.get_turn_provenance_async(turn_id, settlement_wait_seconds=5.0)
        )
        await asyncio.sleep(0)
        assert not reader.done()

        registry.settle(
            turn_id,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )

        with pytest.raises(ModelHubError) as exc_info:
            await reader
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert exc_info.value.code == "provenance_unavailable"
        assert exc_info.value.status == 409
        assert exc_info.value.detail == "models.provenance.attribution_ambiguous"
        assert records == []
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_running_turn_not_finishing_returns_409_immediately() -> None:
    """A mid-stream running turn (finishing=False) must never wait for settlement_wait_seconds."""

    async def run() -> None:
        turn_id = "turn_running"
        service, registry, _records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id)
        assert registry._traces[turn_id].finishing is False

        started = time.monotonic()
        with pytest.raises(ModelHubError) as exc_info:
            await service.get_turn_provenance_async(turn_id, settlement_wait_seconds=5.0)
        elapsed = time.monotonic() - started

        assert elapsed < 0.25
        assert exc_info.value.code == "provenance_unavailable"
        assert exc_info.value.status == 409
        assert exc_info.value.detail == "models.provenance.attribution_ambiguous"
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_direct_and_unknown_turns_return_immediately_with_exact_errors() -> None:
    """Direct mode and unknown turns have no finishing trace and return 409/404 in 0 ms."""

    async def run() -> None:
        service, registry, _records = _in_memory_service(
            {"turn_direct": ("claude", "direct")}
        )

        started = time.monotonic()
        with pytest.raises(ModelHubError) as direct_exc:
            await service.get_turn_provenance_async(
                "turn_direct", settlement_wait_seconds=5.0
            )
        assert time.monotonic() - started < 0.25
        assert direct_exc.value.code == "provenance_unavailable"
        assert direct_exc.value.status == 409
        assert direct_exc.value.detail == "models.provenance.direct_mode"

        started = time.monotonic()
        with pytest.raises(ModelHubError) as unknown_exc:
            await service.get_turn_provenance_async(
                "turn_unknown", settlement_wait_seconds=5.0
            )
        assert time.monotonic() - started < 0.25
        assert unknown_exc.value.code == "turn_not_found"
        assert unknown_exc.value.status == 404
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_timeout_cancellation_and_store_error_clean_up_waiters_without_leaks() -> None:
    """Timeout, caller cancellation, and store.put errors preserve contracts and leak zero waiters."""

    async def run() -> None:
        # 1. Timeout preserves 409 absence contract and cleans up waiter list.
        turn_timeout = "turn_timeout"
        service, registry, _records = _in_memory_service(
            {
                turn_timeout: ("claude", None),
                "turn_cancel": ("claude", None),
                "turn_put_error": ("claude", None),
            }
        )
        _record_served_hub_trace(registry, turn_timeout)
        registry.mark_turn_finishing(turn_timeout)

        with pytest.raises(ModelHubError) as timeout_exc:
            await service.get_turn_provenance_async(
                turn_timeout, settlement_wait_seconds=0.02
            )
        assert timeout_exc.value.code == "provenance_unavailable"
        assert timeout_exc.value.status == 409
        assert timeout_exc.value.detail == "models.provenance.attribution_ambiguous"
        assert turn_timeout not in registry._settlement_waiters

        # 2. Cancelling one waiter removes only that entry; peer waiter still wakes on settle().
        _record_served_hub_trace(registry, "turn_cancel", scope="proc_cancel")
        registry.mark_turn_finishing("turn_cancel")
        waiter_cancel = asyncio.create_task(
            service.get_turn_provenance_async("turn_cancel", settlement_wait_seconds=5.0)
        )
        waiter_keep = asyncio.create_task(
            service.get_turn_provenance_async("turn_cancel", settlement_wait_seconds=5.0)
        )
        await asyncio.sleep(0)
        assert len(registry._settlement_waiters.get("turn_cancel", ())) == 2

        waiter_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_cancel
        assert len(registry._settlement_waiters.get("turn_cancel", ())) == 1

        registry.settle(
            "turn_cancel",
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )
        kept_record = await waiter_keep
        assert kept_record["outcome"] == "served"
        assert "turn_cancel" not in registry._settlement_waiters

        # 3. Exception raised by store.put still wakes waiting callers immediately.
        _record_served_hub_trace(registry, "turn_put_error", scope="proc_err")
        registry.mark_turn_finishing("turn_put_error")
        original_put = registry.store.put

        def failing_put(_record: dict) -> None:
            raise OSError("disk full")

        registry.store.put = failing_put  # type: ignore[method-assign]
        started = time.monotonic()
        waiter_err = asyncio.create_task(
            service.get_turn_provenance_async(
                "turn_put_error", settlement_wait_seconds=5.0
            )
        )
        await asyncio.sleep(0)
        with pytest.raises(OSError, match="disk full"):
            registry.settle(
                "turn_put_error",
                settled_by=SETTLED_BY_TERMINAL_RESULT,
                ts="2026-12-16T00:00:00Z",
            )
        registry.store.put = original_put  # type: ignore[method-assign]
        with pytest.raises(ModelHubError) as err_exc:
            await waiter_err
        assert time.monotonic() - started < 1.0
        assert err_exc.value.status == 409
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_cross_thread_settle_wakes_async_waiter_via_call_soon_threadsafe() -> None:
    """settle() invoked from a worker thread cleanly wakes an event-loop waiter."""

    async def run() -> None:
        turn_id = "turn_cross_thread"
        service, registry, _records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id)
        registry.mark_turn_finishing(turn_id)

        reader = asyncio.create_task(
            service.get_turn_provenance_async(turn_id, settlement_wait_seconds=5.0)
        )
        await asyncio.sleep(0)
        assert not reader.done()

        settled_from_worker = threading.Event()

        def worker() -> None:
            registry.settle(
                turn_id,
                settled_by=SETTLED_BY_TERMINAL_RESULT,
                ts="2026-12-16T00:00:00Z",
            )
            settled_from_worker.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        record = await reader
        thread.join(timeout=2.0)

        assert settled_from_worker.is_set()
        assert record["outcome"] == "served"
        assert record["turn_id"] == turn_id
        assert registry._settlement_waiters == {}

    asyncio.run(run())


def test_runtime_gateway_and_service_wire_correlation_end_to_end(tmp_path) -> None:
    """Real ModelHubService + ModelHubTurnGateway + ModelHubRuntimeRouter wire correlation end-to-end."""

    async def run() -> None:
        service, _store, _adapter = _service(tmp_path, _sparse_config())
        gateway = ModelHubTurnGateway(service)
        runtime = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        assert service.correlation is gateway.correlation

        turn_id = "turn_wired_e2e"
        service._known_turn = lambda tid: ("claude", None) if tid == turn_id else (None, None)  # type: ignore[method-assign]
        _record_served_hub_trace(gateway.correlation, turn_id)
        runtime.mark_turn_finishing(turn_id)

        reader = asyncio.create_task(
            dispatch_model_hub_rpc(service, "get_turn_provenance", {"turn_id": turn_id})
        )
        await asyncio.sleep(0)
        assert not reader.done()

        pending = runtime.settle_turn(
            turn_id,
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
            mode=None,
        )
        if pending is not None:
            await pending
        record = await reader
        assert record["outcome"] == "served"
        assert record["turn_id"] == turn_id

        # Closing the gateway also wakes any stranded finishing waiter instead of hanging.
        stranded_turn = "turn_shutdown_stranded"
        service._known_turn = lambda tid: ("claude", None) if tid == stranded_turn else (None, None)  # type: ignore[method-assign]
        _record_served_hub_trace(gateway.correlation, stranded_turn)
        gateway.correlation.close_turn_admission(
            stranded_turn, settled_by=SETTLED_BY_TERMINAL_RESULT
        )
        assert gateway.correlation._traces[stranded_turn].finishing is True

        started = time.monotonic()
        stranded_reader = asyncio.create_task(
            service.get_turn_provenance_async(
                stranded_turn, settlement_wait_seconds=5.0
            )
        )
        await asyncio.sleep(0)
        assert not stranded_reader.done()
        await gateway.close()
        with pytest.raises(ModelHubError) as closed_exc:
            await stranded_reader
        assert time.monotonic() - started < 1.0
        assert closed_exc.value.status == 409
        assert gateway.correlation._settlement_waiters == {}

    asyncio.run(run())


def test_single_off_loop_store_read_on_all_paths() -> None:
    """Every provenance lookup executes exactly one provenance.get off the controller event loop."""

    async def run() -> None:
        loop_thread = threading.current_thread()
        service, registry, _records = _in_memory_service(
            {
                "turn_direct": ("claude", "direct"),
                "turn_running": ("claude", None),
                "turn_settled": ("claude", None),
                "turn_finishing": ("claude", None),
            }
        )
        _record_served_hub_trace(registry, "turn_running", scope="proc_run")
        _record_served_hub_trace(registry, "turn_settled", scope="proc_settled")
        registry.settle(
            "turn_settled",
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )
        _record_served_hub_trace(registry, "turn_finishing", scope="proc_fin")
        registry.mark_turn_finishing("turn_finishing")

        get_threads: list[threading.Thread] = []
        known_threads: list[threading.Thread] = []
        original_get = service.provenance.get
        original_known = service._known_turn

        def counted_get(tid: str):
            get_threads.append(threading.current_thread())
            return original_get(tid)

        def counted_known(tid: str):
            known_threads.append(threading.current_thread())
            return original_known(tid)

        service.provenance.get = counted_get  # type: ignore[method-assign]
        service._known_turn = counted_known  # type: ignore[method-assign]

        # 1. Unknown turn: 1 off-loop provenance.get + 1 off-loop _known_turn.
        with pytest.raises(ModelHubError) as exc_unknown:
            await service.get_turn_provenance_async("turn_unknown", settlement_wait_seconds=5.0)
        assert exc_unknown.value.status == 404
        assert len(get_threads) == 1 and get_threads[0] is not loop_thread
        assert len(known_threads) == 1 and known_threads[0] is not loop_thread

        # 2. Direct turn: 1 off-loop provenance.get + 1 off-loop _known_turn.
        get_threads.clear()
        known_threads.clear()
        with pytest.raises(ModelHubError) as exc_direct:
            await service.get_turn_provenance_async("turn_direct", settlement_wait_seconds=5.0)
        assert exc_direct.value.status == 409
        assert exc_direct.value.detail == "models.provenance.direct_mode"
        assert len(get_threads) == 1 and get_threads[0] is not loop_thread
        assert len(known_threads) == 1 and known_threads[0] is not loop_thread

        # 3. Mid-stream running turn (finishing=False): 1 off-loop provenance.get + 1 off-loop _known_turn.
        get_threads.clear()
        known_threads.clear()
        with pytest.raises(ModelHubError) as exc_running:
            await service.get_turn_provenance_async("turn_running", settlement_wait_seconds=5.0)
        assert exc_running.value.status == 409
        assert len(get_threads) == 1 and get_threads[0] is not loop_thread
        assert len(known_threads) == 1 and known_threads[0] is not loop_thread

        # 4. Already-settled turn: 1 off-loop provenance.get, 0 _known_turn.
        get_threads.clear()
        known_threads.clear()
        settled = await service.get_turn_provenance_async("turn_settled", settlement_wait_seconds=5.0)
        assert settled["outcome"] == "served"
        assert len(get_threads) == 1 and get_threads[0] is not loop_thread
        assert known_threads == []

        # 5. Finishing turn: 0 reads while waiting, then 1 off-loop provenance.get after settle().
        get_threads.clear()
        known_threads.clear()
        reader = asyncio.create_task(
            service.get_turn_provenance_async("turn_finishing", settlement_wait_seconds=5.0)
        )
        await asyncio.sleep(0)
        assert not reader.done()
        assert get_threads == []
        registry.settle(
            "turn_finishing",
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            ts="2026-12-16T00:00:00Z",
        )
        record = await reader
        assert record["outcome"] == "served"
        assert len(get_threads) == 1 and get_threads[0] is not loop_thread
        assert known_threads == []

    asyncio.run(run())


def test_stuck_finishing_trace_deadline_is_stamped_once_and_never_stalls_future_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsettled finishing trace stamps one monotonic deadline; expired lookups return 409 in 0 ms."""

    now = [100.0]
    monkeypatch.setattr(provenance_mod, "_monotonic", lambda: now[0])

    async def run() -> None:
        turn_id = "turn_stuck_finishing"
        service, registry, _records = _in_memory_service({turn_id: ("claude", None)})
        _record_served_hub_trace(registry, turn_id, scope="proc_stuck")

        registry.mark_turn_finishing(turn_id)
        expected_deadline = 100.0 + PROVENANCE_SETTLEMENT_WAIT_SECONDS
        assert registry._traces[turn_id].finishing is True
        assert registry._traces[turn_id].finishing_deadline == expected_deadline

        # Repeat finishing / admission-close marks never extend the stamped deadline.
        now[0] = 100.5
        registry.mark_turn_finishing(turn_id)
        registry.close_turn_admission(turn_id, settled_by=SETTLED_BY_TERMINAL_RESULT)
        assert registry._traces[turn_id].finishing_deadline == expected_deadline

        # A shorter caller timeout times out without clearing the turn's deadline.
        with pytest.raises(ModelHubError) as short_exc:
            await service.get_turn_provenance_async(turn_id, settlement_wait_seconds=0.02)
        assert short_exc.value.status == 409
        assert registry._traces[turn_id].finishing_deadline == expected_deadline
        assert registry._settlement_waiters == {}

        # Once the per-turn deadline elapses, subsequent reads return 409 immediately in 0 ms.
        now[0] = expected_deadline + 0.01
        for _ in range(3):
            started = time.monotonic()
            with pytest.raises(ModelHubError) as expired_exc:
                await service.get_turn_provenance_async(turn_id, settlement_wait_seconds=5.0)
            assert time.monotonic() - started < 0.25
            assert expired_exc.value.code == "provenance_unavailable"
            assert expired_exc.value.status == 409
            assert expired_exc.value.detail == "models.provenance.attribution_ambiguous"
            assert registry._settlement_waiters == {}

    asyncio.run(run())
