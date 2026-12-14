"""Optional, resumable trigram acceleration for the authoritative Message ledger.

Writers only enqueue ids in ordinary SQLite tables (including older binaries).
A post-readiness worker builds a contentless FTS5 index in short transactions.
Search always checks the real ledger, and includes pending journal ids: index
lag can cost work but cannot hide a new match or bypass an access predicate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import time
from threading import Event

from sqlalchemy import Engine, text
from sqlalchemy.sql.selectable import Subquery
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from storage.db import _is_sqlite_busy
from vibe.message_types import types_with

logger = logging.getLogger(__name__)

# Keep writer-lock occupancy small, even for messages with large rendered text.
BATCH_SIZE = 16
# Bounded legacy prune parameters: scan outside write lock, delete in tiny
# transactions so live writers always win.
PRUNE_SCAN_BATCH = 256
PRUNE_DELETE_BATCH = 64
PRUNE_FTS_MERGE_PAGES = 16
NON_SEARCHABLE_PRUNE_META_KEY = "message_search.non_searchable_prune_v1"
# Oversized text stays searchable via the original predicate, not a truncated
# index. Bound tokenization and Python allocations even for pathological rows.
MAX_INDEX_CHARACTERS = 64 * 1024
_TEXT_PREFIX = f"lower(substr(content_text, 1, {MAX_INDEX_CHARACTERS + 1}))"
_SEARCHABLE_TYPES = types_with("searchable")
PASS_SECONDS = 5.0
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_FTS_DDL = """CREATE VIRTUAL TABLE message_search_fts USING fts5(
    content_text, content='', contentless_delete=1,
    tokenize='trigram case_sensitive 1', detail=none
)"""


@dataclass(frozen=True)
class _PruneState:
    doc_id: int
    done: bool
    pruned: int
    clean_backfill: bool = False


@dataclass(frozen=True)
class _PrunePlan:
    start_doc_id: int
    candidates: tuple[tuple[int, str], ...]
    next_cursor: int
    done: bool


def _available(conn: Connection) -> bool:
    # contentless_delete avoids storing a second copy of all message text. Older
    # SQLite can still read/write the ledger and journal; it just uses LIKE.
    version = tuple(int(part) for part in conn.exec_driver_sql("SELECT sqlite_version()").scalar_one().split("."))
    return version >= (3, 43, 0)


def _has_table(conn: Connection, name: str) -> bool:
    return conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
    ).first() is not None


def _prepare_match_expression(conn: Connection, query: str) -> str | None:
    """Validate FTS5 readiness and build a safe trigram MATCH expression, or None."""
    if len(query) < 3 or "\x00" in query or not _available(conn):
        return None
    if not _has_table(conn, "message_search_fts"):
        return None
    ready = conn.exec_driver_sql("SELECT ready FROM message_search_state WHERE id = 1").scalar()
    if ready != 1:
        return None
    normalized = query.translate(_ASCII_LOWER)
    # A bounded subset suffices: these are necessary, not sufficient, matches.
    offsets = range(0, len(normalized) - 2, max(1, (len(normalized) - 2) // 8))
    terms = list(dict.fromkeys(normalized[i:i + 3] for i in offsets))[:8]
    expression = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
    # A runtime without FTS5 may open a database indexed by a different binary.
    # Probe the module without reading any documents before constructing MATCH.
    try:
        conn.exec_driver_sql("SELECT rowid FROM message_search_fts LIMIT 0")
    except OperationalError as exc:
        if _unsupported(exc):
            return None
        raise
    return expression


def _build_candidates_subquery(expression: str) -> Subquery:
    from storage.models import messages

    # CROSS JOIN is intentional: without it SQLite can scan the entire platform
    # index and probe candidates per row, even with a tiny FTS result. Flattening
    # this subquery preserves that join-order fence. Only outer-selected columns
    # are read (not content_json), and every remaining filter stays outside.
    return text("""
        SELECT messages.* FROM (
            SELECT d.message_id FROM message_search_fts
            JOIN message_search_documents AS d ON d.id = message_search_fts.rowid
            WHERE message_search_fts MATCH :message_search_match
            UNION SELECT message_id FROM message_search_dirty
            UNION SELECT message_id FROM message_search_documents WHERE oversized = 1
        ) AS candidates
        CROSS JOIN messages ON messages.id = candidates.message_id
    """).bindparams(message_search_match=expression).columns(*messages.c).subquery("search_messages")


def candidate_messages(conn: Connection, query: str) -> Subquery | None:
    """Return candidate ledger rows for ``types_with("searchable")``, or None.

    Only searchable message types are indexed in FTS5; callers querying custom
    non-searchable types must bypass FTS5 and read the authoritative ledger.
    MATCH uses quoted *individual trigrams*, never user query syntax. detail=none
    permits only three-character tokens. The original escaped ILIKE remains the
    final authority for adjacency, punctuation, Unicode and literal wildcards.
    """
    expression = _prepare_match_expression(conn, query)
    if expression is None:
        return None
    return _build_candidates_subquery(expression)


def probe_candidates(
    conn: Connection,
    query: str,
    *,
    selective_limit: int,
) -> tuple[Subquery, bool] | None:
    """Return ``(candidates_subquery, is_selective)`` when FTS5 is ready, else ``None``.

    Covers ``types_with("searchable")`` only; callers requesting non-searchable
    types must bypass FTS5. Performs a bounded ``LIMIT (selective_limit + 1)``
    probe on ``message_search_fts`` so callers can keep selective 3+ char queries
    on FTS5 while routing high-frequency queries (which would randomly fetch tens
    of thousands of heap rows before sorting) through the newest-first K-way merge
    first.
    """
    expression = _prepare_match_expression(conn, query)
    if expression is None:
        return None
    cap = max(int(selective_limit), 0) + 1
    hits = conn.exec_driver_sql(
        "SELECT rowid FROM message_search_fts WHERE message_search_fts MATCH ? LIMIT ?",
        (expression, cap),
    ).all()
    return _build_candidates_subquery(expression), len(hits) < cap


def _unsupported(exc: OperationalError) -> bool:
    return any(fragment in str(exc.orig).lower() for fragment in (
        "no such module: fts5", "no such tokenizer: trigram", "unrecognized option: \"contentless_delete\"",
    ))


def _index_message(conn: Connection, message_id: str, content_text: str | None) -> None:
    if content_text is not None:
        conn.exec_driver_sql(
            "INSERT OR IGNORE INTO message_search_documents (message_id) VALUES (?)", (message_id,)
        )
    docid = conn.exec_driver_sql(
        "SELECT id FROM message_search_documents WHERE message_id = ?", (message_id,)
    ).scalar()
    if docid is not None:
        conn.exec_driver_sql("DELETE FROM message_search_fts WHERE rowid = ?", (docid,))
        if content_text is None:
            conn.exec_driver_sql("DELETE FROM message_search_documents WHERE id = ?", (docid,))
        else:
            oversized = len(content_text) > MAX_INDEX_CHARACTERS
            conn.exec_driver_sql(
                "UPDATE message_search_documents SET oversized = ? WHERE id = ?", (int(oversized), docid)
            )
            if not oversized:
                conn.exec_driver_sql(
                    "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)", (docid, content_text)
                )
    conn.exec_driver_sql("DELETE FROM message_search_dirty WHERE message_id = ?", (message_id,))


def _read_prune_state(conn: Connection) -> _PruneState | None:
    """Read resumable legacy prune progress from ``state_meta``, or None if unavailable."""
    if not _has_table(conn, "state_meta"):
        return None
    raw = conn.exec_driver_sql(
        "SELECT value_json FROM state_meta WHERE key = ?",
        (NON_SEARCHABLE_PRUNE_META_KEY,),
    ).scalar()
    if raw is None:
        return _PruneState(doc_id=0, done=False, pruned=0)
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return _PruneState(doc_id=0, done=False, pruned=0)
    if not isinstance(payload, dict):
        return _PruneState(doc_id=0, done=False, pruned=0)
    doc_id = payload.get("doc_id")
    pruned = payload.get("pruned")
    done = payload.get("done")
    stored_types = payload.get("searchable_types")
    valid_doc_id = isinstance(doc_id, int) and not isinstance(doc_id, bool) and doc_id >= 0
    valid_pruned = isinstance(pruned, int) and not isinstance(pruned, bool) and pruned >= 0
    valid_done = isinstance(done, bool)
    valid_types = (
        isinstance(stored_types, list)
        and all(isinstance(item, str) for item in stored_types)
    )
    safe_pruned = pruned if valid_pruned else 0
    if not (valid_doc_id and valid_done and valid_types):
        return _PruneState(doc_id=0, done=False, pruned=safe_pruned)
    # Reset the cursor only if a previously searchable type was removed so
    # entries of that type are pruned; adding new searchable types needs no rescan.
    if set(stored_types) - frozenset(_SEARCHABLE_TYPES):
        return _PruneState(doc_id=0, done=False, pruned=safe_pruned)
    return _PruneState(
        doc_id=doc_id,
        done=done,
        pruned=safe_pruned,
        clean_backfill=payload.get("clean_backfill") is True,
    )


def _write_prune_state(
    conn: Connection,
    *,
    doc_id: int,
    done: bool,
    pruned: int,
    clean_backfill: bool = False,
) -> None:
    if not _has_table(conn, "state_meta"):
        return
    data: dict[str, object] = {
        "doc_id": int(doc_id),
        "done": bool(done),
        "searchable_types": sorted(_SEARCHABLE_TYPES),
        "pruned": int(pruned),
    }
    if clean_backfill:
        data["clean_backfill"] = True
    payload = json.dumps(
        data,
        separators=(",", ":"),
        sort_keys=True,
    )
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    conn.exec_driver_sql(
        """
        INSERT INTO state_meta (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (NON_SEARCHABLE_PRUNE_META_KEY, payload, now),
    )


def _clear_prune_state(conn: Connection) -> None:
    if not _has_table(conn, "state_meta"):
        return
    conn.exec_driver_sql(
        "DELETE FROM state_meta WHERE key = ?",
        (NON_SEARCHABLE_PRUNE_META_KEY,),
    )


def _plan_prune_batch(conn: Connection, start_doc_id: int) -> _PrunePlan:
    """Scan a bounded read-only slice of ``message_search_documents`` for legacy prune candidates."""
    scan_cap = max(int(PRUNE_SCAN_BATCH), 1)
    delete_cap = max(int(PRUNE_DELETE_BATCH), 1)
    searchable = frozenset(_SEARCHABLE_TYPES)
    scanned = conn.exec_driver_sql(
        """
        SELECT d.id, d.message_id, m.type
        FROM message_search_documents AS d
        LEFT JOIN messages AS m ON m.id = d.message_id
        WHERE d.id > ?
        ORDER BY d.id ASC
        LIMIT ?
        """,
        (start_doc_id, scan_cap),
    ).all()
    if not scanned:
        return _PrunePlan(
            start_doc_id=start_doc_id,
            candidates=(),
            next_cursor=start_doc_id,
            done=True,
        )
    candidates: list[tuple[int, str]] = []
    truncated_by_delete_cap = False
    for doc_id, message_id, msg_type in scanned:
        if msg_type is None or msg_type not in searchable:
            if len(candidates) >= delete_cap:
                truncated_by_delete_cap = True
                break
            candidates.append((int(doc_id), str(message_id)))
    if truncated_by_delete_cap:
        next_cursor = candidates[-1][0]
        done = False
    else:
        next_cursor = int(scanned[-1][0])
        done = len(scanned) < scan_cap
    return _PrunePlan(
        start_doc_id=start_doc_id,
        candidates=tuple(candidates),
        next_cursor=next_cursor,
        done=done,
    )


def _apply_prune_candidates(
    conn: Connection,
    candidates: tuple[tuple[int, str], ...],
) -> int:
    """Re-verify each candidate inside ``BEGIN IMMEDIATE`` and delete confirmed non-searchable/orphan rows."""
    if not candidates:
        return 0
    searchable = frozenset(_SEARCHABLE_TYPES)
    deleted = 0
    for doc_id, expected_message_id in candidates:
        row = conn.exec_driver_sql(
            """
            SELECT d.message_id,
                   m.type,
                   EXISTS(
                       SELECT 1 FROM message_search_dirty AS q
                       WHERE q.message_id = d.message_id
                   )
            FROM message_search_documents AS d
            LEFT JOIN messages AS m ON m.id = d.message_id
            WHERE d.id = ?
            """,
            (doc_id,),
        ).first()
        if row is None:
            continue
        current_message_id, msg_type, is_dirty = row
        if str(current_message_id) != expected_message_id:
            continue
        if is_dirty:
            continue
        if msg_type is not None and msg_type in searchable:
            continue
        conn.exec_driver_sql("DELETE FROM message_search_fts WHERE rowid = ?", (doc_id,))
        conn.exec_driver_sql("DELETE FROM message_search_documents WHERE id = ?", (doc_id,))
        deleted += 1
    return deleted


def _disable_index(conn: Connection) -> str:
    """Stop journaling when this runtime cannot index; retire old backlog boundedly.

    Removing the activation row makes triggers inert. A future capable runtime
    starts a full backfill, never trusts the stale derived cache, and reactivates
    journaling in the same transaction as its first indexed batch.
    """
    conn.exec_driver_sql("DELETE FROM message_search_state WHERE id = 1")
    _clear_prune_state(conn)
    conn.exec_driver_sql("""
        DELETE FROM message_search_dirty WHERE message_id IN (
            SELECT message_id FROM message_search_dirty ORDER BY message_id LIMIT ?
        )
    """, (BATCH_SIZE,))
    return "pending" if conn.exec_driver_sql("SELECT 1 FROM message_search_dirty LIMIT 1").first() else "unsupported"


def run_batch(engine: Engine, *, cancel_event: Event | None = None) -> str:
    """Commit at most one small batch; return pending/idle/cancelled/unsupported.

    The cursor, index and journal acknowledgements share one SQLite transaction.
    A crash before commit repeats the batch; after commit it resumes at the next
    key. BEGIN IMMEDIATE serializes maintenance workers with ordinary writers,
    so no write between reading content and acknowledging its id can be lost.
    """
    if cancel_event is not None and cancel_event.is_set():
        return "cancelled"
    with engine.connect() as conn:
        if not _has_table(conn, "message_search_state"):
            return "unsupported"
        supported = _available(conn)
        exists = supported and _has_table(conn, "message_search_fts")
        state = conn.exec_driver_sql("SELECT cursor, ready FROM message_search_state WHERE id = 1").first()
        prune_plan: _PrunePlan | None = None
        if exists and state is not None and state.ready == 1:
            if conn.exec_driver_sql("SELECT 1 FROM message_search_dirty LIMIT 1").first() is None:
                prune_state = _read_prune_state(conn)
                if prune_state is None or prune_state.done:
                    return "idle"
                prune_plan = _plan_prune_batch(conn, prune_state.doc_id)
        conn.rollback()
        if cancel_event is not None and cancel_event.is_set():
            return "cancelled"
        old_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        conn.exec_driver_sql("PRAGMA busy_timeout = 50")
        conn.commit()
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            if not supported:
                status = _disable_index(conn)
                conn.commit()
                return status
            # Re-read after acquiring the lock: a second process may have worked
            # while this worker was waiting. No process-local readiness cache.
            if not _has_table(conn, "message_search_fts"):
                conn.exec_driver_sql(_FTS_DDL)
                conn.exec_driver_sql("DELETE FROM message_search_state WHERE id = 1")
                _clear_prune_state(conn)
            conn.exec_driver_sql("INSERT OR IGNORE INTO message_search_state (id) VALUES (1)")
            state = conn.exec_driver_sql("SELECT cursor, ready FROM message_search_state WHERE id = 1").one()
            result_status = "pending"
            pruned_summary: int | None = None
            searchable_types = tuple(_SEARCHABLE_TYPES)
            searchable_placeholders = ", ".join("?" for _ in searchable_types)
            if state.ready != 1:
                backfill_started_clean = False
                if state.cursor is None:
                    # Only a backfill starting from scratch on an empty documents
                    # table is guaranteed to contain no pre-#5430 legacy or orphan rows.
                    backfill_started_clean = (
                        conn.exec_driver_sql(
                            "SELECT 1 FROM message_search_documents LIMIT 1"
                        ).first()
                        is None
                    )
                    if not backfill_started_clean:
                        _clear_prune_state(conn)
                    rows = conn.exec_driver_sql(
                        f"SELECT id, CASE WHEN type IN ({searchable_placeholders}) "
                        f"THEN {_TEXT_PREFIX} ELSE NULL END FROM messages ORDER BY id LIMIT ?",
                        (*searchable_types, BATCH_SIZE),
                    ).all()
                else:
                    rows = conn.exec_driver_sql(
                        f"SELECT id, CASE WHEN type IN ({searchable_placeholders}) "
                        f"THEN {_TEXT_PREFIX} ELSE NULL END FROM messages WHERE id > ? ORDER BY id LIMIT ?",
                        (*searchable_types, state.cursor, BATCH_SIZE),
                    ).all()
                for message_id, content in rows:
                    _index_message(conn, message_id, content)
                ready_now = len(rows) < BATCH_SIZE
                conn.exec_driver_sql(
                    "UPDATE message_search_state SET cursor = ?, ready = ? WHERE id = 1",
                    (rows[-1][0] if rows else state.cursor, int(ready_now)),
                )
                if ready_now:
                    prune_state = _read_prune_state(conn)
                    is_clean_backfill = backfill_started_clean or (
                        prune_state is not None and prune_state.clean_backfill
                    )
                    if is_clean_backfill:
                        max_doc_id = conn.exec_driver_sql(
                            "SELECT COALESCE(MAX(id), 0) FROM message_search_documents"
                        ).scalar_one()
                        _write_prune_state(conn, doc_id=max_doc_id, done=True, pruned=0)
                    else:
                        _clear_prune_state(conn)
                elif backfill_started_clean:
                    _write_prune_state(
                        conn,
                        doc_id=0,
                        done=False,
                        pruned=0,
                        clean_backfill=True,
                    )
            else:
                rows = conn.exec_driver_sql(
                    f"""
                    SELECT q.message_id,
                           CASE WHEN m.type IN ({searchable_placeholders})
                                THEN lower(substr(m.content_text, 1, {MAX_INDEX_CHARACTERS + 1}))
                                ELSE NULL END
                    FROM message_search_dirty AS q
                    LEFT JOIN messages AS m ON m.id = q.message_id
                    ORDER BY q.message_id LIMIT ?
                """,
                    (*searchable_types, BATCH_SIZE),
                ).all()
                if rows:
                    for message_id, content in rows:
                        _index_message(conn, message_id, content)
                elif prune_plan is not None:
                    current_prune = _read_prune_state(conn)
                    if current_prune is None or current_prune.done:
                        conn.rollback()
                        return "idle"
                    if current_prune.doc_id != prune_plan.start_doc_id:
                        conn.rollback()
                        return "pending"
                    deleted_count = _apply_prune_candidates(conn, prune_plan.candidates)
                    if deleted_count > 0:
                        conn.exec_driver_sql(
                            "INSERT INTO message_search_fts(message_search_fts, rank) VALUES('merge', ?)",
                            (PRUNE_FTS_MERGE_PAGES,),
                        )
                    total_pruned = current_prune.pruned + deleted_count
                    _write_prune_state(
                        conn,
                        doc_id=prune_plan.next_cursor,
                        done=prune_plan.done,
                        pruned=total_pruned,
                    )
                    result_status = "idle" if prune_plan.done else "pending"
                    if prune_plan.done and total_pruned > 0:
                        pruned_summary = total_pruned
                else:
                    conn.rollback()
                    return "pending"
            if cancel_event is not None and cancel_event.is_set():
                conn.rollback()
                return "cancelled"
            conn.commit()
            if pruned_summary is not None:
                logger.info(
                    "Pruned %d legacy non-searchable FTS5 message search entries",
                    pruned_summary,
                )
            return result_status
        except OperationalError as exc:
            conn.rollback()
            if _unsupported(exc):
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                status = _disable_index(conn)
                conn.commit()
                return status
            if _is_sqlite_busy(exc):
                return "pending"
            raise
        finally:
            conn.rollback()
            conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(old_timeout)}")
            conn.commit()


def run_pass(engine: Engine, *, cancel_event: Event | None = None) -> str:
    """Background maintenance only: bounded work, with writer opportunities between batches."""
    deadline = time.monotonic() + PASS_SECONDS
    while True:
        status = run_batch(engine, cancel_event=cancel_event)
        if status != "pending" or time.monotonic() >= deadline:
            return status
        if cancel_event is not None:
            if cancel_event.wait(0.01):
                return "cancelled"
        else:
            time.sleep(0.01)
