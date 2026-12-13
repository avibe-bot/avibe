"""Contracts for service GC threshold tuning and SQLite engine/pool reuse."""

from __future__ import annotations

import gc
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import event

import main as service_main
from config.v2_sessions import ActivePollInfo, SessionState, SessionsStore
from core.services import agent_graph, agent_run_target, running_agents, session_fork
from storage import agent_session_rows, db as sqlite_db, loop_writers
from storage.migrations import run_migrations
from storage.sessions_service import SQLiteSessionsService, read_session_display_meta
from storage.settings_service import SQLiteSettingsService


def test_configure_service_gc_raises_default_threshold_and_preserves_warm_freeze_baseline() -> None:
    """Fresh CPython startup raises (700, 10, 10) to SERVICE_GC_THRESHOLD without affecting warm_gc_baseline."""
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
        "if before == (700, 10, 10):\n"
        "    assert changed is True\n"
        "    assert after == main.SERVICE_GC_THRESHOLD == (10_000, 10, 10)\n"
        "    assert main.configure_service_gc() is False\n"
        "else:\n"
        "    assert changed is False\n"
        "    assert after == before\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True, timeout=20)


def test_configure_service_gc_respects_custom_threshold_disabled_gc_free_threaded_and_non_cpython(
    monkeypatch,
) -> None:
    """Already-customized thresholds, disabled GC, free-threaded builds, and non-CPython are never overridden."""
    import sysconfig

    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(service_main.gc, "set_threshold", lambda *args: calls.append(args))
    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 0 if name == "Py_GIL_DISABLED" else None)

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: True)
    monkeypatch.setattr(service_main.gc, "get_threshold", lambda: (1234, 5, 5))
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: False)
    monkeypatch.setattr(service_main.gc, "get_threshold", lambda: (700, 10, 10))
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(service_main.gc, "isenabled", lambda: True)
    monkeypatch.setattr(service_main.sys, "implementation", SimpleNamespace(name="pypy"))
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(service_main.sys, "implementation", SimpleNamespace(name="cpython"))
    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 1 if name == "Py_GIL_DISABLED" else None)
    assert service_main.configure_service_gc() is False
    assert calls == []

    monkeypatch.setattr(sysconfig, "get_config_var", lambda name: 0 if name == "Py_GIL_DISABLED" else None)
    assert service_main.configure_service_gc() is True
    assert calls == [service_main.SERVICE_GC_THRESHOLD]


def test_sqlite_pool_reuses_more_than_five_concurrent_connections_without_reconnecting(tmp_path: Path) -> None:
    """Pool sizing (16/16) keeps >5 concurrent connections warm instead of churning overflow connections."""
    db_path = tmp_path / "pool.sqlite"
    sqlite_db.dispose_cached_sqlite_engines(db_path)
    engine = sqlite_db.get_cached_sqlite_engine(db_path)
    try:
        assert engine.pool.size() == sqlite_db.SQLITE_POOL_SIZE == 16
        assert engine.pool._max_overflow == sqlite_db.SQLITE_MAX_OVERFLOW == 16

        physical_connects = 0

        @event.listens_for(engine, "connect")
        def _count_connect(_dbapi_conn, _record) -> None:
            nonlocal physical_connects
            physical_connects += 1

        # First wave of 10 concurrent checkouts exceeds SQLAlchemy's old default pool_size=5.
        wave_one = [engine.connect() for _ in range(10)]
        try:
            for conn in wave_one:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        finally:
            for conn in wave_one:
                conn.close()
        assert physical_connects == 10

        # Second wave of 10 concurrent checkouts must reuse all 10 pooled connections.
        wave_two = [engine.connect() for _ in range(10)]
        try:
            for conn in wave_two:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        finally:
            for conn in wave_two:
                conn.close()
        assert physical_connects == 10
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
        assert svc1._session_lookup_probe is None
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
