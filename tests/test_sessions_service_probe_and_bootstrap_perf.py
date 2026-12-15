"""Focused tests for SQLiteSessionsService single-probe deduplication and inode-safe bootstrap memoization."""

from __future__ import annotations

import gc
import os
import sqlite3
import weakref
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import event

from config.v2_sessions import ActivePollInfo, SessionState, SessionsStore
from core import device_channel_release
from storage import db as sqlite_db
from storage import device_migration_target
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.migrations import INITIAL_REVISION, IncompatibleDatabaseRevisionError, run_migrations
from storage.models import metadata
from storage.sessions_service import (
    RESERVATION_ABSENT,
    SQLiteSessionsService,
    _bootstrapped_session_engines,
)


def _sample_poll(poll_id: str) -> SessionState:
    return SessionState(
        active_polls={
            poll_id: ActivePollInfo(
                opencode_session_id=poll_id,
                base_session_id=f"base-{poll_id}",
                channel_id="C1",
                thread_id=f"t-{poll_id}",
                settings_key="C1",
                working_path="/repo",
                platform="slack",
            ).to_dict()
        }
    )


def test_sessions_service_shares_one_invalidation_probe_with_independent_consumers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One SqliteInvalidationProbe serves both bulk and lookup consumers with independent epoch tracking."""
    db_path = tmp_path / "shared_probe.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    probe_opens = 0
    orig_probe_init = sqlite_db.SqliteInvalidationProbe.__init__

    def _counting_probe_init(self, *args, **kwargs):
        nonlocal probe_opens
        probe_opens += 1
        return orig_probe_init(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_db.SqliteInvalidationProbe, "__init__", _counting_probe_init)

    reader = SQLiteSessionsService(db_path)
    writer = SQLiteSessionsService(db_path)
    try:
        # 0 probes opened at __init__
        assert probe_opens == 0
        assert reader._probe is None
        assert reader._session_lookup_probe is None

        # First call for bulk opens 1 probe and conservatively returns True, then False.
        assert reader.has_external_write() is True
        assert probe_opens == 1
        assert reader._probe is not None
        assert reader._session_lookup_probe is reader._probe
        assert reader.has_external_write() is False

        # First call for lookup reuses the same probe (still 1 FD total) and returns True, then False.
        assert reader.has_external_session_lookup_write() is True
        assert probe_opens == 1
        assert reader.has_external_session_lookup_write() is False

        # External write #1: bulk polls first, lookup still sees the invalidation independently.
        writer.save_state(_sample_poll("oc-1"))
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert probe_opens == 1

        # External write #2: reverse order — lookup polls first, bulk must still observe the write!
        writer.save_state(_sample_poll("oc-2"))
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert probe_opens == 1

        # Multiple external writes where lookup polls each time; bulk still sees invalidation once later.
        writer.save_state(_sample_poll("oc-3"))
        assert reader.has_external_session_lookup_write() is True
        writer.save_state(_sample_poll("oc-4"))
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert probe_opens == 1

        # close() closes the single probe handle cleanly.
        raw_conn = reader._probe._raw_connection
        assert raw_conn is not None
        reader.close()
        assert reader._probe is None
        assert reader._session_lookup_probe is None
        with pytest.raises(sqlite3.ProgrammingError):
            raw_conn.execute("PRAGMA data_version")

        # Re-polling after close() reopens 1 fresh probe and conservatively returns True for both.
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert probe_opens == 2
    finally:
        writer.close()
        reader.close()
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_load_state_baselines_bulk_epoch_without_masking_lookup_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_state() settles bulk invalidation without hiding external writes from lookup or swallowing read errors."""
    db_path = tmp_path / "load_state_probe.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    probe_opens = 0
    orig_probe_init = sqlite_db.SqliteInvalidationProbe.__init__

    def _counting_probe_init(self, *args, **kwargs):
        nonlocal probe_opens
        probe_opens += 1
        return orig_probe_init(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_db.SqliteInvalidationProbe, "__init__", _counting_probe_init)

    reader = SQLiteSessionsService(db_path)
    writer = SQLiteSessionsService(db_path)
    try:
        # Case A: load_state() opens 1 probe and settles bulk epoch (no spurious reload).
        reader.load_state()
        assert probe_opens == 1
        assert reader.has_external_write() is False
        # Lookup consumer has not polled yet, so its first check still returns True without opening a 2nd probe.
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert probe_opens == 1

        # Case B: External write followed by direct load_state() updates bulk epoch but keeps lookup invalidated.
        writer.save_state(_sample_poll("oc-load-1"))
        loaded = reader.load_state()
        assert "oc-load-1" in loaded.active_polls
        assert reader.has_external_write() is False
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
        assert probe_opens == 1

        # Case C: A failed load_state() must NOT advance bulk seen epoch.
        writer.save_state(_sample_poll("oc-load-2"))

        def _boom(_conn):
            raise RuntimeError("simulated read failure")

        with monkeypatch.context() as m:
            m.setattr(reader, "_load_session_mappings", _boom)
            with pytest.raises(RuntimeError, match="simulated read failure"):
                reader.load_state()
        assert reader.has_external_write() is True
        assert reader.has_external_write() is False
        assert reader.has_external_session_lookup_write() is True
        assert reader.has_external_session_lookup_write() is False
    finally:
        writer.close()
        reader.close()
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    # Case D: End-to-end SessionsStore opens only 1 probe across load(), maybe_reload(), and lookup_agent_session_id().
    store_dir = tmp_path / "store_e2e"
    store_dir.mkdir()
    sessions_path = store_dir / "sessions.json"
    opens_before = probe_opens
    store = SessionsStore(sessions_path)
    external = SQLiteSessionsService(store_dir / "vibe.sqlite")
    try:
        assert probe_opens - opens_before == 1
        assert store._service.has_external_write() is False
        assert store.lookup_agent_session_id("slack::C1", "vibey", "t-1") is None
        assert probe_opens - opens_before == 1

        external.save_state(_sample_poll("oc-store-ext"))
        # Lookup detects the external write without consuming bulk invalidation.
        assert store.lookup_agent_session_id("slack::C1", "vibey", "t-1") is None
        assert store._service.has_external_write() is True
        store.load()
        assert store.get_active_poll("oc-store-ext") is not None
        assert probe_opens - opens_before == 1
    finally:
        external.close()
        store.close()
        sqlite_db.dispose_cached_sqlite_engines(store_dir / "vibe.sqlite")


@pytest.mark.parametrize("mode", ["pre_cut", "post_cut"])
def test_repeat_sessions_service_init_memoizes_bootstrap_with_zero_sql_and_no_write_lock_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Steady-state SQLiteSessionsService(db_path) skips BEGIN/check_connection_cut/create_all even under BEGIN IMMEDIATE."""
    db_path = tmp_path / f"{mode}.sqlite"
    if mode == "pre_cut":
        run_migrations(db_path, revision=INITIAL_REVISION)
    else:
        run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    # First instantiation performs bootstrap once (pre_cut creates missing tables; post_cut skips DDL).
    with closing(SQLiteSessionsService(db_path)) as first:
        engine = first.engine
        assert first.classify_reserved_agent_session("missing") == RESERVATION_ABSENT

    if mode == "pre_cut":
        with closing(sqlite3.connect(db_path)) as check:
            assert check.execute("SELECT 1 FROM sqlite_schema WHERE name='run_definitions'").fetchone()

    sql_statements: list[str] = []
    cut_calls = 0
    create_all_calls = 0

    def _on_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql_statements.append(statement)

    orig_cut = device_migration_target.check_connection_cut
    orig_create_all = metadata.create_all

    def _spy_cut(*args, **kwargs):
        nonlocal cut_calls
        cut_calls += 1
        return orig_cut(*args, **kwargs)

    def _spy_create_all(*args, **kwargs):
        nonlocal create_all_calls
        create_all_calls += 1
        return orig_create_all(*args, **kwargs)

    event.listen(engine, "before_cursor_execute", _on_sql)
    monkeypatch.setattr(device_migration_target, "check_connection_cut", _spy_cut)
    monkeypatch.setattr(metadata, "create_all", _spy_create_all)

    # Hold a live external BEGIN IMMEDIATE write lock while instantiating 50 services.
    lock_holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        lock_holder.execute("BEGIN IMMEDIATE")
        lock_holder.execute(
            "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) "
            "VALUES ('lock_holder_probe', '1', '2026-12-16T00:00:00Z')"
        )
        for _ in range(50):
            svc = SQLiteSessionsService(db_path)
            assert svc.engine is engine
            assert svc._probe is None
            svc.close()

        assert sql_statements == []
        assert cut_calls == 0
        assert create_all_calls == 0
    finally:
        if lock_holder.in_transaction:
            lock_holder.rollback()
        lock_holder.close()
        event.remove(engine, "before_cursor_execute", _on_sql)
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_sessions_service_bootstrap_memo_invalidates_on_engine_disposal_inode_change_and_migration_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memoization re-runs on new Engine, replaced DB inode, MigrationFileLock, and failed bootstrap."""
    db_path = tmp_path / "memo_invalidation.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    cut_calls = 0
    orig_cut = device_migration_target.check_connection_cut

    def _spy_cut(*args, **kwargs):
        nonlocal cut_calls
        cut_calls += 1
        return orig_cut(*args, **kwargs)

    monkeypatch.setattr(device_migration_target, "check_connection_cut", _spy_cut)

    try:
        # 1. Initial bootstrap on E1 runs check_connection_cut (connect hook + bootstrap tx);
        #    repeat on E1 runs 0 additional calls.
        with closing(SQLiteSessionsService(db_path)) as svc1:
            e1 = svc1.engine
            e1_ref = weakref.ref(e1)
            assert e1 in _bootstrapped_session_engines
        after_first = cut_calls
        assert after_first >= 1
        with closing(SQLiteSessionsService(db_path)):
            pass
        assert cut_calls == after_first

        # 2. Under MigrationFileLock (_owns_engine=True), bootstrap ALWAYS runs on the private engine.
        with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
            with closing(SQLiteSessionsService(db_path)) as mig_svc:
                assert mig_svc._owns_engine is True
                assert mig_svc.engine is not e1
                assert mig_svc.engine not in _bootstrapped_session_engines
        assert cut_calls > after_first
        after_migration = cut_calls

        # 3a. Under SHIPS_V1=True, replacing the DB inode never bypasses RegistryBinding.check().
        if device_channel_release.SHIPS_V1:
            e1.dispose()
            replaced_bound = tmp_path / "replacement_bound.sqlite"
            run_migrations(replaced_bound)
            sqlite_db.dispose_cached_sqlite_engines(replaced_bound)
            os.replace(replaced_bound, db_path)
            with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
                SQLiteSessionsService(db_path)

        # 3b. Disposing cached engines drops E1 (WeakKeyDictionary entry auto-cleans).
        del e1, svc1
        sqlite_db.dispose_cached_sqlite_engines(db_path)
        gc.collect()
        assert e1_ref() is None

        # 4. Under SHIPS_V1=False (unbound cached engine), replacing the DB file at the same path
        #    with a different inode (a pre-cut DB missing run_definitions) while keeping the SAME
        #    cached Engine object invalidates the inode memo and runs metadata.create_all.
        with monkeypatch.context() as m:
            m.setattr(device_channel_release, "SHIPS_V1", False)
            unbound_path = tmp_path / "unbound_memo.sqlite"
            run_migrations(unbound_path)
            sqlite_db.dispose_cached_sqlite_engines(unbound_path)
            with closing(SQLiteSessionsService(unbound_path)) as svc_u1:
                eu1 = svc_u1.engine
                assert eu1 in _bootstrapped_session_engines
            after_u1 = cut_calls
            with closing(SQLiteSessionsService(unbound_path)):
                pass
            assert cut_calls == after_u1

            eu1.dispose()
            replacement = tmp_path / "replacement_precut.sqlite"
            run_migrations(replacement, revision=INITIAL_REVISION)
            sqlite_db.dispose_cached_sqlite_engines(replacement)
            with closing(sqlite3.connect(replacement)) as check:
                assert check.execute("SELECT 1 FROM sqlite_schema WHERE name='run_definitions'").fetchone() is None
            os.replace(replacement, unbound_path)

            with closing(SQLiteSessionsService(unbound_path)) as svc_replaced:
                assert svc_replaced.engine is eu1
                assert svc_replaced.classify_reserved_agent_session("missing") == RESERVATION_ABSENT
            assert cut_calls > after_u1
            after_replace = cut_calls
            with closing(sqlite3.connect(unbound_path)) as check:
                assert check.execute("SELECT 1 FROM sqlite_schema WHERE name='run_definitions'").fetchone() is not None

            # Subsequent open on the replacement inode hits memo again (0 new check_connection_cut calls).
            with closing(SQLiteSessionsService(unbound_path)):
                pass
            assert cut_calls == after_replace
            sqlite_db.dispose_cached_sqlite_engines(unbound_path)

        # 5. Failed bootstrap is NEVER memoized; next attempt retries cleanly.
        fail_once = {"remaining": 1}

        def _flaky_cut(*args, **kwargs):
            nonlocal cut_calls
            cut_calls += 1
            if fail_once["remaining"] > 0:
                fail_once["remaining"] -= 1
                raise RuntimeError("transient cut check failure")
            return orig_cut(*args, **kwargs)

        monkeypatch.setattr(device_migration_target, "check_connection_cut", _flaky_cut)
        before_fail = cut_calls
        with pytest.raises(RuntimeError, match="transient cut check failure"):
            SQLiteSessionsService(db_path)
        assert cut_calls > before_fail
        after_fail = cut_calls

        with closing(SQLiteSessionsService(db_path)) as svc_recovered:
            assert svc_recovered.engine in _bootstrapped_session_engines
        assert cut_calls > after_fail
        after_recover = cut_calls
        with closing(SQLiteSessionsService(db_path)):
            pass
        assert cut_calls == after_recover
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)
