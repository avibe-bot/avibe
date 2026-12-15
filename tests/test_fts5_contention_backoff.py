"""Contracts for FTS5 background maintenance contention backoff, timeout capping, and passive WAL checkpoints.

Protects:
- Background FTS5 legacy prune and initial backfill cap ``PRAGMA busy_timeout``
  to ``_BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS`` (50 ms) strictly outside active
  transactions, yield in <1 s when a foreground writer holds ``BEGIN IMMEDIATE``,
  leave cursors intact, and restore ``PRAGMA busy_timeout = 5000`` on the pool.
- Seamless resumption from the exact cursor once the foreground writer commits,
  with zero lost or skipped rows and passing FTS5 ``integrity-check``.
- Exponential contention backoff in ``run_pass`` (``0.5s -> 1s -> 2s -> 4s ->
  8s -> 15s`` cap), zero SQL probes while inside an active backoff window, and
  immediate reset to base pace on the first uncontended batch.
- Cooperative pause (``_PRUNE_BATCH_YIELD_SECONDS``) between consecutive
  non-empty legacy prune batches in background workers (``cancel_event`` set)
  without slowing synchronous ``run_pass(engine)`` callers or zero-delete scans.
- ``conn.invalidate()`` pool eviction if restoring ``PRAGMA busy_timeout`` fails,
  so a lowered timeout can never leak back into the shared connection pool.
- Periodic non-blocking ``PRAGMA wal_checkpoint(PASSIVE)`` during large legacy
  prune bursts (accumulating across batches and passes), executed strictly
  outside any write transaction under the capped ``busy_timeout``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from threading import Event
import time
from typing import Any

import pytest
from sqlalchemy import event

from storage import message_search_index as search_index, messages_service
from storage.db import SQLITE_BUSY_TIMEOUT_MS, create_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.test_fts5_non_searchable_prune import _read_prune_meta, _seed_legacy_pre_5430_db
from tests.test_message_search import _insert_msg, _seed_scope, _seed_session


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    eng = create_sqlite_engine()
    yield eng
    eng.dispose()


def _search_ids(engine, query: str) -> list[str]:
    with engine.connect() as conn:
        res = messages_service.search_messages(conn, query=query, limit=200)
    return [m["id"] for s in res["sessions"] for m in s["matches"]]


def test_prune_yields_under_1s_on_foreground_write_lock_and_resumes_cleanly(engine) -> None:
    _, searchable_ids = _seed_legacy_pre_5430_db(
        engine,
        searchable_count=20,
        non_searchable_count=150,
        orphan_count=4,
        oversized_non_searchable_count=2,
    )
    expected_before = _search_ids(engine, "legacyneedle")
    assert set(expected_before) == searchable_ids

    # Advance one batch so state_meta holds a live mid-prune cursor before contention hits.
    assert search_index.run_batch(engine) == "pending"
    cursor_before_lock = _read_prune_meta(engine)
    assert cursor_before_lock is not None
    assert cursor_before_lock["done"] is False
    assert cursor_before_lock["pruned"] == search_index.PRUNE_DELETE_BATCH
    with engine.connect() as conn:
        docs_before_lock = conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one()

    observed_pragmas_in_tx: list[tuple[str, bool]] = []
    observed_begin_timeouts: list[int] = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        upper = statement.strip().upper()
        driver_conn = conn.connection.driver_connection
        if upper.startswith("PRAGMA BUSY_TIMEOUT"):
            observed_pragmas_in_tx.append((statement, bool(driver_conn.in_transaction)))
        elif upper == "BEGIN IMMEDIATE":
            timeout_val = driver_conn.execute("PRAGMA busy_timeout").fetchone()[0]
            observed_begin_timeouts.append(int(timeout_val))

    with engine.connect() as foreground_writer:
        foreground_writer.exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(engine, "before_cursor_execute", observe)
        try:
            started = time.monotonic()
            outcome = search_index._run_batch_detailed(engine)
            elapsed = time.monotonic() - started
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        foreground_writer.commit()

    assert outcome.status == "pending"
    assert outcome.contended is True
    assert outcome.kind == "prune"
    assert outcome.pruned_rows == 0
    assert elapsed < 1.0, f"background prune waited {elapsed:.3f}s instead of yielding under 1s"
    assert observed_begin_timeouts == [search_index._BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS]
    assert observed_pragmas_in_tx
    assert all(not in_tx for _, in_tx in observed_pragmas_in_tx), observed_pragmas_in_tx

    # Cursor, document count, and pooled connection busy_timeout are all preserved.
    assert _read_prune_meta(engine) == cursor_before_lock
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == docs_before_lock

    # Once foreground writer committed, run_pass resumes seamlessly from the exact cursor.
    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        remaining = {r[0] for r in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()}
        assert remaining == searchable_ids
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == len(searchable_ids)
        conn.exec_driver_sql("INSERT INTO message_search_fts(message_search_fts) VALUES('integrity-check')")
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS
    assert _search_ids(engine, "legacyneedle") == expected_before
    meta_done = _read_prune_meta(engine)
    assert meta_done is not None and meta_done["done"] is True and meta_done["pruned"] == 150 + 4 + 2


def test_backfill_yields_under_1s_on_foreground_write_lock_and_resumes_cleanly(engine) -> None:
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_bf", "Backfill")
        for idx in range(36):
            _insert_msg(
                conn,
                scope,
                "ses_bf",
                "user",
                f"backfillneedle item {idx}",
                f"2026-11-01T00:00:{idx:02d}Z",
                msg_type="user",
                msg_id=f"bf_{idx:03d}",
            )

    # First backfill batch advances cursor partway (16 of 36 rows).
    assert search_index.run_batch(engine) == "pending"
    with engine.connect() as conn:
        cursor_before = conn.exec_driver_sql("SELECT cursor, ready FROM message_search_state WHERE id = 1").one()
        assert cursor_before.ready == 0 and cursor_before.cursor is not None

    with engine.connect() as foreground_writer:
        foreground_writer.exec_driver_sql("BEGIN IMMEDIATE")
        started = time.monotonic()
        outcome = search_index._run_batch_detailed(engine)
        elapsed = time.monotonic() - started
        foreground_writer.commit()

    assert outcome.status == "pending"
    assert outcome.contended is True
    assert outcome.kind == "backfill"
    assert elapsed < 1.0
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS
        assert conn.exec_driver_sql("SELECT cursor, ready FROM message_search_state WHERE id = 1").one() == cursor_before

    # After foreground writer commits, run_pass finishes backfill with integrity-check OK.
    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT ready FROM message_search_state WHERE id = 1").scalar_one() == 1
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 36
        conn.exec_driver_sql("INSERT INTO message_search_fts(message_search_fts) VALUES('integrity-check')")
    assert len(_search_ids(engine, "backfillneedle")) == 36


def test_run_pass_exponential_backoff_progression_cap_and_reset_on_uncontended_success(
    engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=5,
        non_searchable_count=200,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    # Use a tiny busy_timeout so 7 consecutive real SQLITE_BUSY hits complete in milliseconds.
    monkeypatch.setattr(search_index, "_BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS", 5)

    clock = [100.0]
    monkeypatch.setattr(search_index.time, "monotonic", lambda: clock[0])

    expected_delays = [0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0]
    cancel_event = Event()
    with engine.connect() as foreground_writer:
        foreground_writer.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            for expected_streak, expected_delay in enumerate(expected_delays, start=1):
                status = search_index.run_pass(engine, cancel_event=cancel_event)
                assert status == "pending"
                state = search_index._get_engine_state(engine)
                assert state.contention_streak == expected_streak
                assert state.backoff_until == pytest.approx(clock[0] + expected_delay)

                # Calling run_pass before backoff_until must skip SQLite completely.
                sql_while_backing_off: list[str] = []

                def record_sql(conn, cursor, statement, parameters, context, executemany):
                    sql_while_backing_off.append(statement)

                clock[0] += expected_delay * 0.5
                event.listen(engine, "before_cursor_execute", record_sql)
                try:
                    assert search_index.run_pass(engine, cancel_event=cancel_event) == "pending"
                finally:
                    event.remove(engine, "before_cursor_execute", record_sql)
                assert sql_while_backing_off == []

                # Advance past backoff_until for the next probe.
                clock[0] += expected_delay * 0.5 + 0.01
        finally:
            foreground_writer.commit()

    # First uncontended pass resets streak & backoff_until and completes cleanly.
    assert search_index.run_pass(engine, cancel_event=cancel_event) == "idle"
    state = search_index._get_engine_state(engine)
    assert state.contention_streak == 0
    assert state.backoff_until == 0.0

    # A subsequent contention starts fresh at the initial 0.5s backoff (not 15s).
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "DELETE FROM state_meta WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        )
    with engine.connect() as foreground_writer:
        foreground_writer.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            assert search_index.run_pass(engine, cancel_event=cancel_event) == "pending"
        finally:
            foreground_writer.rollback()
    state = search_index._get_engine_state(engine)
    assert state.contention_streak == 1
    assert state.backoff_until == pytest.approx(clock[0] + search_index._CONTENTION_BACKOFF_INITIAL_SECONDS)


def test_background_worker_pauses_between_non_empty_prune_batches_without_slowing_sync_calls(
    engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=5,
        non_searchable_count=150,  # 3 batches: 64, 64, 22
        orphan_count=0,
        oversized_non_searchable_count=0,
    )

    class _RecordingEvent(Event):
        def __init__(self) -> None:
            super().__init__()
            self.waits: list[float] = []

        def wait(self, timeout: float | None = None) -> bool:
            if timeout is not None:
                self.waits.append(timeout)
            return self.is_set()

    bg_event = _RecordingEvent()
    assert search_index.run_pass(engine, cancel_event=bg_event) == "idle"
    # Two pauses between 3 consecutive non-empty legacy prune batches, each at the cooperative prune yield.
    assert bg_event.waits == [
        search_index._PRUNE_BATCH_YIELD_SECONDS,
        search_index._PRUNE_BATCH_YIELD_SECONDS,
    ]

    # Synchronous run_pass(engine) without cancel_event keeps the short _BATCH_YIELD_SECONDS pause.
    with engine.begin() as conn:
        scope = conn.exec_driver_sql("SELECT id FROM scopes LIMIT 1").scalar_one()
        for idx in range(150):
            msg_id = f"sync_ns_{idx:03d}"
            _insert_msg(
                conn,
                scope,
                "ses_legacy",
                "agent",
                f"sync noise {idx}",
                f"2026-11-04T00:{idx // 60:02d}:{idx % 60:02d}Z",
                msg_type="assistant",
                msg_id=msg_id,
            )
            conn.exec_driver_sql("INSERT INTO message_search_documents (message_id) VALUES (?)", (msg_id,))
            doc_id = conn.exec_driver_sql(
                "SELECT id FROM message_search_documents WHERE message_id = ?", (msg_id,)
            ).scalar_one()
            conn.exec_driver_sql(
                "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
                (doc_id, f"sync noise {idx}"),
            )
        conn.exec_driver_sql("DELETE FROM message_search_dirty")
        conn.exec_driver_sql(
            "DELETE FROM state_meta WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        )

    sleeps: list[float] = []
    monkeypatch.setattr(search_index.time, "sleep", lambda seconds: sleeps.append(seconds))
    assert search_index.run_pass(engine) == "idle"
    assert sleeps == [
        search_index._BATCH_YIELD_SECONDS,
        search_index._BATCH_YIELD_SECONDS,
    ]


def test_capped_busy_timeout_restores_on_error_and_invalidates_pool_connection_on_restore_failure(
    engine,
) -> None:
    cap_ms = search_index._BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS

    # 1. Normal error inside the capped block still restores prior timeout (and never raises it above prev).
    with engine.connect() as conn:
        with pytest.raises(RuntimeError, match="boom"):
            with search_index._capped_busy_timeout(conn, cap_ms) as effective:
                assert effective == cap_ms
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == cap_ms
                raise RuntimeError("boom")
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS

    # 2. If a connection already has a lower busy_timeout (e.g. 10 ms), cap preserves 10 and restores 10.
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA busy_timeout = 10")
        conn.rollback()
        try:
            with search_index._capped_busy_timeout(conn, cap_ms) as effective:
                assert effective == 10
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 10
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 10
        finally:
            conn.exec_driver_sql(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            conn.rollback()

    # 3. If restoring PRAGMA busy_timeout fails in finally, conn.invalidate() evicts the connection
    #    so the next pooled checkout opens a fresh connection with busy_timeout = 5000.
    invalidated = False

    class _FailingRestoreConn:
        def __init__(self, inner) -> None:
            self._inner = inner

        def in_transaction(self) -> bool:
            return self._inner.in_transaction()

        def rollback(self) -> None:
            self._inner.rollback()

        def exec_driver_sql(self, statement: str, *args: Any, **kwargs: Any):
            if statement.strip() == f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}":
                raise sqlite3.OperationalError("simulated restore failure")
            return self._inner.exec_driver_sql(statement, *args, **kwargs)

        def invalidate(self) -> None:
            nonlocal invalidated
            invalidated = True
            self._inner.invalidate()

    with engine.connect() as raw_conn:
        wrapped = _FailingRestoreConn(raw_conn)
        with search_index._capped_busy_timeout(wrapped, cap_ms) as effective:  # type: ignore[arg-type]
            assert effective == cap_ms
            assert raw_conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == cap_ms

    assert invalidated is True
    with engine.connect() as fresh_conn:
        assert fresh_conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS


def test_periodic_passive_wal_checkpoint_triggers_after_threshold_outside_write_tx(
    engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=10,
        non_searchable_count=260,  # 5 batches: 64, 64, 64, 64, 4
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    # Trigger a passive checkpoint every 128 pruned rows (2 checkpoints for 260 rows: at 128 and 256).
    monkeypatch.setattr(search_index, "_PRUNE_PASSIVE_CHECKPOINT_ROWS", 128)
    monkeypatch.setattr(search_index.time, "sleep", lambda _s: None)

    checkpoint_observations: list[tuple[bool, int]] = []

    def observe_checkpoint(conn, cursor, statement, parameters, context, executemany):
        if "WAL_CHECKPOINT(PASSIVE)" in statement.upper():
            driver_conn = conn.connection.driver_connection
            timeout_val = int(driver_conn.execute("PRAGMA busy_timeout").fetchone()[0])
            checkpoint_observations.append((bool(driver_conn.in_transaction), timeout_val))

    event.listen(engine, "before_cursor_execute", observe_checkpoint)
    try:
        # Force pass 1 to stop after 1 batch (64 pruned rows < 128) to prove counter accumulates across passes.
        real_monotonic = time.monotonic
        ticks = iter([0.0, 10.0])  # first check at entry=0.0, deadline check after batch 1=10.0 >= 5.0
        monkeypatch.setattr(search_index.time, "monotonic", lambda: next(ticks, real_monotonic()))
        assert search_index.run_pass(engine) == "pending"
        assert checkpoint_observations == []

        # Restore monotonic clock and drain remaining 196 rows across batches 2..5.
        monkeypatch.setattr(search_index.time, "monotonic", real_monotonic)
        assert search_index.run_pass(engine) == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", observe_checkpoint)

    assert len(checkpoint_observations) == 2
    for in_tx, timeout_ms in checkpoint_observations:
        assert in_tx is False, "PRAGMA wal_checkpoint(PASSIVE) must run outside any transaction"
        assert timeout_ms == search_index._BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS

    # Pooled connection busy_timeout is restored to 5000 and FTS5 integrity holds.
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == SQLITE_BUSY_TIMEOUT_MS
        conn.exec_driver_sql("INSERT INTO message_search_fts(message_search_fts) VALUES('integrity-check')")
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 260
    assert json.dumps(meta)  # valid persisted JSON
