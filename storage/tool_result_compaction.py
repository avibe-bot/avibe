"""Cold context tool results: an idle, resumable representation change only.

Forks read the same hydrated ancestry. Restore capture reads the hydrated
runtime view; saved context_versions already own their bytes. Unlike removing
signatures, interning a result therefore needs no descendant or point fence.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Event

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import OperationalError

from config.json_time import utc_now
from storage import compatibility
from storage.db import _is_sqlite_busy
from storage.message_search_index import _capped_busy_timeout
from storage.payload_blobs import (
    MAX_DECOMPRESSED_BYTES, PayloadBlobError, PreparedToolResult, compact_tool_result, prepare_tool_result,
)
from storage.sqlite_slimming import _is_older_than_cutoff, _is_sqlite_interrupted, _latest_clean_compaction_floor

CURSOR_KEY = "tool_result_compaction.cursor"
SCAN_ROWS = 256
BATCH_ROWS = 16
BATCH_BYTES = 256 * 1024
BATCH_SECONDS = 0.025
PASS_BATCHES = 32
PASS_SECONDS = 0.5
YIELD_SECONDS = 0.005
BACKLOG_SECONDS = 5
DEFER_SECONDS = 60
RESCAN_SECONDS = 6 * 3600

# Limit physical rows, not hits. Even a completely compacted database or a
# long gap in rowids takes one bounded seek per batch. Stream bodies, not a
# page of potentially multi-MiB results. The cursor is only a hint; each sweep
# wraps so that aging, new checkpoints and rowid reuse need no invalidation.
# Fetch TEXT as bytes so even a broken UTF-8 row can be skipped locally;
# otherwise sqlite3 raises while advancing the cursor and loses the whole page.
_PAGE = """
    SELECT rowid, CAST(session_id AS BLOB),
           CASE WHEN typeof(context_seq)='integer' THEN context_seq END,
           CASE WHEN event_type='tool_result' AND visibility='context'
                 AND typeof(content_json)='text' AND length(CAST(content_json AS BLOB)) <= ?
                 AND content_json NOT LIKE '%"content_blob_ref"%'
                THEN CAST(content_json AS BLOB) END
    FROM agent_events NOT INDEXED WHERE rowid > ? ORDER BY rowid LIMIT ?
"""
# These are the only raw SQL lookups on tool_result content. Refuse even
# unusual spellings (e.g. duplicate keys where SQLite/Python disagree) if
# interning would change call identity or Watch recovery on an older reader.
_SAME_LOOKUPS = """
    SELECT CASE WHEN json_valid(:raw) THEN
        json_extract(:raw,'$.message.tool_call_id') IS json_extract(:ref,'$.message.tool_call_id') AND
        json_extract(:raw,'$.details.recovered') IS json_extract(:ref,'$.details.recovered') AND
        json_extract(:raw,'$.details.watch_id') IS json_extract(:ref,'$.details.watch_id')
    ELSE 0 END
"""
_LIVE = """
    SELECT 1 FROM session_turns INDEXED BY uq_session_turns_live_session
    WHERE state IN ('starting', 'active') LIMIT 1
"""
_SESSION = """
    SELECT last_active_at FROM agent_sessions WHERE id=? AND NOT EXISTS (
        SELECT 1 FROM session_turns INDEXED BY uq_session_turns_waiting_successor
        WHERE session_id=agent_sessions.id AND state='waiting')
"""


class _Deferred(Exception):
    """Abort the current batch, including any staged blobs and cursor."""


def _cold_before(conn: Connection, sid: str, cutoff: datetime) -> int | None:
    """Exclusive bound, or None for a fully cold Session. Zero protects all."""
    row = conn.exec_driver_sql(_SESSION, (sid,)).first()
    if row is None:
        return 0
    if _is_older_than_cutoff(row[0], cutoff):
        return None
    return _latest_clean_compaction_floor(conn, sid, has_compaction_index=True) or 0


def _prepare_row(
    conn: Connection, sid_bytes: bytes, seq: int | None, body: bytes, *,
    cutoff: datetime, bounds: dict[str, int | None], interrupted: Callable[[], bool],
) -> PreparedToolResult | None:
    try:
        sid = sid_bytes.decode("utf-8")
        if sid not in bounds:
            bounds[sid] = _cold_before(conn, sid, cutoff)
        bound = bounds[sid]
        if bound is not None and (seq is None or not 0 < seq < bound):
            return None
        raw = body.decode("utf-8")
        prepared = prepare_tool_result(raw, interrupted=interrupted)
    except (ValueError, OverflowError, RecursionError):
        # Bad data is local to this row. SQLite failures still roll back the batch.
        return None
    if prepared is None or not conn.exec_driver_sql(_SAME_LOOKUPS, {"raw": raw, "ref": prepared.skeleton}).scalar():
        return None
    return prepared


def _batch(conn: Connection, interrupted: Callable[[], bool]) -> bool:
    # sqlite3's legacy mode does not BEGIN on SELECT. Pin one deferred WAL
    # snapshot through the first INSERT: concurrent writes (including a Turn
    # start, new checkpoint or return) make promotion fail with BUSY_SNAPSHOT.
    # Never reserve the writer during the scan, projection, SHA or compression.
    conn.exec_driver_sql("BEGIN")
    if not compatibility.permits_compact_writes(conn) or conn.exec_driver_sql(_LIVE).first():
        raise _Deferred
    cursor = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (CURSOR_KEY,)).scalar()
    try:
        start = int(cursor or 0)
    except (TypeError, ValueError):
        start = 0
    if not 0 <= start < 2**63:
        start = 0
    now = utc_now()
    cutoff = now - timedelta(days=7)
    deadline = time.monotonic() + BATCH_SECONDS
    bounds = {}
    pending = []
    size = 0
    last = start
    with conn.exec_driver_sql(_PAGE, (MAX_DECOMPRESSED_BYTES, start, SCAN_ROWS)) as page:
        for rid, sid_bytes, seq, body in page:
            if interrupted():
                raise _Deferred
            last = rid
            if body and sid_bytes:
                prepared = _prepare_row(
                    conn, sid_bytes, seq, body, cutoff=cutoff, bounds=bounds, interrupted=interrupted,
                )
                if prepared is not None:
                    pending.append((rid, prepared))
                    size += len(prepared.raw)
            if len(pending) >= BATCH_ROWS or size >= BATCH_BYTES or time.monotonic() >= deadline:
                break

    stamp = now.isoformat()
    deadline = time.monotonic() + BATCH_SECONDS
    for rid, prepared in pending:
        if interrupted():
            raise _Deferred
        try:
            result = compact_tool_result(conn.connection.driver_connection, prepared, created_at=stamp)
        except PayloadBlobError:
            # A damaged existing digest must never replace this intact copy.
            continue
        if result is not None:
            conn.exec_driver_sql("UPDATE agent_events SET content_json=? WHERE rowid=?", (result[0], rid))
        if time.monotonic() >= deadline:
            last = rid
            break
    if interrupted():
        raise _Deferred
    more = last != start
    if more or start:
        conn.exec_driver_sql(
            "INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
            (CURSOR_KEY, str(last if more else 0), stamp),
        )
    return more


def run_pass(engine: Engine, *, idle: Callable[[], bool], cancel_event: Event) -> int:
    """Run on the joined maintenance worker. Return seconds to the next check."""
    def interrupted() -> bool:
        return cancel_event.is_set() or not idle()

    deadline = time.monotonic() + PASS_SECONDS
    for _ in range(PASS_BATCHES):
        if interrupted():
            return DEFER_SECONDS
        try:
            with engine.connect() as conn, _capped_busy_timeout(conn, 0), conn.begin():
                db = conn.connection.driver_connection
                db.set_progress_handler(interrupted, 10_000)
                try:
                    more = _batch(conn, interrupted)
                    if interrupted():
                        raise _Deferred
                finally:
                    db.set_progress_handler(None, 0)
        except _Deferred:
            return DEFER_SECONDS
        except (OperationalError, sqlite3.OperationalError) as exc:
            if _is_sqlite_busy(exc) or _is_sqlite_interrupted(exc):
                return DEFER_SECONDS
            raise
        if not more:
            return RESCAN_SECONDS
        if time.monotonic() >= deadline or cancel_event.wait(YIELD_SECONDS):
            break
    return BACKLOG_SECONDS
