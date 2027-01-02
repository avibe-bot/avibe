"""Contracts for service GC threshold tuning and SQLite engine/pool reuse."""

from __future__ import annotations

import asyncio
import gc
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

import main as service_main
from config.v2_sessions import ActivePollInfo, SessionState, SessionsStore
from core.services import agent_graph, agent_run_target, running_agents, session_fork
from storage import agent_session_rows, db as sqlite_db, loop_writers
from storage.migrations import run_migrations
from storage.sessions_service import SQLiteSessionsService, read_session_display_meta
from storage.settings_service import SQLiteSettingsService


def test_configure_service_gc_raises_default_threshold_and_preserves_warm_freeze_baseline() -> None:
    """Fresh CPython startup raises stock defaults (3.10-3.15+) without affecting warm_gc_baseline."""
    repo_root = str(Path(__file__).resolve().parents[1])
    code = (
        "import gc, sys\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "from core.warm_gc_baseline import can_freeze, observe_service_startup\n"
        "import main\n"
        "before = gc.get_threshold()\n"
        "observe_service_startup()\n"
        "changed = main.configure_service_gc()\n"
        "after = gc.get_threshold()\n"
        "assert can_freeze() is True, 'warm freeze baseline broke'\n"
        "if before in {(700, 10, 10), (2000, 10, 10), (2000, 10, 0)}:\n"
        "    expected = (10_000, 10, 0) if before[2] == 0 else (10_000, 10, 10)\n"
        "    assert changed is True\n"
        "    assert after == expected\n"
        "    assert main.configure_service_gc() is False\n"
        "else:\n"
        "    assert changed is False\n"
        "    assert after == before\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True, timeout=20)


def test_service_paces_only_its_own_full_sweeps_after_freeze() -> None:
    """A disposable controller goes through startup, warm-up, freeze and live rollback."""
    repo_root = str(Path(__file__).resolve().parents[1])
    code = f"import sys; sys.path.insert(0, {repo_root!r})\n" + """
import gc
import weakref
import main
from core.loop_watchdog import EventLoopWatchdog, WARM_FREEZE_AFTER_SECONDS
from core.warm_gc_baseline import observe_service_startup

observe_service_startup()
case = sys.argv[1]
if case == 'foreign':
    gc.set_threshold(10_000, 10, 10)
changed = main.configure_service_gc()
cold = gc.get_threshold()
if case == 'foreign':
    assert not changed
elif not changed or cold[2] == 0:
    sys.exit(0)  # no classic service-owned threshold on this interpreter
if case == 'override':
    gc.set_threshold(10_000, 10, 19)
    cold = gc.get_threshold()
clock = [0.0]
w = EventLoopWatchdog(None, monotonic=lambda: clock[0])
assert w.arm_warm_freeze() == 'armed'
clock[0] = WARM_FREEZE_AFTER_SECONDS
gc.callbacks.append(w._gc_callback)
try:
    gc.collect(2)
finally:
    gc.callbacks.remove(w._gc_callback)
assert gc.get_threshold() == cold
w._answer()
assert w.arm_warm_freeze() == 'frozen'
assert gc.get_threshold() == ((10_000, 10, 32) if case in ('owned', 'later') else cold)
class Node:
    pass
node = Node()
node.link = node
ref = weakref.ref(node)
gc.collect(1)
del node
gc.collect(2)
assert ref() is None
if case == 'later':
    gc.set_threshold(10_000, 10, 27)
assert w.rollback_warm_freeze() == 'retired'
assert gc.get_threshold() == ((10_000, 10, 27) if case == 'later' else cold)
"""
    for case in ("owned", "foreign", "override", "later"):
        subprocess.run([sys.executable, "-I", "-c", code, case], check=True, timeout=20)


@pytest.mark.parametrize(
    ("stock_default", "expected_target"),
    [
        ((700, 10, 10), (10_000, 10, 10)),
        ((2000, 10, 10), (10_000, 10, 10)),
        ((2000, 10, 0), (10_000, 10, 0)),
    ],
)
def test_configure_service_gc_tunes_stock_cpython_defaults_and_is_idempotent(
    monkeypatch,
    stock_default: tuple[int, int, int],
    expected_target: tuple[int, int, int],
) -> None:
    """CPython 3.10-3.15+ stock defaults (including incremental-GC gen2=0) are tuned once and preserved."""
    import sysconfig

    monkeypatch.setattr("core.warm_gc_baseline._owns_classic_threshold", False)
    current = stock_default
    calls: list[tuple[int, int, int]] = []

    def _set_threshold(*args: int) -> None:
        nonlocal current
        assert len(args) == 3
        current = (args[0], args[1], args[2])
        calls.append(current)

    monkeypatch.setattr(service_main.sys, "implementation", SimpleNamespace(name="cpython"))
    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 0 if name == "Py_GIL_DISABLED" else None)
    monkeypatch.setattr(service_main.gc, "isenabled", lambda: True)
    monkeypatch.setattr(service_main.gc, "get_threshold", lambda: current)
    monkeypatch.setattr(service_main.gc, "set_threshold", _set_threshold)

    assert service_main.configure_service_gc() is True
    assert calls == [expected_target]
    assert service_main.configure_service_gc() is False
    assert calls == [expected_target]


def test_configure_service_gc_respects_custom_threshold_disabled_gc_free_threaded_and_non_cpython(
    monkeypatch,
) -> None:
    """Already-customized thresholds, disabled GC, free-threaded builds, and non-CPython are never overridden."""
    import sysconfig

    monkeypatch.setattr("core.warm_gc_baseline._owns_classic_threshold", False)
    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(service_main.gc, "set_threshold", lambda *args: calls.append(args))
    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 0 if name == "Py_GIL_DISABLED" else None)

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: True)
    for custom in ((1234, 5, 5), (700, 10, 0), (10_000, 10, 10), (10_000, 10, 0)):
        monkeypatch.setattr(service_main.gc, "get_threshold", lambda _c=custom: _c)
        assert service_main.configure_service_gc() is False
        assert calls == []

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: False)
    for default in ((700, 10, 10), (2000, 10, 10), (2000, 10, 0)):
        monkeypatch.setattr(service_main.gc, "get_threshold", lambda _d=default: _d)
        assert service_main.configure_service_gc() is False
        assert calls == []

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: True)
    monkeypatch.setattr(service_main.gc, "get_threshold", lambda: (2000, 10, 10))
    monkeypatch.setattr(service_main.sys, "implementation", SimpleNamespace(name="pypy"))
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(service_main.sys, "implementation", SimpleNamespace(name="cpython"))
    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 1 if name == "Py_GIL_DISABLED" else None)
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 0 if name == "Py_GIL_DISABLED" else None)
    assert service_main.configure_service_gc() is True
    assert calls == [(10_000, 10, 10)]


@pytest.mark.parametrize(
    ("read_only", "binding_read", "expected_pool_size"),
    [
        (False, False, 4),
        (True, False, 2),
        (True, True, 1),
    ],
)
def test_sqlite_pool_caps_idle_retention_while_burst_overflow_succeeds(
    tmp_path: Path,
    read_only: bool,
    binding_read: bool,
    expected_pool_size: int,
) -> None:
    """Pool sizing (4 rw / 2 ro / 1 binding-read, 16 overflow) handles 16-way bursts and closes surplus connections on checkin."""
    db_path = tmp_path / "pool.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)
    engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=read_only, binding_read=binding_read)
    try:
        assert sqlite_db.SQLITE_POOL_SIZE == 4
        assert sqlite_db.SQLITE_READ_ONLY_POOL_SIZE == 2
        assert sqlite_db.SQLITE_BINDING_READ_POOL_SIZE == 1
        assert sqlite_db.SQLITE_MAX_OVERFLOW == 16
        assert sqlite_db.SQLITE_CACHE_SIZE_PRAGMA == -4096
        assert engine.pool.size() == expected_pool_size
        assert engine.pool._max_overflow == sqlite_db.SQLITE_MAX_OVERFLOW == 16

        physical_connects = 0

        @event.listens_for(engine, "connect")
        def _count_connect(_dbapi_conn, _record) -> None:
            nonlocal physical_connects
            physical_connects += 1

        # 16 concurrent checkouts exceed idle pool_size via overflow without TimeoutError.
        burst_size = 16
        wave_burst = [engine.connect() for _ in range(burst_size)]
        try:
            for conn in wave_burst:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        finally:
            for conn in wave_burst:
                conn.close()
        assert physical_connects == burst_size

        # After burst checkin, overflow connections are closed and retained idle connections stay capped.
        assert engine.pool.checkedin() == expected_pool_size
        assert engine.pool.checkedout() == 0
        assert engine.pool.overflow() <= 0

        # A follow-up wave up to pool_size reuses the warm retained connections with 0 reconnects.
        wave_warm = [engine.connect() for _ in range(expected_pool_size)]
        try:
            for conn in wave_warm:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        finally:
            for conn in wave_warm:
                conn.close()
        assert physical_connects == burst_size
        assert engine.pool.checkedin() == expected_pool_size
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_wal_setup_is_counted_only_when_transitioning_and_re_enables_after_external_delete_mode(
    monkeypatch, tmp_path: Path
) -> None:
    """Already-WAL databases skip PRAGMA journal_mode = WAL on new connects, while external DELETE mode is restored."""
    db_path = tmp_path / "wal.sqlite"
    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()

    first = sqlite_db.create_sqlite_engine(db_path)
    try:
        with first.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
    finally:
        first.dispose()

    def _pragma_writes() -> int:
        return sum(
            int(totals[0])
            for site, totals in loop_writers._totals.items()
            if site and site[0][0].endswith("storage/db.py") and site[0][2] == "_set_sqlite_pragmas"
        )

    assert _pragma_writes() == 1

    # Opening a brand-new engine against the already-WAL DB must not execute a WAL write pragma.
    second = sqlite_db.create_sqlite_engine(db_path)
    try:
        with second.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    finally:
        second.dispose()
    assert _pragma_writes() == 1

    # If an external writer switches the same inode back to DELETE, the next connect restores WAL.
    gc.collect()
    with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
        assert raw.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)

    third = sqlite_db.create_sqlite_engine(db_path)
    try:
        with third.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
    finally:
        third.dispose()
    assert _pragma_writes() == 2


def test_hot_stores_and_services_reuse_cached_engine_without_disposing_it(tmp_path: Path, monkeypatch) -> None:
    """Hot SQLite stores and runtime services share the cached engine and never dispose it on close."""
    db_path = tmp_path / "vibe.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    # Pre-warm the cached RW and RO engines so we can track both allocation and physical reconnects.
    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path)
    ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    with rw_engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1").scalar_one()
    with ro_engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1").scalar_one()

    rw_connects = 0
    ro_connects = 0

    @event.listens_for(rw_engine, "connect")
    def _on_rw_connect(_dbapi_conn, _record) -> None:
        nonlocal rw_connects
        rw_connects += 1

    @event.listens_for(ro_engine, "connect")
    def _on_ro_connect(_dbapi_conn, _record) -> None:
        nonlocal ro_connects
        ro_connects += 1

    allocations: list[object] = []
    real_create = sqlite_db._create_sqlite_engine

    def _record_create(*args, **kwargs):
        engine = real_create(*args, **kwargs)
        allocations.append(engine)
        return engine

    monkeypatch.setattr(sqlite_db, "_create_sqlite_engine", _record_create)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)

    try:
        # Short-lived SQLiteSessionsService: reuses cached engine, allocates no probe until needed, never disposes.
        svc1 = SQLiteSessionsService(db_path)
        assert svc1.engine is rw_engine
        assert svc1._probe is None
        assert svc1.get_agent_session_by_id("ses_missing") is None
        svc1.close()

        # Short-lived SQLiteSettingsService: reuses cached engine and never disposes it on close.
        settings_svc = SQLiteSettingsService(db_path)
        assert settings_svc.engine is rw_engine
        settings_svc.current_revision()
        settings_svc.close()

        # Other hot callers: read_session_display_meta, agent_session_rows, agent_run_target, agent_graph,
        # running_agents, and session_fork all reuse the cached engines.
        assert read_session_display_meta(["ses_missing"], db_path=db_path) == {}
        assert agent_session_rows.load_agent_session_metadata_entry("ses_missing", "k", db_path=db_path) is None
        assert agent_session_rows.save_agent_session_metadata_entry("ses_missing", "k", "v", db_path=db_path) is False

        controller = SimpleNamespace()
        assert agent_run_target._engine_for(controller) is rw_engine

        graph = agent_graph.build_graph(live_agents=[])
        assert graph["ok"] is True

        rows = [{"base_session_id": "anchor_missing"}]
        running_agents._enrich_from_db(rows)

        assert session_fork.can_use_native_tip_fork({"source_session_id": "ses_missing"}, db_path=db_path) is True
        assert session_fork.record_fork_handoff_mode("ses_missing", mode="native", db_path=db_path) is False
        assert session_fork.clear_pending_fork_handoff("ses_missing", db_path=db_path) is False
        assert session_fork.pending_summary_fork_handoff_for_session("ses_missing", db_path=db_path) is None

        # Neither fresh engines nor reconnects (which would indicate engine.dispose()) occurred.
        assert allocations == []
        assert rw_connects == 0
        assert ro_connects == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_sessions_store_lazy_probes_still_detect_external_writes_on_shared_engine(tmp_path: Path) -> None:
    """Lazy probe initialization in SQLiteSessionsService preserves external-write invalidation."""
    sessions_path = tmp_path / "sessions.json"
    store = SessionsStore(sessions_path)
    external = SQLiteSessionsService(tmp_path / "vibe.sqlite")
    try:
        assert store._service.engine is external.engine
        assert store._service._probe is not None  # initialized by SessionsStore.load()
        assert external._probe is None  # writer-only instance never opens a probe
        assert store.state.active_polls.get("oc-ext") is None

        external.save_state(
            SessionState(
                active_polls={
                    "oc-ext": ActivePollInfo(
                        opencode_session_id="oc-ext",
                        base_session_id="base-1",
                        channel_id="C1",
                        thread_id="t1",
                        settings_key="C1",
                        working_path="/repo",
                        platform="slack",
                    ).to_dict()
                }
            )
        )

        assert store._service.has_external_write() is True
        store.load()
        assert store.get_active_poll("oc-ext") is not None
    finally:
        external.close()
        store.close()
        sqlite_db.dispose_cached_sqlite_engines(tmp_path / "vibe.sqlite")


def test_direct_sessions_service_lazy_probes_return_true_on_first_check_without_load_state(tmp_path: Path) -> None:
    """Direct callers that never ran load_state() must not miss an earlier external write on first probe init."""
    db_path = tmp_path / "direct.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    reader = SQLiteSessionsService(db_path)
    writer = SQLiteSessionsService(db_path)
    try:
        # External write happens before reader ever calls load_state() or has_external_*().
        writer.save_state(
            SessionState(
                active_polls={
                    "oc-before-probe": ActivePollInfo(
                        opencode_session_id="oc-before-probe",
                        base_session_id="base-1",
                        channel_id="C1",
                        thread_id="t1",
                        settings_key="C1",
                        working_path="/repo",
                        platform="slack",
                    ).to_dict()
                }
            )
        )

        # First lazy probe init must conservatively report True, then settle to False.
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False

        # Subsequent external writes are detected by both probes independently.
        writer.save_state(
            SessionState(
                active_polls={
                    "oc-after-probe": ActivePollInfo(
                        opencode_session_id="oc-after-probe",
                        base_session_id="base-2",
                        channel_id="C1",
                        thread_id="t2",
                        settings_key="C1",
                        working_path="/repo",
                        platform="slack",
                    ).to_dict()
                }
            )
        )
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
    finally:
        writer.close()
        reader.close()
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_services_opened_under_migration_lock_do_not_populate_cached_engine_pool(tmp_path: Path) -> None:
    """Bootstrap/repair under MigrationFileLock uses private engines so close() leaves no open handles or bindings."""
    from storage.lock import MigrationFileLock, migration_lock_path_for

    db_path = tmp_path / "bootstrap.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        assert sqlite_db.is_migration_lock_held_by_current_thread(db_path) is True
        settings_svc = SQLiteSettingsService(db_path)
        sessions_svc = SQLiteSessionsService(db_path)
        try:
            assert settings_svc._owns_engine is True
            assert sessions_svc._owns_engine is True
            assert sqlite_db._cached_engines == {}
        finally:
            settings_svc.close()
            sessions_svc.close()

    assert sqlite_db.is_migration_lock_held_by_current_thread(db_path) is False
    assert sqlite_db._cached_engines == {}
    assert sqlite_db._cached_bindings == {}


def test_sqlite_engine_scope_reuses_cached_engine_and_disposes_private_under_migration_lock(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """sqlite_engine_scope reuses cached RW/RO engines normally and disposes private engines under MigrationFileLock."""
    from storage.lock import MigrationFileLock, migration_lock_path_for

    db_path = tmp_path / "scope.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    # Pre-warm two RW connections (to cover nested read helpers inside one caller) and one RO connection.
    with rw_engine.connect() as conn1, rw_engine.connect() as conn2:
        assert conn1.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert conn2.exec_driver_sql("SELECT 1").scalar_one() == 1
    with ro_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

    rw_connects = 0
    ro_connects = 0
    dispose_calls: list[object] = []

    @event.listens_for(rw_engine, "connect")
    def _on_rw_connect(_dbapi_conn, _record) -> None:
        nonlocal rw_connects
        rw_connects += 1

    @event.listens_for(ro_engine, "connect")
    def _on_ro_connect(_dbapi_conn, _record) -> None:
        nonlocal ro_connects
        ro_connects += 1

    for cached in (rw_engine, ro_engine):
        orig_dispose = cached.dispose

        def _forbid_dispose(*args, _eng=cached, _orig=orig_dispose, **kwargs):
            dispose_calls.append(_eng)
            return _orig(*args, **kwargs)

        monkeypatch.setattr(cached, "dispose", _forbid_dispose)

    try:
        with sqlite_db.sqlite_engine_scope(db_path) as scoped_rw:
            assert scoped_rw is rw_engine
            with scoped_rw.connect() as conn:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

        with sqlite_db.sqlite_engine_scope(db_path, read_only=True) as scoped_ro:
            assert scoped_ro is ro_engine
            with scoped_ro.connect() as conn:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

        with pytest.raises(RuntimeError, match="boom"):
            with sqlite_db.sqlite_engine_scope(db_path) as scoped_err:
                assert scoped_err is rw_engine
                raise RuntimeError("boom")

        # Shared engines were never disposed: subsequent checkouts reuse warm connections.
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        with ro_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert dispose_calls == []
        assert rw_connects == 0
        assert ro_connects == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    disposed: list[object] = []
    real_create = sqlite_db.create_sqlite_engine

    def _track_create(*args, **kwargs):
        eng = real_create(*args, **kwargs)
        orig_dispose = eng.dispose

        def _wrapped_dispose(*d_args, **d_kwargs):
            disposed.append(eng)
            return orig_dispose(*d_args, **d_kwargs)

        eng.dispose = _wrapped_dispose  # type: ignore[method-assign]
        return eng

    monkeypatch.setattr(sqlite_db, "create_sqlite_engine", _track_create)

    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        with sqlite_db.sqlite_engine_scope(db_path) as priv_rw:
            assert priv_rw not in sqlite_db._cached_engines.values()
            with priv_rw.connect() as conn:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

        with pytest.raises(RuntimeError, match="boom"):
            with sqlite_db.sqlite_engine_scope(db_path, read_only=True) as priv_ro:
                assert priv_ro not in sqlite_db._cached_engines.values()
                with priv_ro.connect() as conn:
                    assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
                raise RuntimeError("boom")

    assert len(disposed) == 2
    assert sqlite_db._cached_engines == {}
    assert sqlite_db._cached_bindings == {}


def test_migrated_runtime_callers_reuse_cached_engine_without_leaking_or_disposing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Migrated service_main/ui_server callers reuse cached pools, allocate 0 private engines, and never dispose them."""
    from config.v2_config import RemoteAccessConfig, VibeCloudRemoteAccessConfig
    from core import (
        chat_discovery,
        mention_resolution,
        scheduled_tasks,
        scheduled_tasks_models,
        system_prompt_injection,
        web_push_notifications,
    )
    from core.live_activities import LiveActivityService
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from modules.im import MessageContext
    from storage import sqlite_slimming
    from storage.importer import ensure_sqlite_state
    from storage.lock import MigrationFileLock, migration_lock_path_for
    from vibe import project_access_sync, ui_web_push_routes

    db_path = tmp_path / "runtime.sqlite"
    monkeypatch.setattr("config.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    ensure_sqlite_state(db_path=db_path, state_dir=tmp_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    # Pre-warm two RW connections (to cover nested read helpers inside one caller) and one RO connection.
    with rw_engine.connect() as conn1, rw_engine.connect() as conn2:
        assert conn1.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert conn2.exec_driver_sql("SELECT 1").scalar_one() == 1
    with ro_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

    rw_connects = 0
    ro_connects = 0
    dispose_calls: list[object] = []

    @event.listens_for(rw_engine, "connect")
    def _on_rw_connect(_dbapi_conn, _record) -> None:
        nonlocal rw_connects
        rw_connects += 1

    @event.listens_for(ro_engine, "connect")
    def _on_ro_connect(_dbapi_conn, _record) -> None:
        nonlocal ro_connects
        ro_connects += 1

    for cached in (rw_engine, ro_engine):
        orig_dispose = cached.dispose

        def _forbid_dispose(*args, _eng=cached, _orig=orig_dispose, **kwargs):
            dispose_calls.append(_eng)
            return _orig(*args, **kwargs)

        monkeypatch.setattr(cached, "dispose", _forbid_dispose)

    allocations: list[object] = []
    real_create = sqlite_db._create_sqlite_engine

    def _record_create(*args, **kwargs):
        engine = real_create(*args, **kwargs)
        allocations.append(engine)
        return engine

    monkeypatch.setattr(sqlite_db, "_create_sqlite_engine", _record_create)
    monkeypatch.setattr(web_push_notifications, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0.0)

    try:
        # 1. message_dispatcher._register_public_file_download_url
        sample_file = tmp_path / "reply.txt"
        sample_file.write_text("hello", encoding="utf-8")
        dispatcher = ConsolidatedMessageDispatcher.__new__(ConsolidatedMessageDispatcher)
        dispatcher.controller = SimpleNamespace(
            config=SimpleNamespace(
                remote_access=RemoteAccessConfig(
                    vibe_cloud=VibeCloudRemoteAccessConfig(enabled=True, public_url="https://demo.avibe.bot")
                )
            )
        )
        url = dispatcher._register_public_file_download_url(
            MessageContext(user_id="u1", channel_id="c1", platform="wechat"),
            file_path=str(sample_file),
            file_name="reply.txt",
        )
        assert url is not None and "/api/media/" in url

        # 2. scheduled_tasks_models: resolve_session_id_target (rw + ro) & _retire_stale_agent_run_queue_rows
        for ro_flag in (False, True):
            with pytest.raises(scheduled_tasks_models.UnresolvableSessionTarget):
                scheduled_tasks_models.resolve_session_id_target("ses_missing", db_path=db_path, read_only=ro_flag)
        assert (
            scheduled_tasks_models._retire_stale_agent_run_queue_rows(
                session_id="ses_missing",
                execution_ids=["exec_1"],
            )
            == 0
        )

        # 3. web_push_notifications: _reconcile_badge_for_owner & _send_to_enabled_subscriptions
        assert web_push_notifications._reconcile_badge_for_owner("local", None) is None
        web_push_notifications._send_to_enabled_subscriptions(
            {"message_id": "msg_missing", "title": "Notice", "body": "Body"}
        )

        # 4. live_activities.LiveActivityService
        live = LiveActivityService()
        assert live.engine is rw_engine
        assert live._owns_engine is False
        assert live._rows() == []
        asyncio.run(live.close())

        # 5. scheduled_tasks.ScheduledTaskService._resolve_scope_agent_target
        service = scheduled_tasks.ScheduledTaskService.__new__(scheduled_tasks.ScheduledTaskService)
        assert service._resolve_scope_agent_target("avibe::project::proj_missing").agent_name is None

        # 6. mention_resolution.render_im_mentions
        assert (
            mention_resolution.render_im_mentions("Check #<ses_missing>", platform="discord", db_path=db_path)
            == "Check #<ses_missing>"
        )

        # 7. system_prompt_injection.get_enabled_projects_for_prompt
        assert system_prompt_injection.get_enabled_projects_for_prompt() == []

        # 8. project_access_sync: project_index_descriptors & sync_project_access_once
        assert project_access_sync.project_index_descriptors() == []
        monkeypatch.setattr(
            project_access_sync,
            "_request_json",
            lambda method, url, **_kwargs: (
                {"poll_after_seconds": 30} if method == "PUT" else {"poll_after_seconds": 30, "intents": []}
            ),
        )
        sync_cfg = SimpleNamespace(
            remote_access=RemoteAccessConfig(
                vibe_cloud=VibeCloudRemoteAccessConfig(
                    enabled=True,
                    backend_url="https://control.avibe.bot",
                    instance_id="inst-1",
                    instance_secret="sec-1",
                )
            )
        )
        assert project_access_sync.sync_project_access_once(sync_cfg)["ok"] is True

        # 9. ui_web_push_routes: _scan_storage_slim_snapshot & _run_storage_online_slim_worker
        snap = ui_web_push_routes._scan_storage_slim_snapshot(db_path, fast_only=True)
        assert snap["db_bytes"] >= 0
        seen_slim_engines: list[object] = []

        def _fake_run_slim(engine, **_kwargs):
            seen_slim_engines.append(engine)
            return {"status": "ok", "batches": 0, "saved_bytes": 0}

        monkeypatch.setattr(sqlite_slimming, "run_slim", _fake_run_slim)
        ui_web_push_routes._run_storage_online_slim_worker("job-reuse", db_path, threading.Event())
        assert seen_slim_engines == [rw_engine]

        # 10. chat_discovery internal helpers
        assert chat_discovery.get_state_meta("missing.key", db_path=db_path) is None
        assert chat_discovery.list_chats("telegram", db_path=db_path) == []

        # Zero private engines allocated, zero dispose() calls, and zero reconnects.
        assert allocations == []
        assert dispose_calls == []
        assert rw_connects == 0
        assert ro_connects == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    # Under MigrationFileLock, LiveActivityService allocates and disposes a private engine.
    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        locked_live = LiveActivityService()
        assert locked_live._owns_engine is True
        assert sqlite_db._cached_engines == {}
        asyncio.run(locked_live.close())
    assert sqlite_db._cached_engines == {}


def test_chat_discovery_engine_scope_reuses_symlinked_cached_engine_under_ships_v1(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """chat_discovery passes the unresolved path to sqlite_engine_scope so SHIPS_V1 symlink layouts share 1 RW pool."""
    from core import chat_discovery, device_channel_release
    from storage.importer import ensure_sqlite_state

    state_dir = tmp_path / "state"
    device_home = tmp_path / "device_home"
    state_dir.mkdir()
    device_home.mkdir()
    real_db = device_home / "vibe.sqlite"
    run_migrations(real_db)
    link_db = state_dir / "vibe.sqlite"
    link_db.symlink_to(real_db)

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr("config.paths.get_state_dir", lambda: state_dir)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: link_db)
    ensure_sqlite_state(db_path=link_db, state_dir=state_dir)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        rw_engine = sqlite_db.get_cached_sqlite_engine()
        expected_key = (link_db.expanduser().absolute(), False, True, False, False)
        assert list(sqlite_db._cached_engines.keys()) == [expected_key]
        assert sqlite_db._cached_bindings[expected_key].original == link_db.expanduser().absolute()

        # Both default (db_path=None) and explicit symlink path must hit the single bound RW engine.
        chat_discovery.set_state_meta("symlink.test", {"ok": True})
        assert chat_discovery.get_state_meta("symlink.test") == {"ok": True}
        assert chat_discovery.get_state_meta("symlink.test", db_path=link_db) == {"ok": True}
        assert chat_discovery.list_chats("telegram") == []

        assert list(sqlite_db._cached_engines.keys()) == [expected_key]
        assert sqlite_db._cached_engines[expected_key] is rw_engine
        assert sqlite_db._cached_bindings[expected_key].original == link_db.expanduser().absolute()
    finally:
        sqlite_db.dispose_cached_sqlite_engines(link_db)

    assert sqlite_db._cached_engines == {}
    assert sqlite_db._cached_bindings == {}
