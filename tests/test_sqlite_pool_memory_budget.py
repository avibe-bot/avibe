"""Focused tests for SQLite per-connection page cache budget, pool sizing, and aggregate pool stats."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool, StaticPool

from storage import db as sqlite_db
from storage.migrations import run_migrations

_EXPECTED_STAT_KEYS = {
    "cached_engines",
    "writable_engines",
    "readonly_engines",
    "pool_size",
    "checkedin",
    "checkedout",
    "overflow",
}


def test_sqlite_pool_budget_and_pragmas_across_writable_readonly_and_binding_read(tmp_path: Path) -> None:
    """Writable, read-only, and binding-read pools enforce 4/2/1 idle sizing, 16 overflow, and -4096 cache_size."""
    db_path = tmp_path / "budget.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
        ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
        binding_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True, binding_read=True)

        assert len({rw_engine, ro_engine, binding_engine}) == 3

        assert sqlite_db.SQLITE_POOL_SIZE == 4
        assert sqlite_db.SQLITE_READ_ONLY_POOL_SIZE == 2
        assert sqlite_db.SQLITE_BINDING_READ_POOL_SIZE == 1
        assert sqlite_db.SQLITE_MAX_OVERFLOW == 16
        assert sqlite_db.SQLITE_CACHE_SIZE_PRAGMA == -4096
        assert sqlite_db.SQLITE_BUSY_TIMEOUT_MS == 5000
        assert sqlite_db.SQLITE_PROBE_BUSY_TIMEOUT_MS == 1000
        assert sqlite_db.SQLITE_JOURNAL_SIZE_LIMIT_BYTES == 64 * 1024 * 1024

        expected = [
            (rw_engine, 4, 0),
            (ro_engine, 2, 1),
            (binding_engine, 1, 1),
        ]
        for engine, expected_pool_size, expected_query_only in expected:
            assert engine.pool.size() == expected_pool_size
            assert engine.pool._max_overflow == 16
            with engine.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA cache_size").scalar_one() == -4096
                assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == expected_query_only
                assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
                if expected_query_only == 0:
                    assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
                    assert (
                        conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one()
                        == sqlite_db.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
                    )

        with pytest.raises(ValueError, match="Binding admission is read-only"):
            sqlite_db.get_cached_sqlite_engine(db_path, read_only=False, binding_read=True)
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


@pytest.mark.parametrize(
    ("read_only", "binding_read", "expected_pool_size", "burst_size"),
    [
        (False, False, 4, 8),
        (True, False, 2, 6),
        (True, True, 1, 5),
    ],
    ids=["writable", "readonly", "binding_read"],
)
def test_sqlite_pool_burst_overflow_and_idle_shrinkage(
    tmp_path: Path,
    read_only: bool,
    binding_read: bool,
    expected_pool_size: int,
    burst_size: int,
) -> None:
    """Burst checkouts above pool_size use overflow and drop back to <= pool_size idle handles on checkin."""
    db_path = tmp_path / "burst.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=read_only, binding_read=binding_read)
        conns = [engine.connect() for _ in range(burst_size)]
        try:
            for conn in conns:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1

            during = sqlite_db.sqlite_pool_stats()
            assert during["checkedout"] == burst_size
            assert during["overflow"] == burst_size - expected_pool_size
            assert during["checkedin"] == 0
        finally:
            for conn in conns:
                conn.close()

        after = sqlite_db.sqlite_pool_stats()
        assert after["pool_size"] == expected_pool_size
        assert after["checkedin"] == expected_pool_size
        assert after["checkedout"] == 0
        assert after["overflow"] == 0
    finally:
        sqlite_db.dispose_cached_sqlite_engines()


def test_sqlite_pool_stats_reports_privacy_safe_exact_counts_across_lifecycle(tmp_path: Path) -> None:
    """sqlite_pool_stats emits only static integer counters across fresh, active, idle, non-QueuePool, and disposed states."""
    canary_dir = tmp_path / "secret-tenant-canary-path"
    canary_dir.mkdir()
    db_path = canary_dir / "vibe.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines()

    try:
        empty = sqlite_db.sqlite_pool_stats()
        assert empty == {
            "cached_engines": 0,
            "writable_engines": 0,
            "readonly_engines": 0,
            "pool_size": 0,
            "checkedin": 0,
            "checkedout": 0,
            "overflow": 0,
        }

        rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
        ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
        binding_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True, binding_read=True)

        connect_events = 0

        @event.listens_for(rw_engine, "connect")
        @event.listens_for(ro_engine, "connect")
        @event.listens_for(binding_engine, "connect")
        def _count_connect(_dbapi_conn, _record) -> None:
            nonlocal connect_events
            connect_events += 1

        # Fresh engines: inspecting stats must not open connections or leak negative overflow.
        fresh = sqlite_db.sqlite_pool_stats()
        assert connect_events == 0
        assert set(fresh.keys()) == _EXPECTED_STAT_KEYS
        assert all(type(v) is int and v >= 0 for v in fresh.values())
        assert "secret-tenant-canary-path" not in repr(fresh)
        assert fresh == {
            "cached_engines": 3,
            "writable_engines": 1,
            "readonly_engines": 2,
            "pool_size": 7,
            "checkedin": 0,
            "checkedout": 0,
            "overflow": 0,
        }

        # Mixed active + overflow on rw while ro & binding_read remain idle/unconnected:
        # negative unused-slot counters on ro/binding_read must not mask positive rw overflow.
        rw_conns = [rw_engine.connect() for _ in range(6)]
        ro_conn = ro_engine.connect()
        try:
            active = sqlite_db.sqlite_pool_stats()
            assert active == {
                "cached_engines": 3,
                "writable_engines": 1,
                "readonly_engines": 2,
                "pool_size": 7,
                "checkedin": 0,
                "checkedout": 7,
                "overflow": 2,
            }
        finally:
            ro_conn.close()
            for conn in rw_conns:
                conn.close()

        # After checkin: rw holds 4 idle, ro holds 1 idle, binding_read holds 0 idle.
        idle = sqlite_db.sqlite_pool_stats()
        assert idle == {
            "cached_engines": 3,
            "writable_engines": 1,
            "readonly_engines": 2,
            "pool_size": 7,
            "checkedin": 5,
            "checkedout": 0,
            "overflow": 0,
        }

        # Non-QueuePool engines in _cached_engines must be counted cleanly without raising.
        null_engine = create_engine("sqlite:///:memory:", poolclass=NullPool)
        static_engine = create_engine("sqlite:///:memory:", poolclass=StaticPool)
        null_key = (tmp_path / "null.sqlite", True, False, False)
        static_key = (tmp_path / "static.sqlite", False, False, False)
        with sqlite_db._cached_engine_lock:
            sqlite_db._cached_engines[null_key] = null_engine
            sqlite_db._cached_engines[static_key] = static_engine
        try:
            mixed = sqlite_db.sqlite_pool_stats()
            assert mixed == {
                "cached_engines": 5,
                "writable_engines": 2,
                "readonly_engines": 3,
                "pool_size": 7,
                "checkedin": 5,
                "checkedout": 0,
                "overflow": 0,
            }
        finally:
            with sqlite_db._cached_engine_lock:
                sqlite_db._cached_engines.pop(null_key, None)
                sqlite_db._cached_engines.pop(static_key, None)
            null_engine.dispose()
            static_engine.dispose()
    finally:
        sqlite_db.dispose_cached_sqlite_engines()

    disposed = sqlite_db.sqlite_pool_stats()
    assert disposed == {
        "cached_engines": 0,
        "writable_engines": 0,
        "readonly_engines": 0,
        "pool_size": 0,
        "checkedin": 0,
        "checkedout": 0,
        "overflow": 0,
    }
