"""Cold context tool results: a resumable representation change only.

Forks read the same hydrated ancestry. Restore capture reads the hydrated
runtime view; saved context_versions already own their bytes. Unlike removing
signatures, interning a result therefore needs no descendant or point fence.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from threading import Event
from typing import NamedTuple

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import OperationalError

from config.json_time import utc_now
from core.read_attribution import track_read_op
from storage import compatibility
from storage.db import _is_sqlite_busy
from storage.maintenance_power import is_on_battery
from storage.message_search_index import _capped_busy_timeout
from storage.payload_blobs import (
    MAX_DECOMPRESSED_BYTES, PayloadBlobError, PreparedToolResult, compact_tool_result, prepare_tool_result,
)
from storage.sqlite_slimming import _is_older_than_cutoff, _is_sqlite_interrupted, _latest_clean_compaction_floor

CURSOR_KEY = "tool_result_compaction.cursor"
BUDGET_KEY = "tool_result_compaction.daily_budget"
DAILY_REWRITE_LIMIT_BYTES = 1024 * 1024 * 1024
BUDGET_RECHECK_SECONDS = 3600
SCAN_ROWS = 256
BATCH_ROWS = 16
BATCH_BYTES = 256 * 1024
BATCH_SECONDS = 0.025
PASS_BATCHES = 32
PASS_SECONDS = 0.5
YIELD_SECONDS = 0.005
BACKLOG_SECONDS = 5
BUSY_BATCH_ROWS = 8
BUSY_BATCH_BYTES = 128 * 1024
BUSY_PASS_BATCHES = 8
BUSY_PASS_SECONDS = 0.25
BUSY_BACKLOG_SECONDS = 15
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
# A one-entry partial-index probe for pacing only. Eligibility below always
# seeks both partial indexes by Session, including during an otherwise idle pass.
_BUSY = """
    SELECT EXISTS (SELECT 1 FROM session_turns INDEXED BY uq_session_turns_live_session
                   WHERE state IN ('starting', 'active'))
"""
_SESSION = """
    SELECT last_active_at FROM agent_sessions WHERE id=? AND NOT EXISTS (
        SELECT 1 FROM session_turns INDEXED BY uq_session_turns_live_session
        WHERE session_id=agent_sessions.id AND state IN ('starting', 'active'))
    AND NOT EXISTS (
        SELECT 1 FROM session_turns INDEXED BY uq_session_turns_waiting_successor
        WHERE session_id=agent_sessions.id AND state='waiting')
"""


class _Deferred(Exception):
    """Abort the current batch, including any staged blobs and cursor."""


class _BatchResult(NamedTuple):
    more: bool
    busy: bool
    exhausted: bool


def _set_meta(conn: Connection, key: str, value: str, stamp: str) -> None:
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
        (key, value, stamp),
    )


def _spent(conn: Connection, day: str) -> int:
    raw = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (BUDGET_KEY,)).scalar()
    if raw is None:
        return 0
    budget = json.loads(raw)
    if not isinstance(budget, dict) or not isinstance(budget.get("day"), str):
        raise _Deferred
    if budget["day"] != day:
        return 0
    used = budget.get("bytes")
    if type(used) is not int or used < 0:
        raise _Deferred
    return used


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
) -> tuple[str, PreparedToolResult] | None:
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
    return sid, prepared


def _batch(
    conn: Connection, interrupted: Callable[[], bool], active_session_ids: Callable[[], Collection[str]],
    *, on_battery: bool, daily_limit: int,
) -> _BatchResult:
    # sqlite3's legacy mode does not BEGIN on SELECT. Pin one deferred WAL
    # snapshot through the first INSERT: concurrent writes (including a Turn
    # start, new checkpoint or return) make promotion fail with BUSY_SNAPSHOT.
    # Never reserve the writer during the scan, projection, SHA or compression.
    conn.exec_driver_sql("BEGIN")
    if not compatibility.permits_compact_writes(conn):
        raise _Deferred
    now = utc_now()
    day = now.date().isoformat()
    used = _spent(conn, day)
    if used >= daily_limit:
        return _BatchResult(more=False, busy=False, exhausted=True)

    active = active_session_ids()
    busy = bool(active) or bool(conn.exec_driver_sql(_BUSY).scalar())
    if on_battery and busy:
        raise _Deferred
    row_limit = BUSY_BATCH_ROWS if busy else BATCH_ROWS
    remaining = daily_limit - used
    byte_limit = min(BUSY_BATCH_BYTES if busy else BATCH_BYTES, remaining)
    # Large singletons are idle work. Busy passes never fetch a body over
    # their entire byte allowance; the next sweep will reconsider it.
    max_body = BUSY_BATCH_BYTES if busy else MAX_DECOMPRESSED_BYTES
    cursor = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (CURSOR_KEY,)).scalar()
    try:
        start = int(cursor or 0)
    except (TypeError, ValueError):
        start = 0
    if not 0 <= start < 2**63:
        start = 0
    cutoff = now - timedelta(days=7)
    deadline = time.monotonic() + BATCH_SECONDS
    bounds: dict[str, int | None] = dict.fromkeys(active, 0)
    pending = []
    size = 0
    last = start
    with conn.exec_driver_sql(_PAGE, (min(max_body, daily_limit), start, SCAN_ROWS)) as page:
        for rid, sid_bytes, seq, body in page:
            if interrupted():
                raise _Deferred
            if body and sid_bytes:
                if pending and size + len(body) > byte_limit:
                    break  # Retry this row at the front of the next batch.
                candidate = _prepare_row(
                    conn, sid_bytes, seq, body, cutoff=cutoff, bounds=bounds, interrupted=interrupted,
                )
                if candidate is not None:
                    if len(body) > remaining:
                        # One eligible row no longer fits today. Leave it at
                        # the front of the next pass, not behind the cursor.
                        return _BatchResult(more=True, busy=busy, exhausted=True)
                    sid, prepared = candidate
                    pending.append((rid, sid, prepared))
                    size += len(prepared.raw)
            last = rid
            if len(pending) >= row_limit or size >= byte_limit or time.monotonic() >= deadline:
                break

    # Local admission need not have reached SQLite yet. Recheck on both
    # sides of promotion; never let an idle-sized batch enter busy mode.
    targets = {sid for _, sid, _ in pending}
    too_large_for_busy = len(pending) > BUSY_BATCH_ROWS or size > BUSY_BATCH_BYTES

    def recheck() -> bool:
        live = active_session_ids()
        if live and (on_battery or too_large_for_busy or not targets.isdisjoint(live)):
            raise _Deferred
        return bool(live)

    busy = recheck() or busy
    stamp = now.isoformat()
    deadline = time.monotonic() + BATCH_SECONDS
    rewritten = 0
    for rid, _, prepared in pending:
        if interrupted():
            raise _Deferred
        try:
            result = compact_tool_result(conn.connection.driver_connection, prepared, created_at=stamp)
        except PayloadBlobError:
            # A damaged existing digest must never replace this intact copy.
            continue
        if result is not None:
            conn.exec_driver_sql("UPDATE agent_events SET content_json=? WHERE rowid=?", (result[0], rid))
            rewritten += len(prepared.raw)
        if time.monotonic() >= deadline:
            last = rid
            break
    if interrupted():
        raise _Deferred
    more = last != start
    if more or start:
        _set_meta(conn, CURSOR_KEY, str(last if more else 0), stamp)
    if rewritten:
        used += rewritten
        _set_meta(conn, BUDGET_KEY, json.dumps({"day": day, "bytes": used}), stamp)
        if utc_now().date() != now.date():
            raise _Deferred
    busy = recheck() or busy
    return _BatchResult(more, busy, used >= daily_limit)


def run_pass(
    engine: Engine, *, active_session_ids: Callable[[], Collection[str]], cancel_event: Event,
    shutdown_requested: Callable[[], bool] = lambda: False,
    daily_limit: int = DAILY_REWRITE_LIMIT_BYTES,
) -> int:
    """Run on the joined maintenance worker. Return seconds to the next check."""
    def interrupted() -> bool:
        return cancel_event.is_set() or shutdown_requested()

    if interrupted():
        return DEFER_SECONDS
    on_battery = is_on_battery()
    started = time.monotonic()
    busy = False
    for number in range(1, PASS_BATCHES + 1):
        if interrupted():
            return DEFER_SECONDS
        try:
            with track_read_op("tool_result_compaction"), engine.connect() as conn, _capped_busy_timeout(conn, 0), conn.begin():
                db = conn.connection.driver_connection
                db.set_progress_handler(interrupted, 10_000)
                try:
                    result = _batch(conn, interrupted, active_session_ids, on_battery=on_battery, daily_limit=daily_limit)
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
        if result.exhausted:
            return BUDGET_RECHECK_SECONDS
        if not result.more:
            return RESCAN_SECONDS
        busy |= result.busy
        if number >= (BUSY_PASS_BATCHES if busy else PASS_BATCHES):
            break
        seconds = BUSY_PASS_SECONDS if busy else PASS_SECONDS
        if time.monotonic() - started >= seconds or cancel_event.wait(YIELD_SECONDS):
            break
    return BUSY_BACKLOG_SECONDS if busy else BACKLOG_SECONDS
