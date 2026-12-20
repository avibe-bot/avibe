"""Contracts for graded SQLite WAL durability (NORMAL main, FULL vault/migrations) and wal_autocheckpoint=4096."""

from __future__ import annotations

import asyncio
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from core import device_channel_release
from core.control_requests import new_request
from storage import db as sqlite_db
from storage import loop_writers
from storage.migrations import run_migrations
from vibe import api, cli


def test_writable_wal_engine_sets_synchronous_normal_and_wal_autocheckpoint_4096(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Default writable WAL engines set synchronous=NORMAL (1) and wal_autocheckpoint=4096 on new and existing DBs."""
    assert sqlite_db.SQLITE_WAL_AUTOCHECKPOINT_PAGES == 4096

    db_path = tmp_path / "wal_tuned.sqlite"

    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()

    # 1. Brand-new database transitions into WAL, sets synchronous=NORMAL (1), and raises wal_autocheckpoint.
    first_traced_sql: list[str] = []
    first = sqlite_db.create_sqlite_engine(db_path, read_only=False)

    @event.listens_for(first, "connect", insert=True)
    def _trace_first(dbapi_connection, _connection_record) -> None:
        dbapi_connection.set_trace_callback(first_traced_sql.append)

    try:
        with first.connect() as conn:
            first_connect_sql = list(first_traced_sql)
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            assert (
                conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one()
                == sqlite_db.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
                == 64 * 1024 * 1024
            )
    finally:
        first.dispose()

    assert any("pragma synchronous = normal" in stmt.lower() for stmt in first_connect_sql), first_connect_sql

    def _pragma_writes() -> int:
        return sum(
            int(totals[0])
            for site, totals in loop_writers._totals.items()
            if site and site[0][0].endswith("storage/db.py") and site[0][2] == "_set_sqlite_pragmas"
        )

    assert _pragma_writes() == 1

    # 2. Already-WAL database applies synchronous=NORMAL and wal_autocheckpoint=4096 with zero additional tracked writes.
    second_traced_sql: list[str] = []
    second = sqlite_db.create_sqlite_engine(db_path, read_only=False)

    @event.listens_for(second, "connect", insert=True)
    def _trace_second(dbapi_connection, _connection_record) -> None:
        dbapi_connection.set_trace_callback(second_traced_sql.append)

    try:
        with second.connect() as conn:
            second_connect_sql = list(second_traced_sql)
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
    finally:
        second.dispose()

    assert any("pragma synchronous = normal" in stmt.lower() for stmt in second_connect_sql), second_connect_sql
    assert _pragma_writes() == 1


def test_synchronous_full_wal_engine_explicitly_sets_synchronous_full_and_wal_autocheckpoint_4096(
    tmp_path: Path,
) -> None:
    """synchronous_full=True explicitly executes PRAGMA synchronous = FULL (2) instead of relying on defaults."""
    db_path = tmp_path / "wal_full.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    traced_sql: list[str] = []
    engine = sqlite_db.create_sqlite_engine(db_path, read_only=False, synchronous_full=True)

    @event.listens_for(engine, "connect", insert=True)
    def _trace(dbapi_connection, _connection_record) -> None:
        dbapi_connection.set_trace_callback(traced_sql.append)

    try:
        assert engine.pool.size() == sqlite_db.SQLITE_FULL_SYNC_POOL_SIZE == 2
        with engine.connect() as conn:
            connect_sql = list(traced_sql)
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            assert (
                conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one()
                == sqlite_db.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
            )
    finally:
        engine.dispose()

    assert any("pragma synchronous = full" in stmt.lower() for stmt in connect_sql), connect_sql


def test_cached_normal_and_full_pools_are_isolated_counted_and_disposed_together(
    tmp_path: Path,
) -> None:
    """NORMAL and FULL cached engines never share a pool, are counted accurately, and dispose cleanly together."""
    db_path = tmp_path / "isolated_pools.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        normal_engine = sqlite_db.get_cached_sqlite_engine(db_path)
        full_engine = sqlite_db.get_cached_sqlite_engine(db_path, synchronous_full=True)

        assert normal_engine is not full_engine
        assert normal_engine is sqlite_db.get_cached_sqlite_engine(db_path, synchronous_full=False)
        assert full_engine is sqlite_db.get_cached_sqlite_engine(db_path, synchronous_full=True)
        assert normal_engine.pool.size() == sqlite_db.SQLITE_POOL_SIZE == 4
        assert full_engine.pool.size() == sqlite_db.SQLITE_FULL_SYNC_POOL_SIZE == 2

        with normal_engine.connect() as normal_conn, full_engine.connect() as full_conn:
            assert normal_conn.connection.driver_connection is not full_conn.connection.driver_connection
            assert normal_conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
            assert full_conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert normal_conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            assert full_conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096

            active = sqlite_db.sqlite_pool_stats()
            assert active == {
                "cached_engines": 2,
                "writable_engines": 2,
                "readonly_engines": 0,
                "pool_size": 6,
                "checkedin": 0,
                "checkedout": 2,
                "overflow": 0,
            }

        idle = sqlite_db.sqlite_pool_stats()
        assert idle == {
            "cached_engines": 2,
            "writable_engines": 2,
            "readonly_engines": 0,
            "pool_size": 6,
            "checkedin": 2,
            "checkedout": 0,
            "overflow": 0,
        }

        with sqlite_db.sqlite_engine_scope(db_path, synchronous_full=True) as scoped_full:
            assert scoped_full is full_engine
        with sqlite_db.sqlite_engine_scope(db_path) as scoped_normal:
            assert scoped_normal is normal_engine
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    assert sqlite_db.sqlite_pool_stats()["cached_engines"] == 0


def test_readonly_with_synchronous_full_raises_value_error(tmp_path: Path) -> None:
    """Read-only SQLite engines reject synchronous_full=True across all factory helpers."""
    db_path = tmp_path / "readonly_full.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    try:
        with pytest.raises(ValueError, match="Read-only SQLite engines cannot set synchronous_full=True"):
            sqlite_db.create_sqlite_engine(db_path, read_only=True, synchronous_full=True)
        with pytest.raises(ValueError, match="Read-only SQLite engines cannot set synchronous_full=True"):
            sqlite_db.get_cached_sqlite_engine(db_path, read_only=True, synchronous_full=True)
        with pytest.raises(ValueError, match="Read-only SQLite engines cannot set synchronous_full=True"):
            with sqlite_db.sqlite_engine_scope(db_path, read_only=True, synchronous_full=True):
                pass
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_vault_entry_points_use_explicit_synchronous_full(tmp_path: Path, monkeypatch) -> None:
    """Vault HTTP, WAL cleanup, CLI, generation, and control-request entry points all use synchronous=FULL."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    monkeypatch.setattr("config.paths.get_state_dir", lambda: state_dir)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(cli, "_ensure_cli_sqlite_state", lambda: None)

    try:
        normal_engine = sqlite_db.get_cached_sqlite_engine(db_path)
        vault_engine = api._vault_engine()
        assert vault_engine is not normal_engine
        with normal_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
        with vault_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096

        # CLI writable Vault engine is FULL; read-only Vault engine opens cleanly with query_only=1.
        cli_rw = cli._open_vault_engine(read_only=False)
        try:
            with cli_rw.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
                assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
        finally:
            cli_rw.dispose()

        cli_ro = cli._open_vault_engine(read_only=True)
        try:
            with cli_ro.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
        finally:
            cli_ro.dispose()

        # run_pending_vault_wal_cleanup requests synchronous_full=True when engine is omitted.
        cleanup_calls: list[dict[str, object]] = []
        real_get_cached = sqlite_db.get_cached_sqlite_engine

        def _spy_get_cached(*args, **kwargs):
            cleanup_calls.append({"args": args, "kwargs": kwargs})
            return real_get_cached(*args, **kwargs)

        monkeypatch.setattr(sqlite_db, "get_cached_sqlite_engine", _spy_get_cached)
        assert api.run_pending_vault_wal_cleanup() == {"pending": False}
        assert cleanup_calls == [{"args": (), "kwargs": {"synchronous_full": True}}]

        # core/handlers/vault_generation._generate requests synchronous_full=True.
        from core.handlers import vault_generation as gen_handler

        gen_calls: list[dict[str, object]] = []

        def _stop_on_gen_engine(*args, **kwargs):
            gen_calls.append({"args": args, "kwargs": kwargs})
            raise RuntimeError("sentinel-stop-after-engine")

        monkeypatch.setattr(sqlite_db, "get_cached_sqlite_engine", _stop_on_gen_engine)
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda _env: SimpleNamespace())
        monkeypatch.setattr(cli, "_require_command_path_admission", lambda _path: None)
        gen_req = new_request(
            "vault.generate",
            {"name": "API_TOKEN", "recipe": {"type": "password"}},
        )
        gen_resp = gen_handler._generate(gen_req)
        assert gen_resp["execution"] == "not_executed"
        assert gen_calls == [{"args": (), "kwargs": {"synchronous_full": True}}]

        # core/handlers/vault_requests.handle_vault_control_request requests synchronous_full=True
        # for both vault.fetch and vault.fetch.await.
        from core.handlers import vault_requests as req_handler

        fetch_calls: list[dict[str, object]] = []

        def _stop_on_fetch_engine(*args, **kwargs):
            fetch_calls.append({"args": args, "kwargs": kwargs})
            raise RuntimeError("sentinel-stop-after-engine")

        monkeypatch.setattr(sqlite_db, "get_cached_sqlite_engine", _stop_on_fetch_engine)

        async def _run_sync(fn):
            return fn()

        fetch_req = new_request(
            "vault.fetch",
            {"auth": "API_TOKEN", "url": "https://example.com", "caller_pid": 1234},
        )
        asyncio.run(req_handler.handle_vault_control_request(fetch_req, run_sync=_run_sync))
        assert fetch_calls == [{"args": (), "kwargs": {"synchronous_full": True}}]

        fetch_calls.clear()
        await_req = new_request(
            "vault.fetch.await",
            {"request_id": "vreq_123", "timeout": 1.0},
        )
        asyncio.run(req_handler.handle_vault_control_request(await_req, run_sync=_run_sync))
        assert fetch_calls == [{"args": (), "kwargs": {"synchronous_full": True}}]
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


@pytest.mark.parametrize("ships_v1", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("admitted_via_full", [False, True], ids=["normal_first", "vault_full_first"])
def test_try_admitted_sqlite_writer_supports_normal_and_full_admission_and_uses_full_sync(
    tmp_path: Path,
    monkeypatch,
    ships_v1: bool,
    admitted_via_full: bool,
) -> None:
    """try_admitted_sqlite_writer works whether NORMAL or FULL admitted the DB first and enforces FULL sync."""
    db_path = tmp_path / "admitted.sqlite"
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", ships_v1)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        # Before any engine admits the DB in this process, try_admitted_sqlite_writer refuses.
        with pytest.raises(RuntimeError, match="not yet admitted"):
            with sqlite_db.try_admitted_sqlite_writer():
                pass

        admitted = sqlite_db.get_cached_sqlite_engine(db_path, synchronous_full=admitted_via_full)
        with admitted.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == (2 if admitted_via_full else 1)

        with sqlite_db.try_admitted_sqlite_writer() as writer_conn:
            assert writer_conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert writer_conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert writer_conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert writer_conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_prepared_home_writer_enforces_synchronous_full(tmp_path: Path, monkeypatch, journal) -> None:
    """prepared_home_writer explicitly enforces PRAGMA synchronous = FULL (2)."""
    db_path = tmp_path / "home.sqlite"
    run_migrations(db_path)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)

    with sqlite3.connect(db_path) as raw:
        assert raw.execute(f"PRAGMA journal_mode = {journal}").fetchone() == (journal,)
    raw.close()
    with sqlite_db.prepared_home_writer(tmp_path, time.monotonic() + 10.0) as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == journal
        assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == (4096 if journal == "wal" else 1000)
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


def test_readonly_engine_skips_write_side_wal_tuning_pragmas_and_keeps_query_only(
    tmp_path: Path,
) -> None:
    """Read-only engines keep query_only=1 and never issue synchronous or wal_autocheckpoint mutations."""
    db_path = tmp_path / "readonly.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    traced_sql: list[str] = []
    ro_engine = sqlite_db.create_sqlite_engine(db_path, read_only=True)

    @event.listens_for(ro_engine, "connect", insert=True)
    def _attach_trace(dbapi_connection, _connection_record) -> None:
        dbapi_connection.set_trace_callback(traced_sql.append)

    try:
        with ro_engine.connect() as conn:
            connect_sql = list(traced_sql)
            assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            # SQLite defaults remain untouched on read-only handles.
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 1000
            assert conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one() == -1
    finally:
        ro_engine.dispose()
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    lowered = [stmt.lower() for stmt in connect_sql]
    assert not any("synchronous" in stmt for stmt in lowered), connect_sql
    assert not any("wal_autocheckpoint" in stmt for stmt in lowered), connect_sql
    assert not any("journal_size_limit" in stmt for stmt in lowered), connect_sql
    assert any("query_only" in stmt for stmt in lowered), connect_sql


def test_non_wal_fallback_never_sets_synchronous_normal_or_wal_autocheckpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """If PRAGMA journal_mode = WAL does not yield 'wal', synchronous stays FULL (2) and autocheckpoint stays 1000."""
    db_path = tmp_path / "delete_mode.sqlite"
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        assert raw.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
        raw.commit()

    class _RefuseWalCursor(sqlite3.Cursor):
        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().lower() == "pragma journal_mode = wal":
                return super().execute("PRAGMA journal_mode")
            return super().execute(sql, *args, **kwargs)

    class _RefuseWalConnection(loop_writers.CensusConnection):
        def cursor(self, factory=_RefuseWalCursor):
            return super().cursor(factory)

    monkeypatch.setattr(loop_writers, "CensusConnection", _RefuseWalConnection)

    engine = sqlite_db.create_sqlite_engine(db_path, read_only=False)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "delete"
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 1000
    finally:
        engine.dispose()

    # With synchronous_full=True, PRAGMA synchronous = FULL is still executed explicitly even in DELETE mode.
    full_traced_sql: list[str] = []
    full_engine = sqlite_db.create_sqlite_engine(db_path, read_only=False, synchronous_full=True)

    @event.listens_for(full_engine, "connect", insert=True)
    def _trace_full(dbapi_connection, _connection_record) -> None:
        dbapi_connection.set_trace_callback(full_traced_sql.append)

    try:
        with full_engine.connect() as conn:
            connect_sql = list(full_traced_sql)
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "delete"
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 1000
    finally:
        full_engine.dispose()

    assert any("pragma synchronous = full" in stmt.lower() for stmt in connect_sql), connect_sql


def test_raw_migration_open_existing_for_write_explicitly_sets_synchronous_full(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """storage.migrations._open_existing_for_write explicitly executes PRAGMA synchronous = FULL (unbound & bound)."""
    from storage import migrations
    from storage.registry_binding import RegistryBinding

    db_path = tmp_path / "raw_mig.sqlite"
    run_migrations(db_path)

    traced_unbound: list[str] = []
    traced_bound: list[str] = []
    real_connect = sqlite3.connect

    def _traced_connect(target_log: list[str]):
        def _connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(target_log.append)
            return conn
        return _connect

    monkeypatch.setattr(migrations.sqlite3, "connect", _traced_connect(traced_unbound))
    with closing(migrations._open_existing_for_write(db_path, None)) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
    assert any("pragma synchronous = full" in stmt.lower() for stmt in traced_unbound), traced_unbound

    binding = RegistryBinding(db_path)
    monkeypatch.setattr(migrations.sqlite3, "connect", _traced_connect(traced_bound))
    with closing(migrations._open_existing_for_write(db_path, binding)) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
    assert any("pragma synchronous = full" in stmt.lower() for stmt in traced_bound), traced_bound


def test_scheduled_vault_sweeps_use_synchronous_full(tmp_path: Path, monkeypatch) -> None:
    """Vault-only background sweeps in core.scheduled_tasks request synchronous_full=True."""
    from core import scheduled_tasks

    db_path = tmp_path / "vault_sweep.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    monkeypatch.setattr(scheduled_tasks.paths, "get_sqlite_state_path", lambda: db_path)
    real_get_cached = sqlite_db.get_cached_sqlite_engine
    observed_calls: list[dict[str, object]] = []

    def _spy(*args, **kwargs):
        observed_calls.append({"args": args, "kwargs": kwargs})
        return real_get_cached(*args, **kwargs)

    monkeypatch.setattr(scheduled_tasks, "get_cached_sqlite_engine", _spy)

    try:
        svc = object.__new__(scheduled_tasks.ScheduledTaskService)
        svc._schedule_runtime_work_wake = lambda *_a, **_kw: None
        svc._owns_service_instance = lambda: True

        async def _run_sync(fn, *args):
            return fn(*args)

        svc._run_runtime_sync = _run_sync

        svc._scan_vault_callback_work(limit=8, occupied=frozenset(), cursor=None)
        asyncio.run(svc._drain_vault_callbacks())
        assert svc._process_vault_callback_sync({"id": "vreq_missing"}) == "skipped"

        assert len(observed_calls) == 3
        assert all(call["kwargs"] == {"synchronous_full": True} for call in observed_calls), observed_calls
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


def test_migration_lock_private_writers_and_json_import_use_synchronous_full(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Private migration-lock writers (settings/sessions/scope) and JSON import saves all commit on FULL (2)."""
    import json

    from storage.importer import ensure_sqlite_state
    from storage.lock import MigrationFileLock, migration_lock_path_for
    from storage.sessions_service import SQLiteSessionsService
    from storage.settings_service import SQLiteSettingsService

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    # Seed minimal legacy JSON files so ensure_sqlite_state runs _write_parsed_state.
    (state_dir / "settings.json").write_text(json.dumps({"channels": {}}), encoding="utf-8")
    (state_dir / "sessions.json").write_text(json.dumps({"session_mappings": {}}), encoding="utf-8")

    observed_sync_levels: list[tuple[str, int]] = []
    real_settings_save = SQLiteSettingsService.save_state
    real_sessions_save = SQLiteSessionsService.save_state

    def _spy_settings_save(self, *args, **kwargs):
        with self.engine.connect() as conn:
            observed_sync_levels.append(("settings", int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one())))
        return real_settings_save(self, *args, **kwargs)

    def _spy_sessions_save(self, *args, **kwargs):
        with self.engine.connect() as conn:
            observed_sync_levels.append(("sessions", int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one())))
        return real_sessions_save(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteSettingsService, "save_state", _spy_settings_save)
    monkeypatch.setattr(SQLiteSessionsService, "save_state", _spy_sessions_save)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        report = ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="slack")
        assert report.imported is True
        assert observed_sync_levels == [("settings", 2), ("sessions", 2)]

        # Under an active migration lock, sqlite_engine_scope also opens private writable engines on FULL (2).
        with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=5.0):
            with sqlite_db.sqlite_engine_scope(db_path) as scoped_rw:
                with scoped_rw.connect() as conn:
                    assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            with sqlite_db.sqlite_engine_scope(db_path, read_only=True) as scoped_ro:
                with scoped_ro.connect() as conn:
                    assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            with pytest.raises(ValueError, match="Read-only SQLite engines cannot set synchronous_full=True"):
                with sqlite_db.sqlite_engine_scope(db_path, read_only=True, synchronous_full=True):
                    pass
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


@pytest.mark.parametrize(
    ("resource_kind", "resource_id"),
    [("vault_secret", "vlt_1"), ("agent", "agent_1"), ("skill", "skill_1")],
    ids=["vault_secret", "agent", "skill"],
)
def test_org_acl_sync_uses_synchronous_full_for_all_resource_kinds(
    tmp_path: Path,
    monkeypatch,
    resource_kind: str,
    resource_id: str,
) -> None:
    """vibe.remote_access._sync_one_organization commits on FULL for Vault, Agent, and Skill ACL intents."""
    from storage import resource_access_service
    from vibe import remote_access

    db_path = tmp_path / f"acl_{resource_kind}.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()
    seed_engine = sqlite_db.create_sqlite_engine(db_path)
    try:
        with seed_engine.begin() as seed_conn:
            resource_access_service.ensure_resource_policy(
                seed_conn,
                resource_kind=resource_kind,
                resource_id=resource_id,
                organization_id="org-1",
                owner_user_id="owner-1",
                access_level="public",
            )
    finally:
        seed_engine.dispose()
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)

    real_get_cached = sqlite_db.get_cached_sqlite_engine
    observed_calls: list[dict[str, object]] = []
    observed_sync: list[int] = []

    def _spy_get_cached(*args, **kwargs):
        observed_calls.append({"args": args, "kwargs": kwargs})
        eng = real_get_cached(*args, **kwargs)
        with eng.connect() as conn:
            observed_sync.append(int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one()))
        return eng

    monkeypatch.setattr(sqlite_db, "get_cached_sqlite_engine", _spy_get_cached)
    monkeypatch.setattr(
        remote_access,
        "publish_resource_index",
        lambda *_a, **_kw: {"organization_id": "org-1", "resources": []},
    )
    monkeypatch.setattr(
        remote_access,
        "pull_resource_acl_intents",
        lambda *_a, **_kw: {
            "organization_id": "org-1",
            "intents": [
                {
                    "resource_kind": resource_kind,
                    "resource_id": resource_id,
                    "revision": 2,
                    "access_level": "private",
                    "group_ids": [],
                }
            ],
        },
    )
    monkeypatch.setattr(remote_access, "acknowledge_resource_acl_intent", lambda *_a, **_kw: {})

    try:
        result = remote_access._sync_one_organization(None, organization_id="org-1", resources=[])
        assert result["applied"] == 1
        assert result["acknowledged"] == 1
        assert observed_calls == [{"args": (), "kwargs": {"synchronous_full": True}}]
        assert observed_sync == [2]
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


def test_device_pool_detachment_and_settings_writer_use_synchronous_full(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """device_channel_registry.settings_writer and device_pool_erase.reset_pool receipts commit on FULL (2)."""
    from storage import device_channel_registry, device_pool_erase
    from vibe import binding_admission

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    mobile_dir = state_dir / "mobile"
    mobile_dir.mkdir()
    (mobile_dir / "marker.txt").write_text("device-pool-data", encoding="utf-8")

    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()
    monkeypatch.setattr("config.paths.get_state_dir", lambda: state_dir)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(binding_admission, "owns_reset_admission", lambda: True)
    monkeypatch.setattr(binding_admission, "reset_in_progress", lambda: True)

    observed_sync: list[tuple[str, int]] = []
    real_begin = device_pool_erase.begin
    real_fence = device_pool_erase._fence

    def _spy_begin(reg, *, reset=False):
        observed_sync.append(("begin", int(reg.exec_driver_sql("PRAGMA synchronous").scalar_one())))
        return real_begin(reg, reset=reset)

    def _spy_fence(reg, item, *, clear=False):
        observed_sync.append(("fence", int(reg.exec_driver_sql("PRAGMA synchronous").scalar_one())))
        return real_fence(reg, item, clear=clear)

    monkeypatch.setattr(device_pool_erase, "begin", _spy_begin)
    monkeypatch.setattr(device_pool_erase, "_fence", _spy_fence)

    try:
        with device_channel_registry.settings_writer() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2

        device_pool_erase.reset_pool({"phase": "health", "operation": "reset-op-1"})
        assert observed_sync == [("begin", 2), ("fence", 2)]
        assert not mobile_dir.exists()
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


@pytest.mark.parametrize(
    ("clearing", "expected_sync"),
    [(True, 2), (False, 1)],
    ids=["remote_clear_full", "remote_read_normal"],
)
def test_remote_device_health_access_uses_synchronous_full_when_clearing(
    tmp_path: Path,
    monkeypatch,
    clearing: bool,
    expected_sync: int,
) -> None:
    """Remote _device_health_access(clearing=True) yields a FULL connection so pool.begin commits receipts on FULL."""
    from contextlib import nullcontext

    from config import v2_config
    from storage import device_functions, device_pool_erase, remote_access_authorization_service
    from vibe import account_session_revoke, authorization, binding_admission, remote_access, ui_server

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    mobile_dir = state_dir / "mobile"
    mobile_dir.mkdir()
    (mobile_dir / "marker.txt").write_text("device-pool-data", encoding="utf-8")

    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()
    monkeypatch.setattr("config.paths.get_state_dir", lambda: state_dir)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)

    fake_ctx = SimpleNamespace(
        can_read_instance=True,
        is_remote=True,
        subject="user-1",
        instance_id="inst-1",
        is_instance_owner=True,
        instance_access_source="owner",
    )
    fake_cfg = SimpleNamespace(
        remote_access=SimpleNamespace(
            vibe_cloud=SimpleNamespace(enabled=True, instance_id="inst-1"),
        )
    )
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: fake_ctx)
    monkeypatch.setattr(ui_server, "_load_remote_access_config", lambda: fake_cfg)
    monkeypatch.setattr(v2_config, "config_file_lock", lambda: nullcontext())
    monkeypatch.setattr(authorization, "current_invocation_authority", lambda: None)
    monkeypatch.setattr(authorization, "context_from_session_payload", lambda _payload: fake_ctx)
    monkeypatch.setattr(binding_admission, "reset_in_progress", lambda: False)
    monkeypatch.setattr(account_session_revoke, "pairing_epoch", lambda _cfg: 1)
    monkeypatch.setattr(remote_access, "device_binding", lambda _cfg: "binding-1")
    monkeypatch.setattr(
        remote_access,
        "resolve_current_authorization",
        lambda *_a, **_kw: SimpleNamespace(state="active", reason=None, current=True, payload={"sub": "user-1"}),
    )
    monkeypatch.setattr(remote_access, "live_authorization_is_current", lambda *_a, **_kw: True)
    monkeypatch.setattr(device_functions, "live_caller", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        remote_access_authorization_service,
        "current_instance_binding_generation",
        lambda ensure=False: 1,
    )

    viewer = ("binding-1", "user-1", False, "sid-1")
    try:
        with ui_server.app.test_request_context("/api/devices/storage/clear", method="POST"):
            ui_server.g.remote_session_identity = SimpleNamespace(session_id="sid-1")
            with ui_server._device_health_access(viewer, clearing=clearing) as (_live, reg, _identity):
                assert reg is not None
                assert reg.exec_driver_sql("PRAGMA synchronous").scalar_one() == expected_sync
                if clearing:
                    item = device_pool_erase.begin(reg)
                    assert item is not None
                    assert reg.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
        if clearing:
            with sqlite_db.get_cached_sqlite_engine(db_path).connect() as verify_conn:
                assert device_pool_erase._get(verify_conn, device_pool_erase.INTENT) is not None
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


def test_explicit_caller_wal_autocheckpoint_zero_override_is_preserved(tmp_path: Path) -> None:
    """Callers can still override PRAGMA wal_autocheckpoint = 0 on a connection for snapshot/backup flows."""
    db_path = tmp_path / "override.sqlite"
    engine = sqlite_db.create_sqlite_engine(db_path, read_only=False)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            conn.exec_driver_sql("PRAGMA wal_autocheckpoint = 0")
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 0

            conn.exec_driver_sql("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
            conn.exec_driver_sql("INSERT INTO items (id, body) VALUES (1, ?)", ("x" * 2048,))
            conn.commit()
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 0

            wal_path = Path(f"{db_path}-wal")
            assert wal_path.exists() and wal_path.stat().st_size > 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("synchronous_full", [False, True], ids=["normal", "full"])
def test_wal_durability_survives_checkpoint_and_engine_reopen(tmp_path: Path, synchronous_full: bool) -> None:
    """Committed rows under both NORMAL and FULL WAL engines survive checkpoint and reopen cleanly."""
    db_path = tmp_path / f"durability_{'full' if synchronous_full else 'normal'}.sqlite"
    wal_path = Path(f"{db_path}-wal")
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False, synchronous_full=synchronous_full)
    try:
        with engine.begin() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == (2 if synchronous_full else 1)
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            conn.exec_driver_sql("CREATE TABLE durable_rows (id INTEGER PRIMARY KEY, payload TEXT)")
            for idx in range(64):
                conn.exec_driver_sql(
                    "INSERT INTO durable_rows (id, payload) VALUES (?, ?)",
                    (idx, f"row-{idx}-" + ("v" * 2048)),
                )

        assert wal_path.exists() and wal_path.stat().st_size >= 32 * 1024
        stats = sqlite_db.checkpoint_sqlite_wal(db_path, min_wal_bytes=32 * 1024, busy_timeout_ms=250)
        assert stats is not None
        assert stats["busy"] == 0
        assert stats["truncated"] is True
        assert stats["wal_bytes_after"] == 0

        # Write another batch after truncation, then dispose cleanly without explicit checkpoint.
        with engine.begin() as conn:
            for idx in range(64, 128):
                conn.exec_driver_sql(
                    "INSERT INTO durable_rows (id, payload) VALUES (?, ?)",
                    (idx, f"row-{idx}-" + ("w" * 512)),
                )
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    with closing(sqlite3.connect(db_path)) as verify:
        assert verify.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert verify.execute("SELECT COUNT(*) FROM durable_rows").fetchone() == (128,)
        assert verify.execute("SELECT payload FROM durable_rows WHERE id = 0").fetchone()[0].startswith("row-0-")
        assert verify.execute("SELECT payload FROM durable_rows WHERE id = 127").fetchone()[0].startswith("row-127-")


def _read_wal_checkpoint_seq(wal_path: Path) -> int:
    """Read SQLite's WAL header checkpoint sequence number (bytes 12..16, big-endian uint32)."""
    if not wal_path.exists() or wal_path.stat().st_size < 16:
        return 0
    with wal_path.open("rb") as fh:
        header = fh.read(16)
    if len(header) < 16:
        return 0
    return struct.unpack(">I", header[12:16])[0]


def test_higher_wal_autocheckpoint_reduces_auto_checkpoint_cycles_on_hot_updates(tmp_path: Path) -> None:
    """4096-page autocheckpoint triggers far fewer WAL checkpoint cycles than SQLite's 1000-page default."""
    tx_count = 1600
    payload = "p" * 2500

    # Baseline: SQLite defaults (synchronous=FULL, wal_autocheckpoint=1000).
    baseline_db = tmp_path / "baseline_full_1000.sqlite"
    baseline_wal = Path(f"{baseline_db}-wal")
    with closing(sqlite3.connect(baseline_db)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA wal_autocheckpoint = 1000")
        conn.execute("CREATE TABLE hot (id INTEGER PRIMARY KEY, seq INTEGER, payload TEXT)")
        conn.execute("INSERT INTO hot (id, seq, payload) VALUES (1, 0, ?)", (payload,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        baseline_seq_start = _read_wal_checkpoint_seq(baseline_wal)
        for seq in range(1, tx_count + 1):
            conn.execute("UPDATE hot SET seq = ?, payload = ? WHERE id = 1", (seq, f"{seq:06d}:{payload}"))
            conn.commit()
        baseline_checkpoints = _read_wal_checkpoint_seq(baseline_wal) - baseline_seq_start
        assert conn.execute("SELECT seq FROM hot WHERE id = 1").fetchone() == (tx_count,)

    # Tuned production engine: synchronous=NORMAL, wal_autocheckpoint=4096.
    tuned_db = tmp_path / "tuned_normal_4096.sqlite"
    tuned_wal = Path(f"{tuned_db}-wal")
    engine = sqlite_db.create_sqlite_engine(tuned_db, read_only=False)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 4096
            conn.exec_driver_sql("CREATE TABLE hot (id INTEGER PRIMARY KEY, seq INTEGER, payload TEXT)")
            conn.exec_driver_sql("INSERT INTO hot (id, seq, payload) VALUES (1, 0, ?)", (payload,))
            conn.commit()
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            tuned_seq_start = _read_wal_checkpoint_seq(tuned_wal)
            for seq in range(1, tx_count + 1):
                conn.exec_driver_sql(
                    "UPDATE hot SET seq = ?, payload = ? WHERE id = 1",
                    (seq, f"{seq:06d}:{payload}"),
                )
                conn.commit()
            tuned_checkpoints = _read_wal_checkpoint_seq(tuned_wal) - tuned_seq_start
            assert conn.exec_driver_sql("SELECT seq FROM hot WHERE id = 1").scalar_one() == tx_count
    finally:
        engine.dispose()

    # 1,600 commits writing ~2 pages each (~3,200 WAL frames) trigger multiple auto-checkpoints
    # at the 1,000-page default, while 4,096-page autocheckpoint coalesces them with fewer resets.
    assert baseline_checkpoints >= 2
    assert tuned_checkpoints < baseline_checkpoints
