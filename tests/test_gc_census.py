from types import SimpleNamespace

from core import gc_census


def test_opt_in_is_explicit(monkeypatch):
    from core.loop_watchdog import EventLoopWatchdog

    monkeypatch.setenv("AVIBE_DIAGNOSTIC_GC_CENSUS", "1")
    watchdog = EventLoopWatchdog(SimpleNamespace())
    assert watchdog._census is None and watchdog.arm_warm_census(SimpleNamespace())


def test_count_only_private_types_shared_and_unattributed(monkeypatch):
    private = type("sensitive_type_name", (), {})()
    nested = [private]
    first = {"sensitive_value": nested}
    second = [nested]
    ctrl = SimpleNamespace(message_dispatcher=first, config=second)
    snapshot = [first, second, nested, private, ctrl]
    monkeypatch.setattr(gc_census.gc, "get_objects", lambda: snapshot)
    report = gc_census._counts(ctrl)
    assert report["shared"] == 2
    assert report["unattributed"] == 1
    assert report["owners"]["dispatcher"] == report["owners"]["config"] == 1
    assert "sensitive" not in str(report)
    assert sum(count for _, count in report["types"]) == 5


def test_full_container_leaves_no_budget_for_runtime_member(monkeypatch):
    import sys
    from types import ModuleType

    class Runtime:
        pass

    module = ModuleType("modules.agents.vibey.agent")
    module._SessionRuntime = Runtime
    monkeypatch.setitem(sys.modules, module.__name__, module)
    rt = Runtime()
    rt.run = []
    root = {("session",): rt}  # tracked referents include both the key and value
    ctrl = SimpleNamespace(config=root)
    monkeypatch.setattr(gc_census, "_EDGE_LIMIT", 2)
    monkeypatch.setattr(gc_census.gc, "get_objects", lambda: [root, rt, rt.run])
    report = gc_census._counts(ctrl)
    assert report["truncated"] and report["owners"]["config"] == 2
    assert report["unattributed"] == 1


def test_frozen_roots_attribute_post_freeze_objects_without_double_counting_or_looping(monkeypatch):
    import gc
    import sys
    from types import ModuleType

    class SessionRuntime:
        pass

    class Run:
        pass

    class Agent:
        pass

    vibey_mod = ModuleType("modules.agents.vibey.agent")
    vibey_mod._SessionRuntime = SessionRuntime
    vibey_mod._Run = Run
    loop_mod = ModuleType("core.agent_core.agent.loop")
    loop_mod.Agent = Agent
    monkeypatch.setitem(sys.modules, vibey_mod.__name__, vibey_mod)
    monkeypatch.setitem(sys.modules, loop_mod.__name__, loop_mod)

    frozen_rt = SessionRuntime()
    frozen_cycle_a: list[object] = []
    frozen_cycle_b: list[object] = [frozen_cycle_a]
    frozen_cycle_a.append(frozen_cycle_b)
    frozen_disp_map: dict[str, object] = {"cycle": frozen_cycle_a}
    frozen_turns_list: list[object] = []
    frozen_runtimes: dict[str, object] = {"s1": frozen_rt}

    ctrl = SimpleNamespace()
    frozen_dispatcher = SimpleNamespace(controller=ctrl, active=frozen_disp_map)
    frozen_turns = SimpleNamespace(controller=ctrl, queue=frozen_turns_list)
    frozen_vibey = SimpleNamespace(_runtimes=frozen_runtimes)
    ctrl.message_dispatcher = frozen_dispatcher
    ctrl.session_turns = frozen_turns
    ctrl.agent_service = SimpleNamespace(agents={"vibey": frozen_vibey})

    gc.collect()
    gc.freeze()
    try:
        tracked_ids = {id(obj) for obj in gc.get_objects()}
        for frozen_obj in (
            ctrl,
            frozen_dispatcher,
            frozen_turns,
            frozen_disp_map,
            frozen_turns_list,
            frozen_cycle_a,
            frozen_cycle_b,
            frozen_runtimes,
            frozen_rt,
        ):
            assert id(frozen_obj) not in tracked_ids

        # Allocate tracked post-freeze objects and attach them under frozen roots.
        post_disp = [1, 2]
        post_turn = [3, 4]
        post_shared = [5, 6]
        post_unattached = [7, 8]
        post_row = [9]
        post_rows = [post_row]
        post_agent = Agent()
        post_agent._rows = post_rows
        post_run = Run()
        post_run.agent = post_agent

        frozen_disp_map["post"] = post_disp
        frozen_disp_map["shared"] = post_shared
        frozen_turns_list.append(post_turn)
        frozen_turns_list.append(post_shared)
        frozen_rt.run = post_run

        report = gc_census._counts(ctrl)
        assert report["truncated"] is False
        # Only post-freeze tracked objects are counted; frozen roots, containers,
        # cycles, and controller backlinks must never inflate owners or covered.
        assert report["owners"]["dispatcher"] == 1
        assert report["owners"]["turns"] == 1
        assert report["owners"]["vibey_runtimes"] == 4
        assert report["shared"] == 1
        assert report["covered"] == 7
        assert report["covered"] <= report["total"]
        assert report["unattributed"] == report["total"] - report["covered"]
        assert report["unattributed"] >= 1
        assert sum(report["owners"].values()) + report["shared"] == report["covered"]
        assert post_unattached == [7, 8]
    finally:
        gc.unfreeze()


def test_sqlite_pool_counts_aggregates_real_pools_and_degrades_when_busy(tmp_path, monkeypatch, caplog):
    import json
    import logging
    import threading

    from sqlalchemy import create_engine

    from storage import db as sqlite_db

    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    db_path = tmp_path / "secret_customer_vault.sqlite"
    rw_engine = create_engine(f"sqlite:///{db_path}", pool_size=2, max_overflow=2)
    ro_engine = create_engine(f"sqlite:///{db_path}", pool_size=3, max_overflow=2)
    fake_engines = {
        (db_path, False, False, False): rw_engine,
        (db_path, True, False, False): ro_engine,
    }
    monkeypatch.setattr(sqlite_db, "_cached_engines", fake_engines)
    try:
        # Warm 1 read-only connection so ro_engine has 1 checkedin and negative overflow (-2),
        # while checking out 3 writable connections so rw_engine has +1 active overflow.
        with ro_engine.connect():
            pass
        c1 = rw_engine.connect()
        c2 = rw_engine.connect()
        c3 = rw_engine.connect()
        try:
            counts = gc_census._sqlite_pool_counts()
            assert counts == {
                "cached_engines": 2,
                "writable_engines": 1,
                "readonly_engines": 1,
                "pool_size": 5,
                "checkedin": 1,
                "checkedout": 3,
                "overflow": 1,
            }
        finally:
            c3.close()
            c2.close()
            c1.close()

        idle_counts = gc_census._sqlite_pool_counts()
        assert idle_counts == {
            "cached_engines": 2,
            "writable_engines": 1,
            "readonly_engines": 1,
            "pool_size": 5,
            "checkedin": 3,
            "checkedout": 0,
            "overflow": 0,
        }

        # Verify non-blocking degradation when another thread holds _cached_engine_lock.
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
            assert gc_census._sqlite_pool_counts() is None
        finally:
            release.set()
            holder.join(timeout=5.0)

        # Verify sample_controller includes only static keys + integers and leaks no paths.
        ctrl = SimpleNamespace(config={"k": [1]})
        monkeypatch.setattr(gc_census.gc, "get_objects", lambda: [ctrl, ctrl.config, ctrl.config["k"]])
        report = gc_census.sample_controller(ctrl)
        assert report["sqlite_pools"] == idle_counts
        assert all(isinstance(k, str) and type(v) is int for k, v in report["sqlite_pools"].items())
        serialized = json.dumps(report)
        logged = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("GC census: "))
        for forbidden in ("secret_customer_vault", str(tmp_path)):
            assert forbidden not in serialized
            assert forbidden not in logged
    finally:
        rw_engine.dispose()
        ro_engine.dispose()
