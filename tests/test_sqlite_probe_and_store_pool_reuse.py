"""Contracts for lightweight SqliteInvalidationProbe and shared pool reuse across core stores."""

from __future__ import annotations

import gc
import sqlite3
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event

from core import device_channel_release
from core.show_pages import ShowPageStore
from core.vibe_agents import VibeAgentStore
from storage import db as sqlite_db
from storage.background import SQLiteBackgroundTaskStore
from storage.importer import ensure_sqlite_state
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.migrations import run_migrations


@pytest.mark.parametrize("read_only", [False, True], ids=["rw", "ro"])
def test_invalidation_probe_uses_lightweight_readonly_connection_without_pool_checkout(
    tmp_path: Path,
    read_only: bool,
) -> None:
    """File-backed probes open a cache_size=0, query_only, autocommit sqlite3 handle and never pin a pool slot."""
    db_path = tmp_path / "probe #1 %20 space.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    engine = sqlite_db.create_sqlite_engine(db_path, read_only=read_only)
    writer = sqlite_db.create_sqlite_engine(db_path, read_only=False)
    try:
        assert engine.pool.checkedout() == 0
        with sqlite_db.SqliteInvalidationProbe(engine) as probe:
            # Must NOT check out from engine.pool; uses raw lightweight sqlite3 connection.
            assert engine.pool.checkedout() == 0
            assert probe._connection is None
            raw = probe._raw_connection
            assert raw is not None
            assert raw.execute("PRAGMA cache_size").fetchone() == (0,)
            assert raw.execute("PRAGMA query_only").fetchone() == (1,)
            assert raw.execute("PRAGMA busy_timeout").fetchone() == (sqlite_db.SQLITE_PROBE_BUSY_TIMEOUT_MS,)
            assert raw.in_transaction is False

            assert probe.has_external_write() is False
            assert raw.in_transaction is False

            # Same-process write via engine's pooled connection (or separate RW engine) bumps data_version.
            write_engine = writer if read_only else engine
            with write_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO state_meta (key, value_json, updated_at) "
                    "VALUES ('probe_engine_write', '1', '2026-12-15T00:00:00Z')"
                )
            assert probe.has_external_write() is True
            assert probe.has_external_write() is False
            assert raw.in_transaction is False

            # External raw sqlite3 connection write also bumps data_version.
            with closing(sqlite3.connect(db_path)) as ext:
                ext.execute(
                    "INSERT INTO state_meta (key, value_json, updated_at) "
                    "VALUES ('probe_ext_write', '2', '2026-12-15T00:00:00Z')"
                )
                ext.commit()

            # Cross-thread probe calls must succeed under the probe lock.
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: probe.has_external_write(), range(2)))
            assert sorted(results) == [False, True]
            assert raw.in_transaction is False

            # Explicit close inside context manager is idempotent on __exit__.
            probe.close()
            probe.close()

        with pytest.raises(sqlite3.ProgrammingError):
            probe.has_external_write()
    finally:
        writer.dispose()
        engine.dispose()

    # Handle is cleanly released so the DB file can be deleted immediately.
    db_path.unlink()
    assert not db_path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows filenames cannot contain '?'")
@pytest.mark.parametrize("read_only", [False, True], ids=["rw", "ro"])
def test_invalidation_probe_handles_literal_question_mark_in_posix_path(
    tmp_path: Path,
    read_only: bool,
) -> None:
    """Writable and read-only engines preserve literal '?' in POSIX paths without truncating URL.database."""
    db_path = tmp_path / "probe #1?%20space.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    engine = sqlite_db.create_sqlite_engine(db_path, read_only=read_only)
    writer = sqlite_db.create_sqlite_engine(db_path, read_only=False)
    try:
        with sqlite_db.SqliteInvalidationProbe(engine) as probe:
            assert engine.pool.checkedout() == 0
            assert probe._raw_connection is not None
            assert probe._connection is None
            assert probe.has_external_write() is False

            write_engine = writer if read_only else engine
            with write_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO state_meta (key, value_json, updated_at) "
                    "VALUES ('probe_qmark_write', '1', '2026-12-15T00:00:00Z')"
                )
            assert probe.has_external_write() is True
            assert probe.has_external_write() is False
    finally:
        writer.dispose()
        engine.dispose()


def test_unclosed_invalidation_probe_finalizer_closes_raw_handle_without_resource_warning(tmp_path: Path) -> None:
    """Garbage-collecting an unclosed probe releases its raw sqlite3 handle without emitting ResourceWarning."""
    db_path = tmp_path / "gc_probe.sqlite"
    run_migrations(db_path)
    engine = sqlite_db.create_sqlite_engine(db_path)
    try:
        probe = sqlite_db.SqliteInvalidationProbe(engine)
        raw_conn = probe._raw_connection
        assert raw_conn is not None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            del probe
            gc.collect()
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        assert resource_warnings == []
        with pytest.raises(sqlite3.ProgrammingError):
            raw_conn.execute("PRAGMA data_version")
    finally:
        engine.dispose()


@pytest.mark.parametrize("read_only", [False, True], ids=["rw", "ro"])
def test_invalidation_probe_works_on_ships_v1_symlinked_registry(
    tmp_path: Path,
    monkeypatch,
    read_only: bool,
) -> None:
    """SHIPS_V1 symlinked RegistryBinding paths resolve cleanly for both RW and RO probes."""
    state_dir = tmp_path / "state"
    device_home = tmp_path / "device_home"
    state_dir.mkdir()
    device_home.mkdir()
    real_db = device_home / "vibe.sqlite"
    run_migrations(real_db)
    link_db = state_dir / "vibe.sqlite"
    link_db.symlink_to(real_db)

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    sqlite_db.dispose_cached_sqlite_engines()

    rw_engine = sqlite_db.get_cached_sqlite_engine(link_db, read_only=False)
    target_engine = sqlite_db.get_cached_sqlite_engine(link_db, read_only=True) if read_only else rw_engine
    try:
        with sqlite_db.SqliteInvalidationProbe(target_engine) as probe:
            assert probe._raw_connection is not None
            assert probe._connection is None
            assert target_engine.pool.checkedout() == 0
            assert probe.has_external_write() is False

            with rw_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO state_meta (key, value_json, updated_at) "
                    "VALUES ('symlink_probe_write', '1', '2026-12-15T00:00:00Z')"
                )
            assert probe.has_external_write() is True
            assert probe.has_external_write() is False
    finally:
        sqlite_db.dispose_cached_sqlite_engines(link_db)


def test_invalidation_probe_memory_fallback_and_raw_init_failure_cleanup(tmp_path: Path, monkeypatch) -> None:
    """In-memory engines fall back to engine.connect(), and raw init failures close the raw handle."""
    mem_engine = create_engine("sqlite:///:memory:", future=True)
    try:
        with sqlite_db.SqliteInvalidationProbe(mem_engine) as probe:
            assert probe._raw_connection is None
            assert probe._connection is not None
            assert probe.has_external_write() is False
            probe.close()
            probe.close()
    finally:
        mem_engine.dispose()

    # Simulate a failure during raw pragma/initial data_version setup: raw handle must be closed.
    db_path = tmp_path / "fail_raw.sqlite"
    run_migrations(db_path)
    engine = sqlite_db.create_sqlite_engine(db_path)
    closed_flag = {"closed": False}

    class _FailingRawConn:
        def execute(self, sql: str):
            if sql == "PRAGMA data_version":
                raise sqlite3.OperationalError("simulated probe read failure")
            return self

        def fetchone(self):
            return (1,)

        def close(self) -> None:
            closed_flag["closed"] = True

    monkeypatch.setattr(sqlite_db.sqlite3, "connect", lambda *args, **kwargs: _FailingRawConn())
    try:
        with pytest.raises(sqlite3.OperationalError, match="simulated probe read failure"):
            sqlite_db.SqliteInvalidationProbe(engine)
        assert closed_flag["closed"] is True
    finally:
        engine.dispose()


def test_core_stores_reuse_cached_engine_without_disposing_and_keep_probes_lightweight(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Background, VibeAgent, and ShowPage stores share cached RW/RO pools, never dispose them, and isolate probes."""
    db_path = tmp_path / "core_stores.sqlite"
    monkeypatch.setattr("config.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    ensure_sqlite_state(db_path=db_path, state_dir=tmp_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    with rw_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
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
        eng = real_create(*args, **kwargs)
        allocations.append(eng)
        return eng

    monkeypatch.setattr(sqlite_db, "_create_sqlite_engine", _record_create)

    try:
        # RW explicit path & default path
        bg_rw = SQLiteBackgroundTaskStore(db_path=db_path, track_changes=True)
        bg_default = SQLiteBackgroundTaskStore(track_changes=True)
        ag_rw = VibeAgentStore(db_path=db_path, track_changes=True)
        sp_rw = ShowPageStore(db_path=db_path)

        # RO explicit path
        bg_ro = SQLiteBackgroundTaskStore(db_path=db_path, read_only=True, track_changes=True)
        ag_ro = VibeAgentStore(db_path=db_path, read_only=True, track_changes=True)
        sp_ro = ShowPageStore(db_path=db_path, read_only=True)

        rw_stores = (bg_rw, bg_default, ag_rw, sp_rw)
        ro_stores = (bg_ro, ag_ro, sp_ro)
        try:
            for store in rw_stores:
                assert store.engine is rw_engine
                assert store._owns_engine is False
            for store in ro_stores:
                assert store.engine is ro_engine
                assert store._owns_engine is False

            # Probes must not pin any pooled connection on either RW or RO engine.
            assert rw_engine.pool.checkedout() == 0
            assert ro_engine.pool.checkedout() == 0
            for probed in (bg_rw, bg_default, ag_rw, bg_ro, ag_ro):
                assert probed._probe is not None
                assert probed._probe._raw_connection is not None
                assert probed._probe._connection is None
                assert probed.maybe_reload() is False

            # An external commit wakes every store's probe.
            with rw_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO state_meta (key, value_json, updated_at) "
                    "VALUES ('store_probe_bump', '1', '2026-12-15T00:00:00Z')"
                )
            for probed in (bg_rw, bg_default, ag_rw, bg_ro, ag_ro):
                assert probed.maybe_reload() is True
                assert probed.maybe_reload() is False
        finally:
            for store in (*rw_stores, *ro_stores):
                store.close()

        # Verify shared engines remain alive and warm after closing all stores.
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        with ro_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

        assert allocations == []
        assert dispose_calls == []
        assert rw_connects == 0
        assert ro_connects == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_store_init_failure_never_disposes_shared_engine_and_disposes_owned_engine(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Constructor failures (probe or prefill) must not dispose a shared engine, and must dispose a private one."""
    db_path = tmp_path / "init_fail.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path)
    shared_disposed = {"count": 0}
    orig_dispose = rw_engine.dispose

    def _spy_dispose(*args, **kwargs):
        shared_disposed["count"] += 1
        return orig_dispose(*args, **kwargs)

    monkeypatch.setattr(rw_engine, "dispose", _spy_dispose)

    def _boom_probe(_engine):
        raise RuntimeError("probe boom")

    import core.vibe_agents as vibe_agents_mod
    import storage.background as background_mod

    monkeypatch.setattr(background_mod, "SqliteInvalidationProbe", _boom_probe)
    monkeypatch.setattr(vibe_agents_mod, "SqliteInvalidationProbe", _boom_probe)

    try:
        with pytest.raises(RuntimeError, match="probe boom"):
            SQLiteBackgroundTaskStore(db_path=db_path, track_changes=True)
        with pytest.raises(RuntimeError, match="probe boom"):
            VibeAgentStore(db_path=db_path, track_changes=True)
        assert shared_disposed["count"] == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    # Under migration lock, the private engine MUST be disposed if __init__ fails.
    owned_disposed: list[object] = []
    real_create = sqlite_db.create_sqlite_engine

    def _track_create(*args, **kwargs):
        eng = real_create(*args, **kwargs)
        eng_dispose = eng.dispose

        def _wrapped(*d_args, **d_kwargs):
            owned_disposed.append(eng)
            return eng_dispose(*d_args, **d_kwargs)

        eng.dispose = _wrapped  # type: ignore[method-assign]
        return eng

    monkeypatch.setattr(background_mod, "create_sqlite_engine", _track_create)
    monkeypatch.setattr(vibe_agents_mod, "create_sqlite_engine", _track_create)

    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        with pytest.raises(RuntimeError, match="probe boom"):
            SQLiteBackgroundTaskStore(db_path=db_path, track_changes=True)
        with pytest.raises(RuntimeError, match="probe boom"):
            VibeAgentStore(db_path=db_path, track_changes=True)
    assert len(owned_disposed) == 2
    assert sqlite_db._cached_engines == {}


def test_core_stores_under_migration_lock_use_private_owned_engines_and_dispose_on_close(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """When the current thread holds MigrationFileLock, all three stores use private engines and dispose them on close."""
    import core.show_pages as show_pages_mod
    import core.vibe_agents as vibe_agents_mod
    import storage.background as background_mod

    db_path = tmp_path / "locked_stores.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    disposed: list[object] = []
    real_create = sqlite_db.create_sqlite_engine

    def _track_create(*args, **kwargs):
        eng = real_create(*args, **kwargs)
        eng_dispose = eng.dispose

        def _wrapped(*d_args, **d_kwargs):
            disposed.append(eng)
            return eng_dispose(*d_args, **d_kwargs)

        eng.dispose = _wrapped  # type: ignore[method-assign]
        return eng

    monkeypatch.setattr(background_mod, "create_sqlite_engine", _track_create)
    monkeypatch.setattr(vibe_agents_mod, "create_sqlite_engine", _track_create)
    monkeypatch.setattr(show_pages_mod, "create_sqlite_engine", _track_create)

    with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
        stores = [
            SQLiteBackgroundTaskStore(db_path=db_path, track_changes=True),
            SQLiteBackgroundTaskStore(db_path=db_path, track_changes=False),
            VibeAgentStore(db_path=db_path, track_changes=True),
            VibeAgentStore(db_path=db_path, track_changes=False),
            ShowPageStore(db_path=db_path),
        ]
        try:
            for store in stores:
                assert store._owns_engine is True
            assert sqlite_db._cached_engines == {}
            assert sqlite_db._cached_bindings == {}
        finally:
            for store in stores:
                store.close()

    assert len(disposed) == 5
    assert sqlite_db._cached_engines == {}
    assert sqlite_db._cached_bindings == {}


def test_core_stores_reuse_symlinked_cached_engine_under_ships_v1(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """All three stores pass the unresolved symlink path so SHIPS_V1 RegistryBinding shares one RW pool."""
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

        stores = [
            SQLiteBackgroundTaskStore(),
            SQLiteBackgroundTaskStore(db_path=link_db),
            VibeAgentStore(),
            VibeAgentStore(db_path=link_db),
            ShowPageStore(),
            ShowPageStore(db_path=link_db),
        ]
        try:
            for store in stores:
                assert store.engine is rw_engine
                assert store._owns_engine is False
            assert list(sqlite_db._cached_engines.keys()) == [expected_key]
            assert rw_engine.pool.checkedout() == 0
        finally:
            for store in stores:
                store.close()

        assert list(sqlite_db._cached_engines.keys()) == [expected_key]
    finally:
        sqlite_db.dispose_cached_sqlite_engines(link_db)

    assert sqlite_db._cached_engines == {}
    assert sqlite_db._cached_bindings == {}


def test_sqlite_engines_share_compiled_sql_cache_and_honor_opt_out(tmp_path):
    """Distinct SQLite engines reuse compiled SQL without sharing pools or breaking opt-out."""
    from sqlalchemy import select
    from storage import models

    db_a = tmp_path / "a.sqlite"
    db_b = tmp_path / "b.sqlite"
    run_migrations(db_a)
    run_migrations(db_b)

    assert sqlite_db.SQLITE_COMPILED_CACHE_CAPACITY == 1000
    sqlite_db._SHARED_SQLITE_COMPILED_CACHE.clear()
    eng_a = sqlite_db.create_sqlite_engine(db_a)
    eng_b = sqlite_db.create_sqlite_engine(db_b)
    try:
        with eng_a.begin() as conn_a:
            conn_a.execute(models.state_meta.insert().values(key="k_a", value_json='"a"', updated_at="now"))
            assert conn_a.scalar(select(models.state_meta.c.value_json).where(models.state_meta.c.key == "k_a")) == '"a"'
        entries_after_a = len(sqlite_db._SHARED_SQLITE_COMPILED_CACHE)
        assert entries_after_a > 0

        # Same queries on a separate engine must hit the shared compiled cache
        # while reading and writing only db_b.
        with eng_b.begin() as conn_b:
            conn_b.execute(models.state_meta.insert().values(key="k_b", value_json='"b"', updated_at="now"))
            assert conn_b.scalar(select(models.state_meta.c.value_json).where(models.state_meta.c.key == "k_a")) is None
            assert conn_b.scalar(select(models.state_meta.c.value_json).where(models.state_meta.c.key == "k_b")) == '"b"'
        assert len(sqlite_db._SHARED_SQLITE_COMPILED_CACHE) == entries_after_a

        # Explicit compiled_cache=None opt-out must still bypass the shared cache.
        with eng_b.connect().execution_options(compiled_cache=None) as conn_opt_out:
            assert conn_opt_out.scalar(select(models.state_meta.c.key).where(models.state_meta.c.key == "k_b")) == "k_b"
        assert len(sqlite_db._SHARED_SQLITE_COMPILED_CACHE) == entries_after_a
    finally:
        eng_a.dispose()
        eng_b.dispose()
