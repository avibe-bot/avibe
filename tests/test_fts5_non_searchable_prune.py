"""Contracts for resumable background pruning of legacy non-searchable FTS5 entries.

Protects:
- Existing databases where ``message_search_state.ready == 1`` and no prune marker
  exists in ``state_meta`` prune all legacy non-searchable (``assistant``, ``notify``,
  ``error``, ``agent_initiated``, etc.), oversized non-searchable, and orphan
  ``message_search_documents`` / ``message_search_fts`` entries in bounded batches
  while preserving 100% of searchable rows and search parity.
- Strict priority ordering: backfill > dirty queue > legacy prune.
- Read-only candidate scan occurs strictly before ``BEGIN IMMEDIATE`` with an
  index-keyed ``INTEGER PRIMARY KEY`` plan (no temp B-tree).
- Resumable cursor persistence in ``state_meta`` (including delete-cap truncation
  when >64 non-searchable rows appear inside a 256-row scan, all-searchable page
  cursor advancement, atomic rollback on cancellation, and multi-worker no-rewind).
- TOCTOU protection inside ``BEGIN IMMEDIATE`` (re-verifies message type, doc/message
  binding, and dirty-queue absence before deleting).
- Fresh backfill completion marks prune ``done=True``; index disable/recreation clears
  the prune marker; removed searchable types trigger re-prune while newly added
  searchable types do not rescan; missing ``state_meta`` degrades cleanly;
  ``SQLITE_BUSY`` yields ``"pending"`` and restores ``busy_timeout``.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from threading import Event
from typing import Any

import pytest
from sqlalchemy import create_engine, event

from storage import message_search_index as search_index, messages_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import messages
from tests.test_message_search import _insert_msg, _seed_scope, _seed_session
from vibe.message_types import types_with


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    eng = create_sqlite_engine()
    yield eng
    eng.dispose()


def _read_prune_meta(engine) -> dict[str, Any] | None:
    with engine.connect() as conn:
        raw = conn.exec_driver_sql(
            "SELECT value_json FROM state_meta WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        ).scalar()
    return json.loads(raw) if raw is not None else None


def _seed_legacy_pre_5430_db(
    engine,
    *,
    searchable_count: int = 80,
    non_searchable_count: int = 280,
    orphan_count: int = 5,
    oversized_non_searchable_count: int = 3,
) -> tuple[str, set[str]]:
    """Create a realistic pre-PR-#5430 database with ``ready=1`` and legacy noise in FTS5."""
    searchable_types = types_with("searchable")
    non_searchable_types = ("assistant", "notify", "error", "agent_initiated")
    searchable_ids: set[str] = set()

    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_legacy", "Legacy")
        conn.exec_driver_sql(search_index._FTS_DDL)

        all_rows: list[tuple[str, str, str, bool]] = []
        # Interleave searchable and non-searchable rows, plus a dense burst of >64
        # consecutive non-searchable rows inside a single 256-row scan window.
        for idx in range(non_searchable_count):
            msg_id = f"ns_{idx:04d}"
            msg_type = non_searchable_types[idx % len(non_searchable_types)]
            content = f"legacyneedle noise item {idx} payload alpha beta"
            all_rows.append((msg_id, msg_type, content, False))
        for idx in range(oversized_non_searchable_count):
            msg_id = f"ns_big_{idx:04d}"
            content = "legacyneedle " + ("z" * (search_index.MAX_INDEX_CHARACTERS + 32))
            all_rows.append((msg_id, "assistant", content, True))
        for idx in range(searchable_count):
            msg_id = f"s_{idx:04d}"
            msg_type = searchable_types[idx % len(searchable_types)]
            content = f"legacyneedle searchable item {idx} payload gamma delta"
            searchable_ids.add(msg_id)
            all_rows.append((msg_id, msg_type, content, False))

        for pos, (msg_id, msg_type, content, is_oversized) in enumerate(all_rows):
            author = "user" if msg_type == "user" else "agent"
            ts = f"2026-11-01T{pos // 3600:02d}:{(pos // 60) % 60:02d}:{pos % 60:02d}.000000Z"
            _insert_msg(conn, scope, "ses_legacy", author, content, ts, msg_type=msg_type, msg_id=msg_id)
            conn.exec_driver_sql(
                "INSERT INTO message_search_documents (message_id, oversized) VALUES (?, ?)",
                (msg_id, int(is_oversized)),
            )
            doc_id = conn.exec_driver_sql(
                "SELECT id FROM message_search_documents WHERE message_id = ?",
                (msg_id,),
            ).scalar_one()
            if not is_oversized:
                conn.exec_driver_sql(
                    "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
                    (doc_id, content.lower()),
                )

        # Inject orphan rows that exist in message_search_documents/fts with no messages row.
        for idx in range(orphan_count):
            orphan_id = f"orphan_{idx:04d}"
            conn.exec_driver_sql(
                "INSERT INTO message_search_documents (message_id, oversized) VALUES (?, 0)",
                (orphan_id,),
            )
            doc_id = conn.exec_driver_sql(
                "SELECT id FROM message_search_documents WHERE message_id = ?",
                (orphan_id,),
            ).scalar_one()
            conn.exec_driver_sql(
                "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
                (doc_id, f"legacyneedle orphan {idx}"),
            )

        # Mark index ready=1 with empty dirty queue and NO prune marker (pre-upgrade shape).
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO message_search_state (id, cursor, ready) VALUES (1, 'z', 1)"
        )
        conn.exec_driver_sql("DELETE FROM message_search_dirty")
        conn.exec_driver_sql(
            "DELETE FROM state_meta WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        )

    return scope, searchable_ids


def _search_ids(engine, query: str = "legacyneedle", **kwargs) -> list[str]:
    with engine.connect() as conn:
        res = messages_service.search_messages(conn, query=query, limit=200, **kwargs)
    return [m["id"] for s in res["sessions"] for m in s["matches"]]


def test_legacy_db_prunes_all_non_searchable_and_orphans_preserving_search_parity(engine) -> None:
    _, searchable_ids = _seed_legacy_pre_5430_db(
        engine,
        searchable_count=80,
        non_searchable_count=280,
        orphan_count=5,
        oversized_non_searchable_count=3,
    )
    expected_before = _search_ids(engine, "legacyneedle")
    assert set(expected_before) == searchable_ids

    # Verify the read-only prune scan executes BEFORE BEGIN IMMEDIATE and uses INTEGER PRIMARY KEY.
    scan_plans: list[str] = []
    statements_in_batch: list[str] = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        statements_in_batch.append(statement)
        if "FROM message_search_documents AS d" in statement and "WHERE d.id > ?" in statement and not statement.startswith("EXPLAIN"):
            scan_plans.extend(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        status = search_index.run_batch(engine)
        assert status == "pending"
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    scan_idx = next(i for i, sql in enumerate(statements_in_batch) if "WHERE d.id > ?" in sql)
    begin_idx = next(i for i, sql in enumerate(statements_in_batch) if sql == "BEGIN IMMEDIATE")
    assert scan_idx < begin_idx, "candidate scan must run outside BEGIN IMMEDIATE"
    assert any("SEARCH d USING INTEGER PRIMARY KEY" in line for line in scan_plans), scan_plans
    assert not any("TEMP B-TREE" in line.upper() for line in scan_plans), scan_plans

    # First batch hit >64 consecutive non-searchable rows, so it must cap at PRUNE_DELETE_BATCH
    # and persist cursor at the 64th candidate's doc_id (not skipping row 65+).
    meta_after_first = _read_prune_meta(engine)
    assert meta_after_first is not None
    assert meta_after_first["done"] is False
    assert meta_after_first["pruned"] == search_index.PRUNE_DELETE_BATCH
    assert meta_after_first["doc_id"] == search_index.PRUNE_DELETE_BATCH

    # Search parity holds mid-prune.
    assert _search_ids(engine, "legacyneedle") == expected_before

    # Drain remaining prune batches via run_pass.
    assert search_index.run_pass(engine) == "idle"

    with engine.connect() as conn:
        remaining_docs = {
            row[0]
            for row in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()
        }
        assert remaining_docs == searchable_ids
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == len(searchable_ids)
        # FTS5 structural integrity check must pass after batched deletes + incremental merges.
        conn.exec_driver_sql("INSERT INTO message_search_fts(message_search_fts) VALUES('integrity-check')")
        # candidate_messages and probe_candidates remain ready and exact.
        assert search_index.candidate_messages(conn, "legacyneedle") is not None
        probe = search_index.probe_candidates(conn, "legacyneedle", selective_limit=200)
        assert probe is not None and probe[1] is True

    assert _search_ids(engine, "legacyneedle") == expected_before
    # Non-searchable custom type search still works via ledger bypass.
    assert len(_search_ids(engine, "legacyneedle", types=["assistant"])) > 0

    meta_done = _read_prune_meta(engine)
    assert meta_done is not None
    assert meta_done["done"] is True
    assert meta_done["pruned"] == 280 + 5 + 3
    assert meta_done["searchable_types"] == sorted(types_with("searchable"))

    # Subsequent run_batch() returns "idle" with ZERO write transactions.
    post_done_sql: list[str] = []

    def record_post_done(conn, cursor, statement, parameters, context, executemany):
        post_done_sql.append(statement)

    event.listen(engine, "before_cursor_execute", record_post_done)
    try:
        assert search_index.run_batch(engine) == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", record_post_done)
    assert not any("BEGIN IMMEDIATE" in sql for sql in post_done_sql)
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in post_done_sql)


def test_dirty_queue_has_strict_priority_over_legacy_prune(engine) -> None:
    scope, _ = _seed_legacy_pre_5430_db(
        engine,
        searchable_count=10,
        non_searchable_count=100,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    # Insert a brand-new searchable message while legacy prune has not finished.
    with engine.begin() as conn:
        _insert_msg(
            conn,
            scope,
            "ses_legacy",
            "user",
            "brandnewurgentneedle",
            "2026-11-02T00:00:00Z",
            msg_type="user",
            msg_id="urgent_new",
        )
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_dirty").scalar_one() == 1

    # Next batch MUST process dirty queue first, NOT prune legacy entries yet.
    assert search_index.run_batch(engine) == "pending"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_dirty").scalar_one() == 0
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM message_search_documents WHERE message_id = 'urgent_new'"
        ).scalar_one() == 1
    assert _read_prune_meta(engine) is None
    assert _search_ids(engine, "brandnewurgentneedle") == ["urgent_new"]

    # Now with dirty queue empty, pruning proceeds and completes without harming urgent_new.
    assert search_index.run_pass(engine) == "idle"
    assert _search_ids(engine, "brandnewurgentneedle") == ["urgent_new"]
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 100


def test_prune_cancellation_rolls_back_atomically_and_resumes_cleanly(engine) -> None:
    _, searchable_ids = _seed_legacy_pre_5430_db(
        engine,
        searchable_count=20,
        non_searchable_count=90,
        orphan_count=2,
        oversized_non_searchable_count=0,
    )
    with engine.connect() as conn:
        initial_docs = conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one()

    cancel = Event()

    def cancel_mid_prune(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM message_search_fts"):
            cancel.set()

    event.listen(engine, "after_cursor_execute", cancel_mid_prune)
    try:
        assert search_index.run_batch(engine, cancel_event=cancel) == "cancelled"
    finally:
        event.remove(engine, "after_cursor_execute", cancel_mid_prune)

    # Atomic rollback: zero docs deleted, no prune cursor written, busy_timeout restored.
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == initial_docs
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    assert _read_prune_meta(engine) is None

    # Resuming completes pruning of all 92 non-searchable/orphan entries.
    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        remaining = {r[0] for r in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()}
    assert remaining == searchable_ids
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 92


def test_all_searchable_page_advances_cursor_and_does_not_rescan(engine) -> None:
    # 300 searchable rows (> PRUNE_SCAN_BATCH=256) followed by 5 non-searchable rows.
    scope, searchable_ids = _seed_legacy_pre_5430_db(
        engine,
        searchable_count=300,
        non_searchable_count=0,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    with engine.begin() as conn:
        for idx in range(5):
            msg_id = f"tail_ns_{idx}"
            _insert_msg(
                conn,
                scope,
                "ses_legacy",
                "agent",
                f"tail noise {idx}",
                f"2026-11-03T00:00:0{idx}Z",
                msg_type="assistant",
                msg_id=msg_id,
            )
            conn.exec_driver_sql("INSERT INTO message_search_documents (message_id) VALUES (?)", (msg_id,))
            doc_id = conn.exec_driver_sql(
                "SELECT id FROM message_search_documents WHERE message_id = ?", (msg_id,)
            ).scalar_one()
            conn.exec_driver_sql(
                "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
                (doc_id, f"tail noise {idx}"),
            )
        conn.exec_driver_sql("DELETE FROM message_search_dirty")

    # Batch 1 scans 256 all-searchable rows: 0 deletes, cursor advances to 256, returns pending.
    assert search_index.run_batch(engine) == "pending"
    meta1 = _read_prune_meta(engine)
    assert meta1 is not None
    assert meta1["doc_id"] == search_index.PRUNE_SCAN_BATCH
    assert meta1["done"] is False
    assert meta1["pruned"] == 0

    # Batch 2 scans remaining 49 rows (44 searchable + 5 non-searchable), deletes 5, marks done.
    assert search_index.run_batch(engine) == "idle"
    meta2 = _read_prune_meta(engine)
    assert meta2 is not None
    assert meta2["done"] is True
    assert meta2["pruned"] == 5
    with engine.connect() as conn:
        remaining = {r[0] for r in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()}
    assert remaining == searchable_ids


def test_toctou_promotion_to_searchable_between_scan_and_lock_is_not_pruned(engine) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=2,
        non_searchable_count=5,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    promoted = False

    def promote_before_lock(conn, cursor, statement, parameters, context, executemany):
        nonlocal promoted
        if statement == "BEGIN IMMEDIATE" and not promoted:
            promoted = True
            # Promote ns_0001 from assistant -> user (type-only update, does not fire
            # content_text dirty trigger) right before BEGIN IMMEDIATE acquires lock.
            with engine.begin() as writer:
                writer.execute(
                    messages.update()
                    .where(messages.c.id == "ns_0001")
                    .values(type="user")
                )

    event.listen(engine, "before_cursor_execute", promote_before_lock)
    try:
        assert search_index.run_batch(engine) == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", promote_before_lock)

    assert promoted is True
    with engine.connect() as conn:
        remaining = {r[0] for r in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()}
    assert "ns_0001" in remaining
    assert remaining == {"s_0000", "s_0001", "ns_0001"}
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 4
    assert "ns_0001" in _search_ids(engine, "legacyneedle")


def test_concurrent_worker_cursor_advance_does_not_rewind_state_meta(engine) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=5,
        non_searchable_count=100,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    raced = False

    def advance_cursor_before_lock(conn, cursor, statement, parameters, context, executemany):
        nonlocal raced
        if statement == "BEGIN IMMEDIATE" and not raced:
            raced = True
            with engine.begin() as writer:
                search_index._write_prune_state(writer, doc_id=80, done=False, pruned=80)

    event.listen(engine, "before_cursor_execute", advance_cursor_before_lock)
    try:
        assert search_index.run_batch(engine) == "pending"
    finally:
        event.remove(engine, "before_cursor_execute", advance_cursor_before_lock)

    assert raced is True
    meta = _read_prune_meta(engine)
    assert meta is not None
    # Stale worker must NOT rewind doc_id back from 80 to 64.
    assert meta["doc_id"] == 80
    assert meta["pruned"] == 80


def test_fresh_backfill_completion_sets_prune_done_and_disable_clears_marker(engine) -> None:
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_fresh", "Fresh")
        for idx in range(5):
            _insert_msg(
                conn, scope, "ses_fresh", "user", f"freshneedle {idx}",
                f"2026-11-01T00:00:0{idx}Z", msg_type="user", msg_id=f"u_{idx}",
            )
            _insert_msg(
                conn, scope, "ses_fresh", "agent", f"freshneedle noise {idx}",
                f"2026-11-01T00:01:0{idx}Z", msg_type="assistant", msg_id=f"a_{idx}",
            )

    # Single backfill batch completes (< BATCH_SIZE) and immediately marks prune done=True.
    assert search_index.run_batch(engine) == "pending"
    meta = _read_prune_meta(engine)
    assert meta is not None
    assert meta["done"] is True
    assert meta["pruned"] == 0
    assert meta["searchable_types"] == sorted(types_with("searchable"))

    # Next call hits idle fast path with zero write locks.
    sql_log: list[str] = []

    def record_idle(conn, cursor, statement, parameters, context, executemany):
        sql_log.append(statement)

    event.listen(engine, "before_cursor_execute", record_idle)
    try:
        assert search_index.run_batch(engine) == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", record_idle)
    assert "BEGIN IMMEDIATE" not in sql_log

    # Disabling index on older SQLite clears the prune marker cleanly.
    def older_version(conn, cursor, statement, parameters, context, executemany):
        return ("SELECT '3.42.0'" if statement == "SELECT sqlite_version()" else statement), parameters

    event.listen(engine, "before_cursor_execute", older_version, retval=True)
    try:
        assert search_index.run_pass(engine) == "unsupported"
    finally:
        event.remove(engine, "before_cursor_execute", older_version)
    assert _read_prune_meta(engine) is None


def test_searchable_types_removal_triggers_reprune_while_addition_skips_rescan(engine, monkeypatch) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=4,
        non_searchable_count=6,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    assert search_index.run_pass(engine) == "idle"

    # Case 1: Stored searchable_types is a strict subset (only new searchable types added) -> no rescan.
    with engine.begin() as conn:
        subset_payload = json.dumps(
            {
                "doc_id": 10,
                "done": True,
                "searchable_types": ["user"],
                "pruned": 6,
            }
        )
        conn.exec_driver_sql(
            "UPDATE state_meta SET value_json = ? WHERE key = ?",
            (subset_payload, search_index.NON_SEARCHABLE_PRUNE_META_KEY),
        )
    assert search_index.run_batch(engine) == "idle"

    # Case 2: A previously searchable type was removed -> cursor resets and prunes those rows.
    # Remove 'harness' from _SEARCHABLE_TYPES in-memory while DB has 'harness' indexed.
    reduced = tuple(t for t in search_index._SEARCHABLE_TYPES if t != "harness")
    monkeypatch.setattr(search_index, "_SEARCHABLE_TYPES", reduced)
    with engine.begin() as conn:
        old_payload = json.dumps(
            {
                "doc_id": 10,
                "done": True,
                "searchable_types": sorted(types_with("searchable")),
                "pruned": 6,
            }
        )
        conn.exec_driver_sql(
            "UPDATE state_meta SET value_json = ? WHERE key = ?",
            (old_payload, search_index.NON_SEARCHABLE_PRUNE_META_KEY),
        )
    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        remaining_types = {
            row[0]
            for row in conn.exec_driver_sql(
                """
                SELECT m.type FROM message_search_documents AS d
                JOIN messages AS m ON m.id = d.message_id
                """
            ).all()
        }
    assert "harness" not in remaining_types
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["searchable_types"] == sorted(reduced)

    # Case 3: Malformed JSON in state_meta self-heals cleanly without crashing.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE state_meta SET value_json = '{not valid json' WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        )
    assert search_index.run_pass(engine) == "idle"
    meta_healed = _read_prune_meta(engine)
    assert meta_healed is not None and meta_healed["done"] is True


def test_minimal_schema_without_state_meta_degrades_gracefully(tmp_path: Path) -> None:
    db_path = tmp_path / "minimal.sqlite"
    with sqlite3.connect(db_path) as raw:
        raw.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, type TEXT, content_text TEXT)")
        raw.execute("CREATE TABLE message_search_state (id INTEGER PRIMARY KEY, cursor TEXT, ready INTEGER NOT NULL DEFAULT 0)")
        raw.execute("CREATE TABLE message_search_dirty (message_id TEXT PRIMARY KEY)")
        raw.execute("CREATE TABLE message_search_documents (id INTEGER PRIMARY KEY, message_id TEXT UNIQUE NOT NULL, oversized INTEGER NOT NULL DEFAULT 0)")
        raw.execute(search_index._FTS_DDL)
        raw.execute("INSERT INTO messages VALUES ('m1', 'assistant', 'legacy noise')")
        raw.execute("INSERT INTO message_search_documents (id, message_id, oversized) VALUES (1, 'm1', 0)")
        raw.execute("INSERT INTO message_search_fts (rowid, content_text) VALUES (1, 'legacy noise')")
        raw.execute("INSERT INTO message_search_state (id, cursor, ready) VALUES (1, 'm1', 1)")
        raw.commit()

    minimal_engine = create_engine(f"sqlite:///{db_path}")
    try:
        # Must return "idle" cleanly with zero OperationalError even though state_meta does not exist.
        assert search_index.run_batch(minimal_engine) == "idle"
        assert search_index.run_pass(minimal_engine) == "idle"
    finally:
        minimal_engine.dispose()


def test_sqlite_busy_during_prune_yields_pending_and_restores_timeout(engine) -> None:
    _seed_legacy_pre_5430_db(
        engine,
        searchable_count=5,
        non_searchable_count=20,
        orphan_count=0,
        oversized_non_searchable_count=0,
    )
    with engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            assert search_index.run_batch(engine) == "pending"
        finally:
            writer.rollback()

    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 25
    assert _read_prune_meta(engine) is None

    # Once writer releases lock, prune succeeds cleanly.
    assert search_index.run_pass(engine) == "idle"
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 20


def test_resumed_pre_5430_backfill_still_prunes_pre_cursor_non_searchable_entries(engine) -> None:
    """Resuming a pre-#5430 partial backfill must not skip pruning pre-cursor legacy docs."""
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_resume", "Resume")
        conn.exec_driver_sql(search_index._FTS_DDL)
        # Pre-cursor rows indexed by an older binary (both searchable and non-searchable).
        for idx in range(6):
            msg_type = "user" if idx % 2 == 0 else "assistant"
            msg_id = f"m_{idx:04d}"
            content = f"resumeneedle pre {idx}"
            _insert_msg(
                conn, scope, "ses_resume", "user" if msg_type == "user" else "agent",
                content, f"2026-11-01T00:00:{idx:02d}Z", msg_type=msg_type, msg_id=msg_id,
            )
            conn.exec_driver_sql("INSERT INTO message_search_documents (message_id) VALUES (?)", (msg_id,))
            doc_id = conn.exec_driver_sql(
                "SELECT id FROM message_search_documents WHERE message_id = ?", (msg_id,)
            ).scalar_one()
            conn.exec_driver_sql(
                "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
                (doc_id, content),
            )
        # Post-cursor rows not yet visited by the older backfill.
        for idx in range(6, 12):
            msg_type = "user" if idx % 2 == 0 else "assistant"
            msg_id = f"m_{idx:04d}"
            content = f"resumeneedle post {idx}"
            _insert_msg(
                conn, scope, "ses_resume", "user" if msg_type == "user" else "agent",
                content, f"2026-11-01T00:00:{idx:02d}Z", msg_type=msg_type, msg_id=msg_id,
            )
        # Partial pre-#5430 backfill state: ready=0, cursor at last pre-cursor row, no state_meta.
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO message_search_state (id, cursor, ready) VALUES (1, 'm_0005', 0)"
        )
        conn.exec_driver_sql("DELETE FROM message_search_dirty")
        conn.exec_driver_sql(
            "DELETE FROM state_meta WHERE key = ?",
            (search_index.NON_SEARCHABLE_PRUNE_META_KEY,),
        )

    # First batch finishes the resumed backfill (ready=0 -> 1) and must NOT mark prune done=True.
    assert search_index.run_batch(engine) == "pending"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT ready FROM message_search_state WHERE id = 1").scalar_one() == 1
    assert _read_prune_meta(engine) is None

    # Next pass prunes the 3 pre-cursor assistant rows while keeping all 6 searchable user rows.
    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        remaining = {r[0] for r in conn.exec_driver_sql("SELECT message_id FROM message_search_documents").all()}
        assert remaining == {"m_0000", "m_0002", "m_0004", "m_0006", "m_0008", "m_0010"}
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == 6
    meta = _read_prune_meta(engine)
    assert meta is not None and meta["done"] is True and meta["pruned"] == 3


def test_multibatch_fresh_backfill_marks_done_while_dirty_rebuild_prunes_orphans(engine) -> None:
    """Multi-batch fresh backfill skips post-ready prune; rebuild over existing docs does not."""
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_multi", "Multi")
        # 40 rows > BATCH_SIZE (16) -> 3 backfill batches.
        for idx in range(40):
            msg_type = "user" if idx % 2 == 0 else "assistant"
            _insert_msg(
                conn, scope, "ses_multi", "user" if msg_type == "user" else "agent",
                f"multineedle {idx}", f"2026-11-01T00:00:{idx:02d}Z",
                msg_type=msg_type, msg_id=f"mb_{idx:04d}",
            )

    # Batch 1 records clean_backfill=True while ready=0.
    assert search_index.run_batch(engine) == "pending"
    meta_mid = _read_prune_meta(engine)
    assert meta_mid is not None and meta_mid["done"] is False and meta_mid.get("clean_backfill") is True

    # Remaining batches complete backfill and flip done=True cleanly without running a prune scan.
    assert search_index.run_batch(engine) == "pending"
    assert search_index.run_batch(engine) == "pending"
    meta_done = _read_prune_meta(engine)
    assert meta_done is not None and meta_done["done"] is True and meta_done["pruned"] == 0
    assert "clean_backfill" not in meta_done

    sql_after_fresh: list[str] = []

    def track(conn, cursor, statement, parameters, context, executemany):
        sql_after_fresh.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        assert search_index.run_batch(engine) == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert "BEGIN IMMEDIATE" not in sql_after_fresh

    # Simulate a rebuild over existing documents that still include an orphan row.
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM message_search_state WHERE id = 1")
        conn.exec_driver_sql("INSERT INTO message_search_documents (message_id) VALUES ('stale_orphan')")
        orphan_doc_id = conn.exec_driver_sql(
            "SELECT id FROM message_search_documents WHERE message_id = 'stale_orphan'"
        ).scalar_one()
        conn.exec_driver_sql(
            "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
            (orphan_doc_id, "multineedle orphan"),
        )

    assert search_index.run_pass(engine) == "idle"
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM message_search_documents WHERE message_id = 'stale_orphan'"
        ).scalar_one() == 0
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 20
    meta_rebuilt = _read_prune_meta(engine)
    assert meta_rebuilt is not None and meta_rebuilt["done"] is True and meta_rebuilt["pruned"] == 1

