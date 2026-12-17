"""Contracts for SQLite PRAGMA journal_size_limit and periodic off-loop WAL truncation."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from core import controller as controller_module
from core import device_channel_release
from core.controller import Controller
from storage import db as sqlite_db
from storage import loop_writers
from storage.migrations import run_migrations


def _grow_wal_above(engine, wal_path: Path, min_bytes: int) -> int:
    """Write rows until ``wal_path`` reaches at least ``min_bytes`` without truncating."""
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER PRIMARY KEY, payload TEXT)")
        payload = "x" * 4096
        for _ in range(64):
            conn.exec_driver_sql("INSERT INTO wal_probe (payload) VALUES (?)", (payload,))
            if wal_path.exists() and wal_path.stat().st_size >= min_bytes:
                break
    assert wal_path.exists()
    size = wal_path.stat().st_size
    assert size >= min_bytes
    return size


def test_journal_size_limit_set_on_writable_only_with_zero_connect_writes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Writable engines set PRAGMA journal_size_limit=64 MiB with zero extra writes; read-only skips it."""
    db_path = tmp_path / "pragmas.sqlite"
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    monkeypatch.setattr(loop_writers, "_totals", {})
    monkeypatch.setattr(loop_writers, "_changed_since_summary", False)
    monkeypatch.setattr(loop_writers, "_last_summary_at", float("inf"))
    monkeypatch.setattr(loop_writers, "_loop_thread", None)
    loop_writers.bind_loop_thread()

    rw_engine = sqlite_db.create_sqlite_engine(db_path, read_only=False)
    ro_engine = sqlite_db.create_sqlite_engine(db_path, read_only=True)
    try:
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert (
                conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one()
                == sqlite_db.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
                == 64 * 1024 * 1024
            )
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == sqlite_db.SQLITE_BUSY_TIMEOUT_MS == 5000

        with ro_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            # Read-only connections never configure journal_size_limit, leaving SQLite's default (-1).
            assert conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one() == -1
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == sqlite_db.SQLITE_BUSY_TIMEOUT_MS == 5000

        # Already-WAL DB incurred zero tracked connect-time writes.
        pragma_writes = sum(
            int(totals[0])
            for site, totals in loop_writers._totals.items()
            if site and site[0][0].endswith("storage/db.py") and site[0][2] == "_set_sqlite_pragmas"
        )
        assert pragma_writes == 0
    finally:
        rw_engine.dispose()
        ro_engine.dispose()
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_checkpoint_sqlite_wal_truncates_large_wal_and_preserves_pool_and_busy_timeout(
    tmp_path: Path,
) -> None:
    """Above-threshold WAL stays large under PASSIVE reuse and is truncated to 0 by checkpoint_sqlite_wal."""
    db_path = tmp_path / "truncate.sqlite"
    wal_path = Path(f"{db_path}-wal")
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    threshold = 32 * 1024
    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    try:
        wal_before = _grow_wal_above(rw_engine, wal_path, threshold)

        # Before: passive checkpointing leaves the -wal file large on disk.
        with rw_engine.connect() as conn:
            passive = conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            assert passive is not None and int(passive[0]) == 0
        assert wal_path.stat().st_size == wal_before

        physical_connects = 0

        @event.listens_for(rw_engine, "connect")
        def _count_connect(_dbapi_conn, _record) -> None:
            nonlocal physical_connects
            physical_connects += 1

        stats = sqlite_db.checkpoint_sqlite_wal(db_path, min_wal_bytes=threshold, busy_timeout_ms=250)
        assert stats is not None
        assert stats["wal_bytes_before"] == wal_before
        assert stats["wal_bytes_after"] == 0
        assert stats["busy"] == 0
        assert stats["log"] == stats["checkpointed"]
        assert stats["truncated"] is True
        assert wal_path.stat().st_size == 0
        # Warm pooled connection was reused with zero reconnects, and busy_timeout is back to 5000.
        assert physical_connects == 0
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_checkpoint_sqlite_wal_active_reader_returns_quickly_and_truncates_after_commit(
    tmp_path: Path,
) -> None:
    """An active reader causes a bounded busy=1 return (<1s) with busy_timeout restored; next call truncates."""
    db_path = tmp_path / "reader_pin.sqlite"
    wal_path = Path(f"{db_path}-wal")
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    threshold = 32 * 1024
    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    try:
        with rw_engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE wal_probe (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.exec_driver_sql("INSERT INTO wal_probe (payload) VALUES (?)", ("seed",))

        with closing(sqlite3.connect(db_path, isolation_level=None)) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT count(*) FROM wal_probe").fetchone() == (1,)

            wal_before = _grow_wal_above(rw_engine, wal_path, threshold)

            started = time.monotonic()
            busy_stats = sqlite_db.checkpoint_sqlite_wal(
                db_path,
                min_wal_bytes=threshold,
                busy_timeout_ms=100,
            )
            elapsed = time.monotonic() - started

            assert elapsed < 1.0
            assert busy_stats is not None
            assert busy_stats["busy"] == 1
            assert busy_stats["truncated"] is False
            assert busy_stats["wal_bytes_before"] == wal_before
            assert busy_stats["wal_bytes_after"] >= threshold
            with rw_engine.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000

            reader.execute("COMMIT")

        done_stats = sqlite_db.checkpoint_sqlite_wal(
            db_path,
            min_wal_bytes=threshold,
            busy_timeout_ms=100,
        )
        assert done_stats is not None
        assert done_stats["busy"] == 0
        assert done_stats["truncated"] is True
        assert done_stats["wal_bytes_after"] == 0
        assert wal_path.stat().st_size == 0
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


@pytest.mark.parametrize(
    ("error", "expect_raise"),
    [
        (sqlite3.OperationalError("database is locked"), False),
        (RuntimeError("unexpected checkpoint error"), True),
    ],
)
def test_checkpoint_sqlite_wal_restores_busy_timeout_when_truncate_raises(
    tmp_path: Path,
    monkeypatch,
    error: Exception,
    expect_raise: bool,
) -> None:
    """Pooled connection busy_timeout is restored to 5000 even if TRUNCATE raises."""
    db_path = tmp_path / "error_restore.sqlite"
    wal_path = Path(f"{db_path}-wal")
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    threshold = 16 * 1024
    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    try:
        _grow_wal_above(rw_engine, wal_path, threshold)

        real_connect = rw_engine.connect

        class _FailingTruncateConnection:
            def __init__(self, inner) -> None:
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def exec_driver_sql(self, statement: str, *args, **kwargs):
                if "wal_checkpoint(TRUNCATE)" in statement:
                    raise error
                return self._inner.exec_driver_sql(statement, *args, **kwargs)

            def invalidate(self) -> None:
                self._inner.invalidate()

        monkeypatch.setattr(rw_engine, "connect", lambda: _FailingTruncateConnection(real_connect()))

        if expect_raise:
            with pytest.raises(RuntimeError, match="unexpected checkpoint error"):
                sqlite_db.checkpoint_sqlite_wal(db_path, min_wal_bytes=threshold, busy_timeout_ms=75)
        else:
            result = sqlite_db.checkpoint_sqlite_wal(db_path, min_wal_bytes=threshold, busy_timeout_ms=75)
            assert result is None

        monkeypatch.setattr(rw_engine, "connect", real_connect)
        with rw_engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_checkpoint_sqlite_wal_skips_sqlite_below_threshold_or_when_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Absent DB/WAL and below-threshold WAL return None with zero engine checkout."""
    engine_calls: list[object] = []
    real_scope = sqlite_db.sqlite_engine_scope

    def _forbid_scope(*args, **kwargs):
        engine_calls.append((args, kwargs))
        return real_scope(*args, **kwargs)

    # 1. Non-existent database: returns None and never creates the file.
    missing_db = tmp_path / "missing.sqlite"
    monkeypatch.setattr(sqlite_db, "sqlite_engine_scope", _forbid_scope)
    assert sqlite_db.checkpoint_sqlite_wal(missing_db, min_wal_bytes=1024) is None
    assert not missing_db.exists()
    assert engine_calls == []

    # 2. Existing database with small WAL below threshold: skips SQLite completely.
    monkeypatch.setattr(sqlite_db, "sqlite_engine_scope", real_scope)
    db_path = tmp_path / "small.sqlite"
    wal_path = Path(f"{db_path}-wal")
    run_migrations(db_path)
    sqlite_db.dispose_cached_sqlite_engines(db_path)

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    try:
        wal_size = _grow_wal_above(rw_engine, wal_path, 4096)
        monkeypatch.setattr(sqlite_db, "sqlite_engine_scope", _forbid_scope)
        assert sqlite_db.checkpoint_sqlite_wal(db_path, min_wal_bytes=wal_size + 1) is None
        assert engine_calls == []
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)


def test_checkpoint_sqlite_wal_reuses_symlinked_bound_engine_under_ships_v1(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Under SHIPS_V1 symlink layouts, checkpoint_sqlite_wal stats the target WAL and shares the bound pool."""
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
    try:
        rw_engine = sqlite_db.get_cached_sqlite_engine(link_db)
        expected_key = (link_db.expanduser().absolute(), False, True, False, False)
        assert list(sqlite_db._cached_engines.keys()) == [expected_key]

        real_wal = Path(f"{real_db}-wal")
        _grow_wal_above(rw_engine, real_wal, 32 * 1024)

        stats = sqlite_db.checkpoint_sqlite_wal(link_db, min_wal_bytes=32 * 1024, busy_timeout_ms=250)
        assert stats is not None
        assert stats["truncated"] is True
        assert stats["wal_bytes_after"] == 0
        assert real_wal.stat().st_size == 0
        assert list(sqlite_db._cached_engines.keys()) == [expected_key]
        assert sqlite_db._cached_engines[expected_key] is rw_engine
    finally:
        sqlite_db.dispose_cached_sqlite_engines(link_db)


def test_controller_periodic_cleanup_checkpoints_wal_off_loop_with_interval_throttle(
    monkeypatch,
) -> None:
    """Controller.periodic_cleanup runs checkpoint_sqlite_wal off-loop at most once per 5 minutes."""
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(claude=SimpleNamespace(idle_timeout_seconds=0), codex=None)
    controller.session_handler = SimpleNamespace(
        evict_idle_sessions=AsyncMock(),
        reap_orphaned_claude_sessions=AsyncMock(),
    )
    controller.agent_service = SimpleNamespace(agents={}, retry_pending=AsyncMock())
    controller._maybe_cleanup_vault_wal = AsyncMock()

    # Monotonic clock values across 4 sweeps:
    # sweep 1 (t=100): first run -> runs
    # sweep 2 (t=200): +100s < 300s -> skipped
    # sweep 3 (t=399): +299s < 300s -> skipped
    # sweep 4 (t=400): +300s >= 300s -> runs again
    sweep_times = [100.0, 200.0, 399.0, 400.0]
    current_time = sweep_times[0]
    monkeypatch.setattr(controller_module.time, "monotonic", lambda: current_time)

    loop_thread_id: int | None = None
    call_threads: list[int] = []

    def _fake_checkpoint():
        call_threads.append(threading.get_ident())
        return None

    monkeypatch.setattr(sqlite_db, "checkpoint_sqlite_wal", _fake_checkpoint)

    sweeps = 0

    async def _fake_sleep(_seconds):
        nonlocal sweeps, loop_thread_id, current_time
        if loop_thread_id is None:
            loop_thread_id = threading.get_ident()
        if sweeps >= len(sweep_times):
            raise asyncio.CancelledError
        current_time = sweep_times[sweeps]
        sweeps += 1

    monkeypatch.setattr(controller_module.asyncio, "sleep", _fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Controller.periodic_cleanup(controller))

    assert len(call_threads) == 2
    assert loop_thread_id is not None
    assert all(tid != loop_thread_id for tid in call_threads)
    assert controller._last_sqlite_wal_checkpoint_at == 400.0


def test_controller_periodic_cleanup_skips_wal_checkpoint_during_shutdown(monkeypatch) -> None:
    """_maybe_checkpoint_sqlite_wal is a no-op once shutdown has been requested."""
    controller = object.__new__(Controller)
    controller._shutdown_requested = True

    called = False

    def _fake_checkpoint():
        nonlocal called
        called = True

    monkeypatch.setattr(sqlite_db, "checkpoint_sqlite_wal", _fake_checkpoint)
    asyncio.run(Controller._maybe_checkpoint_sqlite_wal(controller))
    assert called is False
