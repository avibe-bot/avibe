"""Tests for bounded on-demand GC census trigger and internal diagnostic route."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from core import gc_census, internal_server, loop_watchdog
from core.loop_watchdog import EventLoopWatchdog


def test_on_demand_census_succeeds_with_open_streams_and_early_uptime(caplog, monkeypatch) -> None:
    """On-demand census must fire even while streams are open and uptime < 7200s."""
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    now = [100.0]
    watchdog = EventLoopWatchdog(SimpleNamespace(), monotonic=lambda: now[0])
    watchdog._freeze_state = "armed"
    monkeypatch.setattr(loop_watchdog, "_active_requests", 3)

    ctrl = SimpleNamespace(config={"k": [1, 2]})
    snapshot = [ctrl, ctrl.config, ctrl.config["k"]]
    monkeypatch.setattr(gc_census.gc, "get_objects", lambda: snapshot)

    now[0] = 112.5
    result = watchdog.sample_census_now(ctrl)

    assert result["ok"] is True
    report = result["report"]
    assert report["trigger"] == "on_demand"
    assert report["open_streams"] == 3
    assert report["freeze_state"] == "armed"
    assert report["sample_uptime_s"] == 12.5
    assert isinstance(report["elapsed_ms"], float) and report["elapsed_ms"] >= 0.0
    assert report["total"] == len(snapshot)
    assert report["owners"]["config"] == 2
    assert watchdog._census_claimed is False
    assert watchdog._census_due is False

    census_logs = [
        record.getMessage()
        for record in caplog.records
        if record.name == "core.loop_watchdog" and record.getMessage().startswith("GC census: ")
    ]
    assert len(census_logs) == 1
    logged = json.loads(census_logs[0].removeprefix("GC census: "))
    assert logged == json.loads(json.dumps(report))


def test_on_demand_census_single_flight_rejects_concurrent_caller_as_busy(monkeypatch) -> None:
    """Only one on-demand census may run at a time; overlapping callers get busy immediately."""
    watchdog = EventLoopWatchdog(SimpleNamespace())
    entered = threading.Event()
    release = threading.Event()
    calls: list[dict[str, object]] = []

    def slow_sample(_controller, **trigger):
        calls.append(trigger)
        entered.set()
        assert release.wait(timeout=5.0)
        return {"total": 1, **trigger, "elapsed_ms": 1.0}

    monkeypatch.setattr(gc_census, "sample_controller", slow_sample)

    first_result: list[dict[str, object]] = []
    worker = threading.Thread(target=lambda: first_result.append(watchdog.sample_census_now(SimpleNamespace())))
    worker.start()
    try:
        assert entered.wait(timeout=5.0)
        second = watchdog.sample_census_now(SimpleNamespace())
        assert second == {"ok": False, "reason": "busy"}
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert len(calls) == 1
    assert first_result == [{"ok": True, "report": {"total": 1, "trigger": "on_demand", "open_streams": 0, "freeze_state": "off", "sample_uptime_s": first_result[0]["report"]["sample_uptime_s"], "elapsed_ms": 1.0}}]


def test_on_demand_census_enforces_post_completion_cooldown_and_recovers(monkeypatch) -> None:
    """Cooldown is enforced from completion of the prior scan and clears on exception."""
    now = [500.0]
    watchdog = EventLoopWatchdog(SimpleNamespace(), monotonic=lambda: now[0])
    calls = 0

    def timed_sample(_controller, **trigger):
        nonlocal calls
        calls += 1
        now[0] += 2.0  # simulate 2s scan duration
        return {"total": calls, **trigger, "elapsed_ms": 2000.0}

    monkeypatch.setattr(gc_census, "sample_controller", timed_sample)

    first = watchdog.sample_census_now(SimpleNamespace(), cooldown_seconds=30.0)
    assert first["ok"] is True
    assert first["report"]["sample_uptime_s"] == 0.0
    # Scan finished at t=502.0; 29.0s later (t=531.0) is still within 30.0s cooldown.
    now[0] = 531.0
    cooling = watchdog.sample_census_now(SimpleNamespace(), cooldown_seconds=30.0)
    assert cooling == {"ok": False, "reason": "cooldown", "retry_after_s": 1.0}
    assert calls == 1

    # At t=532.0 (30.0s after completion), the next sample succeeds.
    now[0] = 532.0
    second = watchdog.sample_census_now(SimpleNamespace(), cooldown_seconds=30.0)
    assert second["ok"] is True
    assert second["report"]["total"] == 2
    assert calls == 2

    # A failing scan must release the single-flight lock and not stick as busy.
    now[0] = 600.0

    def boom(_controller, **_trigger):
        raise ValueError("synthetic failure")

    monkeypatch.setattr(gc_census, "sample_controller", boom)
    with pytest.raises(ValueError, match="synthetic failure"):
        watchdog.sample_census_now(SimpleNamespace(), cooldown_seconds=30.0)

    monkeypatch.setattr(gc_census, "sample_controller", timed_sample)
    recovered = watchdog.sample_census_now(SimpleNamespace(), cooldown_seconds=30.0)
    assert recovered["ok"] is True
    assert calls == 3


def test_on_demand_census_preserves_privacy_and_attributes_controller_registries(caplog, monkeypatch) -> None:
    """Dynamic class names and arbitrary strings never leave gc_census; new roots attribute cleanly."""
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    secret_cls = type("secret_customer_cls", (), {})
    secret_obj = secret_cls()

    ctrl = SimpleNamespace()
    scheduled = SimpleNamespace(controller=ctrl, jobs={"secret_job_key": [secret_obj]})
    watches = SimpleNamespace(controller=ctrl, active={"secret_watch_key": ["/Users/private/secret"]})
    mcp = SimpleNamespace(connections={"secret_mcp_key": [1]})
    runtime_work = SimpleNamespace(lanes={"secret_lane_key": [2]})
    session_mgr = SimpleNamespace(sessions={"secret_session_key": [3]})
    im_clients = {"secret_platform_key": SimpleNamespace(token="secret_token_value")}

    ctrl.scheduled_task_service = scheduled
    ctrl.watch_service = watches
    ctrl.mcp_runtime = mcp
    ctrl.runtime_work_supervisor = runtime_work
    ctrl.session_manager = session_mgr
    ctrl.im_clients = im_clients

    snapshot = [
        ctrl,
        scheduled, scheduled.__dict__, scheduled.jobs, scheduled.jobs["secret_job_key"], secret_obj,
        watches, watches.__dict__, watches.active, watches.active["secret_watch_key"],
        mcp, mcp.__dict__, mcp.connections, mcp.connections["secret_mcp_key"],
        runtime_work, runtime_work.__dict__, runtime_work.lanes, runtime_work.lanes["secret_lane_key"],
        session_mgr, session_mgr.__dict__, session_mgr.sessions, session_mgr.sessions["secret_session_key"],
        im_clients, im_clients["secret_platform_key"],
    ]
    monkeypatch.setattr(gc_census.gc, "get_objects", lambda: snapshot)

    watchdog = EventLoopWatchdog(SimpleNamespace())
    result = watchdog.sample_census_now(ctrl)
    assert result["ok"] is True
    report = result["report"]

    for label in ("scheduled_tasks", "watches", "mcp_runtime", "runtime_work", "session_manager", "im_clients"):
        assert report["owners"][label] >= 2, f"expected attributed objects under {label}"
    # Controller backlink must never be attributed.
    assert report["unattributed"] == 1

    allowed_type_labels = set(gc_census._LABELS.values()) | {"other"}
    assert all(label in allowed_type_labels for label, _ in report["types"])

    serialized = json.dumps(result)
    logged = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("GC census: "))
    for forbidden in ("secret", "customer", "/Users/private", "secret_token_value"):
        assert forbidden not in serialized
        assert forbidden not in logged


def test_gc_census_handles_concurrent_mutation_and_slotted_follow_objects(monkeypatch) -> None:
    """Off-loop traversal degrades to truncated=True on concurrent mutation and skips slotted follow objects."""
    class SlottedRuntime:
        __slots__ = ("run",)

        def __init__(self) -> None:
            self.run = []

    module = ModuleType("modules.agents.vibey.agent")
    module._SessionRuntime = SlottedRuntime
    monkeypatch.setitem(sys.modules, module.__name__, module)

    mutating_dict = {"a": [1]}
    slotted = SlottedRuntime()
    ctrl = SimpleNamespace(config=mutating_dict, session_turns=[slotted])
    snapshot = [ctrl, mutating_dict, mutating_dict["a"], ctrl.session_turns, slotted, slotted.run]
    monkeypatch.setattr(gc_census.gc, "get_objects", lambda: snapshot)

    real_get_referents = gc_census.gc.get_referents

    def flaky_get_referents(obj):
        if obj is mutating_dict:
            raise RuntimeError("dictionary changed size during iteration")
        return real_get_referents(obj)

    monkeypatch.setattr(gc_census.gc, "get_referents", flaky_get_referents)
    report = gc_census._counts(ctrl)
    assert report["truncated"] is True
    assert report["owners"]["config"] == 1
    assert report["owners"]["turns"] == 2


def test_internal_diagnostics_gc_census_now_endpoint(monkeypatch) -> None:
    """POST /internal/diagnostics/gc-census-now runs off-loop, enforces cooldown/busy, and 503s without watchdog."""
    async def run() -> None:
        loop_tid = threading.get_ident()
        ctrl = SimpleNamespace(config=SimpleNamespace(), _loop_watchdog=None)
        app = internal_server.create_app(ctrl)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            unavailable = await client.post("/internal/diagnostics/gc-census-now")
            assert unavailable.status_code == 503
            assert unavailable.json() == {"detail": "watchdog_unavailable"}

        now = [200.0]
        watchdog = EventLoopWatchdog(asyncio.get_running_loop(), monotonic=lambda: now[0])
        ctrl._loop_watchdog = watchdog
        monkeypatch.setattr(loop_watchdog, "_active_requests", 2)

        worker_tids: list[int] = []

        def fake_sample(_controller, **trigger):
            worker_tids.append(threading.get_ident())
            return {
                "total": 10,
                "types": [["dict", 4], ["other", 6]],
                "owners": {"config": 2},
                "shared": 0,
                "unattributed": 8,
                "covered": 2,
                "truncated": False,
                **trigger,
                "elapsed_ms": 0.5,
            }

        monkeypatch.setattr(gc_census, "sample_controller", fake_sample)

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            now[0] = 205.0
            resp = await client.post("/internal/diagnostics/gc-census-now")
            assert resp.status_code == 200
            body = resp.json()
            assert body["controller_pid"] == os.getpid()
            assert body["ok"] is True
            assert body["report"]["trigger"] == "on_demand"
            assert body["report"]["open_streams"] == 2
            assert body["report"]["freeze_state"] == "off"
            assert body["report"]["sample_uptime_s"] == 5.0
            assert worker_tids and worker_tids[0] != loop_tid

            # Immediate repeat triggers cooldown cleanly.
            now[0] = 210.0
            cooling = await client.post("/internal/diagnostics/gc-census-now")
            assert cooling.status_code == 200
            assert cooling.json() == {
                "controller_pid": os.getpid(),
                "ok": False,
                "reason": "cooldown",
                "retry_after_s": 25.0,
            }

            # Sibling warm-gc-census route remains intact.
            warm = await client.post("/internal/diagnostics/warm-gc-census")
            assert warm.status_code == 200
            assert warm.json() == {"armed": True, "controller_pid": os.getpid()}

            # While single-flight lock is held, route returns busy cleanly.
            watchdog._census_lock.acquire()
            try:
                busy = await client.post("/internal/diagnostics/gc-census-now")
                assert busy.status_code == 200
                assert busy.json() == {
                    "controller_pid": os.getpid(),
                    "ok": False,
                    "reason": "busy",
                }
            finally:
                watchdog._census_lock.release()

    asyncio.run(run())


def test_on_demand_census_under_gc_freeze_attributes_post_freeze_objects_and_reports_sqlite_pools(
    caplog, monkeypatch, tmp_path
) -> None:
    """On-demand census works after gc.freeze(), includes sqlite_pools integers, and stays privacy-safe."""
    import gc

    from sqlalchemy import create_engine

    from storage import db as sqlite_db

    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    db_path = tmp_path / "private_secret_state.sqlite"
    engine = create_engine(f"sqlite:///{db_path}", pool_size=2, max_overflow=2)
    monkeypatch.setattr(sqlite_db, "_cached_engines", {(db_path, False, False, False): engine})

    ctrl = SimpleNamespace()
    frozen_disp_map: dict[str, object] = {"warm": [0]}
    frozen_turns_list: list[object] = []
    ctrl.message_dispatcher = SimpleNamespace(controller=ctrl, items=frozen_disp_map)
    ctrl.session_turns = SimpleNamespace(controller=ctrl, entries=frozen_turns_list)

    watchdog = EventLoopWatchdog(SimpleNamespace())
    watchdog._freeze_state = "frozen"

    try:
        with engine.connect():
            pass

        gc.collect()
        gc.freeze()
        try:
            post_disp = [10, 20]
            post_turn = [30, 40]
            frozen_disp_map["post"] = post_disp
            frozen_turns_list.append(post_turn)

            result = watchdog.sample_census_now(ctrl, cooldown_seconds=0.0)
            assert result["ok"] is True
            report = result["report"]
            assert report["freeze_state"] == "frozen"
            assert report["owners"]["dispatcher"] == 1
            assert report["owners"]["turns"] == 1
            assert report["covered"] == 2
            assert report["covered"] <= report["total"]
            assert report["unattributed"] == report["total"] - report["covered"]
            assert report["sqlite_pools"] == {
                "cached_engines": 1,
                "writable_engines": 1,
                "readonly_engines": 0,
                "pool_size": 2,
                "checkedin": 1,
                "checkedout": 0,
                "overflow": 0,
            }

            census_logs = [
                record.getMessage()
                for record in caplog.records
                if record.name == "core.loop_watchdog" and record.getMessage().startswith("GC census: ")
            ]
            assert len(census_logs) == 1
            logged = json.loads(census_logs[0].removeprefix("GC census: "))
            assert logged == json.loads(json.dumps(report))
            serialized = json.dumps(result)
            for forbidden in ("private_secret_state", str(tmp_path)):
                assert forbidden not in serialized
                assert forbidden not in census_logs[0]

            # When _cached_engine_lock is held on another thread, census degrades sqlite_pools to None.
            locked = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with sqlite_db._cached_engine_lock:
                    locked.set()
                    release.wait(timeout=5.0)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            try:
                assert locked.wait(timeout=5.0)
                busy_result = watchdog.sample_census_now(ctrl, cooldown_seconds=0.0)
                assert busy_result["ok"] is True
                assert busy_result["report"]["sqlite_pools"] is None
            finally:
                release.set()
                holder.join(timeout=5.0)
        finally:
            gc.unfreeze()
    finally:
        engine.dispose()
