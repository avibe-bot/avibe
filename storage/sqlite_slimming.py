"""Safe, bounded, idempotent SQLite slimming and incremental vacuum maintenance.

This module owns three zero-feature-loss storage reclamation passes:

* Pass A — Strip dead ``thinking.signature`` blobs from ``messages.content_json``
  only for pre-compaction context rows (strictly before the session's latest
  clean compaction ``first_kept_seq`` on settled sessions with no open turns)
  or archived / stale background sessions with no open turns and no live forked
  descendants. Redacted thinking blocks (``redacted=True``), text/tool_call
  blocks, and ``context_compaction`` rows are never modified.
  Known-by-design: product forks always cut at the settled head (past the
  latest clean compaction) and existing live forked descendants are protected;
  the internal-only ``as_of`` fork parameter has no product callers, and
  unsigned ``ThinkingBlock`` rows still deserialize and degrade gracefully.
* Pass B — Historical Epoch-3/4 compact backfill (only when the stored
  ``compatibility_epoch`` is supported and ``>= 3`` and the compact tables
  exist):
  1. Strip ``BASELINE_FIELDS`` from ``messages.content_json["model"]["cache"]``
     after preserving the latest valid record in ``session_cache_state``.
  2. Intern inline ``skill.catalog_result`` trace payloads in ``agent_events``
     into ``skill_catalogs`` as ``entries_ref``.
  3. Intern inline ``_resource_access_snapshot`` dicts on ``vault_audit``
     ``proxied`` rows into ``vault_audit_access_snapshots`` as ``{"ref": id}``.
* Pass C (offline ``compact=True`` only) — Drop any of the six rename orphans
  still present on ``agent_runs`` and ``run_definitions``, switch
  ``auto_vacuum`` from ``NONE`` (0) to ``INCREMENTAL`` (2) when needed, and run
  ``VACUUM`` + WAL checkpoint after writer-absence and free-space preflight.

Online passes (``compact=False``) run in small transactions (``BATCH_ROWS``),
hold no SQLite write lock during candidate scans, check ``cancel_event`` and
the ``state_meta`` lease between batches. Only explicit online runs finish with a
bounded ``PRAGMA incremental_vacuum`` on ``INCREMENTAL`` databases. Scheduled
slices leave the freed pages available for reuse and yield to live writers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import shutil
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Optional

from sqlalchemy import Engine, bindparam, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError

from config.json_time import utc_now as _utc_now
from core.read_attribution import track_read_op
from core.agent_core.harness.cache_detail import BASELINE_FIELDS
from core.agent_core.harness.cache_metrics import valid_record
from storage import compatibility, session_cache, vault_snapshots
from storage.agent_session_rows import reserve_write_lock
from storage.context_versions import _PENDING_INPUT as _PENDING_VIBEY_INPUT
from storage.db import _is_sqlite_busy
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.message_search_index import _capped_busy_timeout
from storage.models import (
    agent_events,
    agent_sessions,
    messages,
    skill_catalogs,
    state_meta,
    vault_audit,
)
from storage.redundant_background_indexes import LEGACY_BACKGROUND_INDEXES
from storage.skill_catalogs import CatalogReferenceError

logger = logging.getLogger(__name__)

BATCH_ROWS = 500
SCAN_ROWS = 2000
ROWID_WINDOW = 5000

DEFAULT_INACTIVE_BACKGROUND_DAYS = 30
MIN_INACTIVE_BACKGROUND_DAYS = 7
MAX_INACTIVE_BACKGROUND_DAYS = 365_000
SCHEDULED_BACKFILL_MIN_AGE_DAYS = MIN_INACTIVE_BACKGROUND_DAYS

LEASE_TTL_SECONDS = 3600
LEASE_HEARTBEAT_SECONDS = 60

MIN_RUN_INTERVAL_SECONDS = 24 * 3600
# A minute between unfinished slices, not a day between individual batches.
# Keep writer turns small even when a full slice can drain thousands of rows.
SCHEDULED_RETRY_SECONDS = 60
SCHEDULED_BATCH_ROWS = 16
SCHEDULED_MAX_BATCHES = 128
SCHEDULED_MAX_SCAN_CHUNKS = 192
SCHEDULED_MAX_SECONDS = 3.0
SCHEDULED_BUSY_BATCH_ROWS = 4
SCHEDULED_BUSY_MAX_BATCHES = 32
SCHEDULED_BUSY_MAX_SECONDS = 1.0
_SCHEDULED_BUSY_WRITE_TARGET_SECONDS = 0.015
_SCHEDULED_WRITE_TARGET_SECONDS = 0.050
DAILY_REWRITE_LIMIT_BYTES = 1024 * 1024 * 1024
SLIM_DAILY_BUDGET_KEY = "sqlite_slimming.daily_budget"
_SCHEDULED_YIELD_SECONDS = 0.001
SESSION_DISCOVERY_PAGE = 50

SLIM_LEASE_KEY = "sqlite_slimming.lease"
SLIM_MARKER_KEY = "sqlite_slimming.last_run"
SLIM_CURSOR_KEY = "sqlite_slimming.cursor"

VACUUM_FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024
INCREMENTAL_VACUUM_PAGES = 2000
STATUS_SCAN_MAX_SECONDS = 3.0
HEALTHY_RECLAIMABLE_THRESHOLD_BYTES = 50 * 1024 * 1024
_LEGACY_INDEX_BYTES_PER_ROW_ESTIMATE = 64
_PROGRESS_HANDLER_VM_STEPS = 10_000


def sanitize_storage_error(exc: BaseException, *, max_length: int = 240) -> str:
    """Return a bounded, payload-safe error summary for status files and HTTP APIs.

    Never exposes SQLAlchemy SQL text or bound parameter values (which can contain
    raw conversation messages or vault audit payloads). Strips control characters
    and newlines and truncates strictly to ``max_length`` characters.
    """
    from sqlalchemy.exc import SQLAlchemyError

    if isinstance(exc, SQLAlchemyError):
        orig = getattr(exc, "orig", None)
        if orig is not None:
            orig_msg = str(orig)
            raw = f"{type(orig).__name__}: {orig_msg}" if orig_msg else type(orig).__name__
        else:
            raw = type(exc).__name__
    else:
        msg = str(exc)
        raw = msg if msg else type(exc).__name__
    cleaned = " ".join(
        "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in raw).split()
    )
    if not cleaned:
        cleaned = type(exc).__name__
    if len(cleaned) > max_length:
        if max_length <= 3:
            return cleaned[:max_length]
        return cleaned[: max_length - 3].rstrip() + "..."
    return cleaned


def _is_sqlite_interrupted(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", exc)
    return isinstance(orig, sqlite3.OperationalError) and "interrupted" in str(orig).lower()

# Keep the public name list, but check each index's owner before reporting or
# dropping it. ix_messages_session_created stays until a release whose
# predecessor also uses ix_messages_session_created_id in cache_window.py.
ORPHAN_LEGACY_INDEXES: tuple[str, ...] = tuple(name for _, name in LEGACY_BACKGROUND_INDEXES)

_REQUIRED_COMPACT_TABLES = frozenset(
    {"session_cache_state", "skill_catalogs", "vault_audit_access_snapshots"}
)
_AUDIT_ACCESS_SNAPSHOT_KEY = "_resource_access_snapshot"
_AUTO_VACUUM_MODES: dict[int, str] = {0: "NONE", 1: "FULL", 2: "INCREMENTAL"}
_OPEN_TURN_QUERIES: tuple[tuple[str, str], ...] = (
    ("uq_session_turns_live_session", "state IN ('starting', 'active')"),
    ("uq_session_turns_waiting_successor", "state = 'waiting'"),
)

# Shared query templates pinned by EXPLAIN QUERY PLAN tests so production scans
# and scale regression tests never drift.
_PASS_A_PRE_COMPACTION_SQL = (
    "SELECT id, context_seq, content_json FROM messages "
    "WHERE session_id = :sid "
    "AND context_seq IS NOT NULL AND context_seq < :before_seq AND context_seq > :last_seq "
    "AND content_json LIKE '%\"thinking\"%' AND content_json LIKE '%\"signature\"%' "
    "ORDER BY context_seq ASC LIMIT :limit"
)
_PASS_A_STRIP_ALL_SQL = (
    "SELECT id, created_at, content_json FROM messages "
    "WHERE session_id = :sid "
    "AND (created_at, id) > (:last_created, :last_id) "
    "AND content_json LIKE '%\"thinking\"%' AND content_json LIKE '%\"signature\"%' "
    "ORDER BY created_at ASC, id ASC LIMIT :limit"
)
_PASS_B1_CACHE_ROWID_SQL = (
    "SELECT rowid, id, session_id, created_at, content_json FROM messages NOT INDEXED "
    "WHERE rowid > :lo AND rowid <= :hi "
    "AND author = 'agent' AND context_seq IS NOT NULL "
    "AND content_json LIKE '%\"cache\"%' "
    "AND (content_json LIKE '%\"prefix\"%' "
    "     OR content_json LIKE '%\"route_hashes\"%' "
    "     OR content_json LIKE '%\"tool_hashes\"%') "
    "ORDER BY rowid ASC"
)
_PASS_B2_SKILL_CATALOG_SQL = (
    "SELECT id, created_at, content_json FROM agent_events "
    "WHERE visibility = 'trace' "
    "AND event_type IN ('skill.catalog_result', 'skill.load_result') "
    "AND event_type = 'skill.catalog_result' "
    "AND (created_at, id) > (:last_created, :last_id) "
    "AND content_json LIKE '%\"entries\"%' "
    "ORDER BY created_at ASC, id ASC LIMIT :limit"
)
_PASS_B2_SKILL_CATALOG_BOUNDED_SQL = (
    "SELECT id, created_at, content_json FROM agent_events "
    "WHERE visibility = 'trace' "
    "AND event_type IN ('skill.catalog_result', 'skill.load_result') "
    "AND event_type = 'skill.catalog_result' "
    "AND (created_at, id) > (:last_created, :last_id) "
    "AND created_at < :cutoff "
    "AND content_json LIKE '%\"entries\"%' "
    "ORDER BY created_at ASC, id ASC LIMIT :limit"
)
_PASS_B3_VAULT_ROWID_SQL = (
    "SELECT rowid, id, ts, delivery FROM vault_audit NOT INDEXED "
    "WHERE rowid > :lo AND rowid <= :hi "
    "AND event = 'proxied' AND delivery IS NOT NULL "
    "AND delivery LIKE '%\"_resource_access_snapshot\"%' "
    "AND CASE WHEN json_valid(delivery) "
    "         THEN json_type(delivery, '$._resource_access_snapshot') = 'object' "
    "              AND json_type(delivery, '$._resource_access_snapshot.ref') IS NULL "
    "         ELSE 0 END "
    "ORDER BY rowid ASC"
)
_NEW_SESSIONS_SINCE_ROWID_SQL = (
    "SELECT id, status, visibility, agent_status, last_active_at, updated_at, metadata_json "
    "FROM agent_sessions NOT INDEXED "
    "WHERE rowid > :snapshot_max_rowid "
    "ORDER BY rowid ASC"
)
_SESSION_SENTINEL_BY_ROWID_SQL = (
    "SELECT id, created_at FROM agent_sessions NOT INDEXED "
    "WHERE rowid = :snapshot_max_rowid"
)
_PASS_A_SESSION_PAGE_SQL = (
    "SELECT rowid AS _rowid, id, status, visibility, agent_status, last_active_at, updated_at, metadata_json "
    "FROM agent_sessions "
    "WHERE id > :last_id "
    "ORDER BY id ASC LIMIT :limit"
)
_FORK_SESSIONS_ROWID_SQL = (
    "SELECT id, status, visibility, agent_status, last_active_at, updated_at, metadata_json "
    "FROM agent_sessions NOT INDEXED "
    "WHERE rowid > :lo AND rowid <= :hi "
    "AND metadata_json LIKE '%fork_source_session_id%' "
    "ORDER BY rowid ASC"
)
_PASS_A_LATEST_MSG_CREATED_SQL = (
    "SELECT created_at, rowid FROM messages "
    "WHERE session_id = :sid "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
_CLEAN_WATERMARK_SKEW_SECONDS = 3600
_MAX_FORK_WATCH_REFRESHES = 3


def validate_inactive_background_days(value: Any, *, field: str = "inactive background days") -> int:
    """Validate the stale-background threshold without silently clamping."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not MIN_INACTIVE_BACKGROUND_DAYS <= value <= MAX_INACTIVE_BACKGROUND_DAYS
    ):
        raise ValueError(
            f"{field} must be an integer between {MIN_INACTIVE_BACKGROUND_DAYS} "
            f"and {MAX_INACTIVE_BACKGROUND_DAYS}"
        )
    return value


def validate_max_batches(value: Any, *, field: str = "max_batches") -> int:
    """Validate an explicit batch budget."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        normalized = value.strip()
        if not normalized:
            return None
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _cutoff_moment(inactive_background_days: int, *, now: Optional[datetime] = None) -> datetime:
    days = validate_inactive_background_days(inactive_background_days)
    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(timezone.utc) - timedelta(days=days)
    except OverflowError as exc:
        raise ValueError("inactive_background_days produces an unrepresentable cutoff") from exc


def _validate_backfill_older_than_days(value: Any, *, field: str = "backfill_older_than_days") -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_INACTIVE_BACKGROUND_DAYS
    ):
        raise ValueError(f"{field} must be an integer between 1 and {MAX_INACTIVE_BACKGROUND_DAYS}")
    return value


def _backfill_cutoff_moment(
    backfill_older_than_days: Optional[int],
    *,
    now: datetime,
) -> Optional[datetime]:
    if backfill_older_than_days is None:
        return None
    days = _validate_backfill_older_than_days(backfill_older_than_days)
    try:
        return now.astimezone(timezone.utc) - timedelta(days=days)
    except OverflowError as exc:
        raise ValueError("backfill_older_than_days produces an unrepresentable cutoff") from exc


def _is_older_than_cutoff(raw_timestamp: Any, cutoff: Optional[datetime]) -> bool:
    if cutoff is None:
        return True
    parsed = _parse_iso(raw_timestamp)
    return parsed is not None and parsed < cutoff


def _dump_compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _utf8_len(text_value: str) -> int:
    return len(text_value.encode("utf-8"))


def _auto_vacuum_mode_name(code: int) -> str:
    return _AUTO_VACUUM_MODES.get(code, f"UNKNOWN({code})")


def _existing_tables(conn: Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _existing_indexes(conn: Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }


def _orphan_legacy_indexes_present(conn: Connection) -> list[str]:
    rows = conn.execute(
        text(
            "SELECT tbl_name, name FROM main.sqlite_master "
            "WHERE type = 'index' AND name IN :names ORDER BY name"
        ).bindparams(bindparam("names", expanding=True)),
        {"names": ORPHAN_LEGACY_INDEXES},
    )
    return [name for table, name in rows if (table, name) in LEGACY_BACKGROUND_INDEXES]


def _pragma_storage_stats(conn: Connection) -> dict[str, Any]:
    page_size = int(conn.exec_driver_sql("PRAGMA page_size").scalar() or 0)
    page_count = int(conn.exec_driver_sql("PRAGMA page_count").scalar() or 0)
    freelist_count = int(conn.exec_driver_sql("PRAGMA freelist_count").scalar() or 0)
    auto_vacuum = int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0)
    return {
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "database_bytes": page_size * page_count,
        "reclaimable_freelist_bytes": page_size * freelist_count,
        "auto_vacuum": auto_vacuum,
        "auto_vacuum_mode": _auto_vacuum_mode_name(auto_vacuum),
    }


def run_incremental_vacuum(
    engine: Engine,
    *,
    max_pages: int = INCREMENTAL_VACUUM_PAGES,
) -> dict[str, Any]:
    """Reclaim up to ``max_pages`` freelist pages online when ``auto_vacuum == 2``.

    Runs outside any transaction (``AUTOCOMMIT``) and finishes with a
    non-blocking ``PASSIVE`` WAL checkpoint when pages were freed so reclaimed
    space can return to the OS without stalling live writers.
    """
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("max_pages must be a positive integer")
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            auto_vacuum = int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0)
            if auto_vacuum != 2:
                return {
                    "status": "skipped",
                    "reason": "not_incremental",
                    "auto_vacuum": auto_vacuum,
                    "auto_vacuum_mode": _auto_vacuum_mode_name(auto_vacuum),
                    "reclaimed_pages": 0,
                }
            freelist_before = int(conn.exec_driver_sql("PRAGMA freelist_count").scalar() or 0)
            if freelist_before <= 0:
                return {
                    "status": "skipped",
                    "reason": "no_freelist",
                    "auto_vacuum": auto_vacuum,
                    "auto_vacuum_mode": "INCREMENTAL",
                    "reclaimed_pages": 0,
                }
            # SQLite's ``PRAGMA incremental_vacuum(N)`` yields between pages;
            # SQLAlchemy's ``exec_driver_sql`` closes 0-column statements after
            # a single step. Step the raw DBAPI cursor to completion so up to
            # ``max_pages`` pages are actually reclaimed.
            raw_conn = conn.connection.driver_connection
            cursor = raw_conn.execute(f"PRAGMA incremental_vacuum({max_pages})")
            try:
                cursor.fetchall()
            finally:
                cursor.close()
            freelist_after = int(conn.exec_driver_sql("PRAGMA freelist_count").scalar() or 0)
            reclaimed_pages = max(freelist_before - freelist_after, 0)
            if reclaimed_pages > 0:
                try:
                    conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
                except (OperationalError, sqlite3.OperationalError):
                    pass
            return {
                "status": "reclaimed" if reclaimed_pages > 0 else "no_change",
                "auto_vacuum": auto_vacuum,
                "auto_vacuum_mode": "INCREMENTAL",
                "freelist_before": freelist_before,
                "freelist_after": freelist_after,
                "reclaimed_pages": reclaimed_pages,
            }
    except (OperationalError, sqlite3.OperationalError) as exc:
        return {
            "status": "deferred",
            "reason": f"incremental_vacuum_failed: {exc.__class__.__name__}",
            "reclaimed_pages": 0,
        }


# --- lease & metadata helpers -------------------------------------------------


def _read_meta(conn: Connection, key: str) -> Optional[dict[str, Any]]:
    value = conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == key)).scalar_one_or_none()
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _write_meta(conn: Connection, key: str, payload: dict[str, Any], *, now: datetime) -> None:
    stamp = _iso(now)
    conn.execute(state_meta.delete().where(state_meta.c.key == key))
    conn.execute(
        state_meta.insert().values(key=key, value_json=json.dumps(payload, sort_keys=True), updated_at=stamp)
    )


def get_last_run(conn: Connection) -> Optional[dict[str, Any]]:
    if "state_meta" not in _existing_tables(conn):
        return None
    return _read_meta(conn, SLIM_MARKER_KEY)


def should_run(
    conn: Connection,
    *,
    now: Optional[datetime] = None,
    min_interval_seconds: int = MIN_RUN_INTERVAL_SECONDS,
) -> bool:
    """Throttle completed sweeps daily, but resume a persisted backlog promptly."""
    last = get_last_run(conn)
    if not last:
        return True
    if last.get("truncated") is True:
        min_interval_seconds = min(min_interval_seconds, SCHEDULED_RETRY_SECONDS)
    finished = _parse_iso(last.get("finished_at"))
    if finished is None:
        return True
    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc) - finished >= timedelta(seconds=min_interval_seconds)


def try_acquire_lease(
    conn: Connection, *, now: Optional[datetime] = None, ttl_seconds: int = LEASE_TTL_SECONDS,
) -> Optional[str]:
    """Cross-process lease serialized by an immediate SQLite writer reservation."""
    moment = now or _utc_now()
    token = uuid.uuid4().hex
    conn.exec_driver_sql("UPDATE state_meta SET updated_at = updated_at WHERE key = ?", (SLIM_LEASE_KEY,))
    existing = _read_meta(conn, SLIM_LEASE_KEY)
    if existing:
        expires = _parse_iso(existing.get("expires_at"))
        if expires is not None and expires > moment and existing.get("token") != token:
            return None
    conn.execute(state_meta.delete().where(state_meta.c.key == SLIM_LEASE_KEY))
    try:
        conn.execute(
            state_meta.insert().values(
                key=SLIM_LEASE_KEY,
                value_json=json.dumps(
                    {"token": token, "expires_at": _iso(moment + timedelta(seconds=ttl_seconds))},
                    sort_keys=True,
                ),
                updated_at=_iso(moment),
            )
        )
    except IntegrityError:
        return None
    return token


def renew_lease(
    conn: Connection, token: str, *, now: Optional[datetime] = None, ttl_seconds: int = LEASE_TTL_SECONDS,
) -> bool:
    """Extend this runner's lease with one token-conditional UPDATE."""
    moment = now or _utc_now()
    result = conn.execute(
        state_meta.update()
        .where(
            state_meta.c.key == SLIM_LEASE_KEY,
            func_json_token(state_meta.c.value_json) == token,
        )
        .values(
            value_json=json.dumps(
                {"token": token, "expires_at": _iso(moment + timedelta(seconds=ttl_seconds))},
                sort_keys=True,
            ),
            updated_at=_iso(moment),
        )
    )
    return int(result.rowcount or 0) == 1


def release_lease(conn: Connection, token: Optional[str] = None) -> None:
    if token is None:
        conn.execute(state_meta.delete().where(state_meta.c.key == SLIM_LEASE_KEY))
        return
    conn.execute(
        state_meta.delete().where(
            state_meta.c.key == SLIM_LEASE_KEY,
            func_json_token(state_meta.c.value_json) == token,
        )
    )


def func_json_token(column: Any) -> Any:
    from sqlalchemy import func

    return func.json_extract(column, "$.token")


# --- Pass A helpers: dead thinking.signature eligibility & transform ----------


@dataclass(frozen=True)
class _SessionThinkingRule:
    session_id: str
    strip_all: bool
    # When ``strip_all`` is False, only rows with ``context_seq IS NOT NULL``
    # and ``context_seq < strip_before_seq`` are eligible.
    strip_before_seq: Optional[int]


@dataclass(frozen=True)
class _ForkWatchState:
    """Bounded fork-change witness captured on the read snapshot for Pass A.

    SQLite allocates unkeyed rowids strictly above ``MAX(rowid)`` as long as
    the highest-rowid sentinel row ``(snapshot_max_rowid, sentinel_id,
    sentinel_created_at)`` still exists unchanged. If that sentinel is deleted
    (enabling rowid reuse), the batch aborts without mutating and Pass A
    refreshes the witness on an unlocked read connection.
    """

    snapshot_max_rowid: int
    sentinel_id: Optional[str]
    sentinel_created_at: Optional[str]
    watched_children_by_ancestor: dict[str, set[str]]


def _open_turn_session_ids(
    conn: Connection,
    tables: set[str],
    *,
    session_ids: Optional[Collection[str]] = None,
    indexes: Optional[set[str]] = None,
) -> set[str]:
    """Find sessions with a live or waiting turn via the partial unique indexes.

    Splitting ``('starting', 'active')`` and ``'waiting'`` lets SQLite use
    ``uq_session_turns_live_session`` and ``uq_session_turns_waiting_successor``
    instead of scanning turn history. When ``session_ids`` is given, the lookup
    is restricted to those exact batch sessions.
    """
    if "session_turns" not in tables:
        return set()
    scoped_ids: Optional[list[str]] = None
    if session_ids is not None:
        scoped_ids = sorted({str(sid) for sid in session_ids if sid})
        if not scoped_ids:
            return set()
    present_indexes = indexes if indexes is not None else _existing_indexes(conn)
    found: set[str] = set()
    for index_name, predicate in _OPEN_TURN_QUERIES:
        hint = f"INDEXED BY {index_name} " if index_name in present_indexes else ""
        if scoped_ids is not None:
            stmt = text(
                f"SELECT session_id FROM session_turns {hint}"
                f"WHERE {predicate} AND session_id IN :sids"
            ).bindparams(bindparam("sids", expanding=True))
            rows = conn.execute(stmt, {"sids": scoped_ids}).scalars()
        else:
            stmt = text(f"SELECT session_id FROM session_turns {hint}WHERE {predicate}")
            rows = conn.execute(stmt).scalars()
        found.update(str(sid) for sid in rows if sid)
    return found


def count_running_agents(
    conn: Connection,
    *,
    tables: Optional[set[str]] = None,
    indexes: Optional[set[str]] = None,
) -> int:
    """Count distinct sessions with an active or waiting turn via partial indexes.

    Strictly O(active) using ``uq_session_turns_live_session`` and
    ``uq_session_turns_waiting_successor``; never scans ``agent_sessions`` or
    ``agent_events``.
    """
    present_tables = tables if tables is not None else _existing_tables(conn)
    return len(_open_turn_session_ids(conn, present_tables, indexes=indexes))


def _logical_database_bytes(db_path: Path) -> int:
    """Return SQLite's logical database size (``page_count * page_size``) read-only."""
    if not db_path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    except (sqlite3.Error, OSError, ValueError):
        return 0
    try:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        return max(0, page_size * page_count)
    except (sqlite3.Error, TypeError, ValueError, IndexError):
        return 0
    finally:
        conn.close()


def compact_disk_space_preflight(
    db_path: Path,
    *,
    database_bytes: Optional[int] = None,
    free_space_margin_bytes: int = VACUUM_FREE_SPACE_MARGIN_BYTES,
    disk_usage: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """Check whether free disk space satisfies offline ``VACUUM`` requirements.

    Uses the logical SQLite size (``max(file_bytes, page_count * page_size)``)
    so WAL-resident growth is accounted for consistently across
    ``_offline_compact``, ``GET /api/storage/slim``, and
    ``POST /api/storage/slim/compact``.
    """
    if database_bytes is not None:
        db_bytes = max(int(database_bytes), 0)
    else:
        try:
            file_bytes = db_path.stat().st_size if db_path.exists() else 0
        except OSError:
            file_bytes = 0
        db_bytes = max(file_bytes, _logical_database_bytes(db_path))
    wal_bytes = _wal_size(db_path)
    effective_db_bytes = max(db_bytes, 1)
    required_bytes = 2 * effective_db_bytes + wal_bytes + free_space_margin_bytes
    _disk_usage = disk_usage or shutil.disk_usage
    try:
        free_bytes = int(_disk_usage(str(db_path.parent)).free)
    except OSError:
        return {
            "db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "disk_free_bytes": None,
            "disk_required_bytes": required_bytes,
            "disk_sufficient": False,
            "disk_shortfall_bytes": required_bytes,
            "error": "free_space_unknown",
        }
    sufficient = free_bytes >= required_bytes
    shortfall_bytes = max(0, required_bytes - free_bytes)
    return {
        "db_bytes": db_bytes,
        "wal_bytes": wal_bytes,
        "disk_free_bytes": free_bytes,
        "disk_required_bytes": required_bytes,
        "disk_sufficient": sufficient,
        "disk_shortfall_bytes": shortfall_bytes,
        "error": None,
    }


def _estimate_legacy_indexes_bytes(
    conn: Connection,
    tables: set[str],
    orphans: list[str],
    page_size: int,
) -> int:
    """Estimate each owner's index bytes with one pair of boundary seeks per table."""
    counts = Counter(table for table, name in LEGACY_BACKGROUND_INDEXES if name in orphans)
    min_index_bytes = max(int(page_size or 0), 4096)
    total = 0
    for table, count in counts.items():
        if table in tables:
            min_rid, max_rid = _rowid_bounds(conn, table)
            est_rows = max_rid - min_rid + 1 if max_rid > 0 and max_rid >= min_rid else 0
            total += count * max(min_index_bytes, est_rows * _LEGACY_INDEX_BYTES_PER_ROW_ESTIMATE)
    return total


def _strided_order(items: list[Any], *, groups: int = 8) -> list[Any]:
    """Reorder items in round-robin strata so time-bounded scans sample evenly."""
    count = len(items)
    if count <= groups:
        return items
    step = max(1, count // groups)
    ordered: list[Any] = []
    for offset in range(step):
        ordered.extend(items[offset::step])
    return ordered


def _latest_clean_compaction_info(
    conn: Connection,
    session_id: str,
    *,
    has_compaction_index: bool,
) -> Optional[tuple[int, Optional[str]]]:
    """Return ``(first_kept_seq, created_at)`` of the latest clean ``context_compaction`` row."""
    from core.agent_core.harness.projection import _PAYLOAD_SHAPES, is_reset_payload
    from storage.agent_transcript import TranscriptError, _ancestry, _event_entry
    from storage.carry_projection import read_projection

    try:
        chain = _ancestry(conn, session_id)
        projection = read_projection(conn, chain)
    except (TranscriptError, ValueError, TypeError, KeyError, OperationalError):
        return None

    index_hint = "INDEXED BY ix_agent_events_session_type_context_seq " if has_compaction_index else ""
    bound: Optional[int] = None
    while True:
        sql = (
            f"SELECT * FROM agent_events {index_hint}"
            "WHERE session_id = :member AND event_type = 'context_compaction' "
            "AND visibility = 'context' AND context_seq IS NOT NULL "
            + ("AND context_seq <= :bound " if bound is not None else "")
            + "ORDER BY context_seq DESC LIMIT 1"
        )
        params: dict[str, Any] = {"member": session_id}
        if bound is not None:
            params["bound"] = bound
        row = conn.execute(text(sql), params).mappings().first()
        if row is None:
            return None
        seq = row["context_seq"]
        if type(seq) is not int or seq <= projection.floor:
            return None
        try:
            entry = _event_entry(session_id, row)
            payload = entry.payload
            first_kept = payload.get("first_kept_seq")
            valid_shape = (
                isinstance(payload, dict)
                and _PAYLOAD_SHAPES["compaction"](payload)
                and type(first_kept) is int
                and 0 < first_kept <= seq
            )
            non_empty_or_reset = (
                is_reset_payload(seq, payload)
                or (isinstance(payload.get("summary"), str) and bool(payload["summary"].strip()))
            )
            if valid_shape and non_empty_or_reset and projection.clean_checkpoint(seq, payload):
                created_raw = row.get("created_at")
                return int(first_kept), (str(created_raw) if created_raw is not None else None)
        except (TranscriptError, ValueError, TypeError, KeyError):
            pass
        if seq <= 1:
            return None
        bound = seq - 1


def _latest_clean_compaction_floor(
    conn: Connection,
    session_id: str,
    *,
    has_compaction_index: bool,
) -> Optional[int]:
    """Return ``first_kept_seq`` of the latest clean ``context_compaction`` row.

    Rows strictly below ``first_kept_seq`` (which is always ``<= context_seq``)
    are never replayed by ``context_view`` or ``compact_runtime``.
    """
    info = _latest_clean_compaction_info(conn, session_id, has_compaction_index=has_compaction_index)
    return info[0] if info is not None else None


def _extract_raw_fork_source_id(metadata_json: Any) -> Optional[str]:
    if not isinstance(metadata_json, str) or "fork_source_session_id" not in metadata_json:
        return None
    try:
        parsed = json.loads(metadata_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    source = str(parsed.get("fork_source_session_id") or "").strip()
    return source or None


def _protect_live_fork_ancestors(
    conn: Connection,
    *,
    live_fork_children: list[tuple[str, str]],
    compaction_floors: dict[str, Optional[int]],
    has_compaction_index: bool,
    has_events_table: bool,
    target_ancestors: Optional[set[str]] = None,
    deadline: Optional[float] = None,
) -> dict[str, int]:
    """Compute per-ancestor upper caps protecting live forked descendants.

    Fails closed: if ``_ancestry`` raises ``TranscriptError`` (malformed or
    cyclic fork metadata), the directly referenced ``fork_source_session_id``
    is capped at ``0`` so none of its rows are stripped.
    """
    from storage.agent_transcript import TranscriptError, _ancestry

    ancestor_caps: dict[str, int] = {}
    for child_id, meta_raw in live_fork_children:
        if deadline is not None and time.monotonic() >= deadline:
            break
        raw_source_id = _extract_raw_fork_source_id(meta_raw)
        try:
            chain = _ancestry(conn, child_id)
        except (OperationalError, sqlite3.OperationalError) as exc:
            if deadline is not None and _is_sqlite_interrupted(exc):
                break
            raise
        except (TranscriptError, ValueError, TypeError):
            if raw_source_id and (target_ancestors is None or raw_source_id in target_ancestors):
                ancestor_caps[raw_source_id] = 0
            continue
        ancestors = chain[1:]
        if target_ancestors is not None:
            ancestors = [(aid, bound) for aid, bound in ancestors if aid in target_ancestors]
            if not ancestors:
                continue
        if child_id in compaction_floors:
            child_floor = compaction_floors[child_id] or 0
        else:
            try:
                child_floor = (
                    _latest_clean_compaction_floor(conn, child_id, has_compaction_index=has_compaction_index)
                    if has_events_table
                    else None
                ) or 0
            except (OperationalError, sqlite3.OperationalError) as exc:
                if deadline is not None and _is_sqlite_interrupted(exc):
                    break
                raise
            compaction_floors[child_id] = child_floor or None
        for ancestor_id, bound in ancestors:
            if bound is None or child_floor <= bound:
                prev = ancestor_caps.get(ancestor_id)
                ancestor_caps[ancestor_id] = child_floor if prev is None else min(prev, child_floor)
    return ancestor_caps


def _compute_thinking_session_rules(
    conn: Connection,
    *,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
    cancel_event: Optional[threading.Event] = None,
    deadline: Optional[float] = None,
    include_fork_watch: bool = True,
    stats_out: Optional[dict[str, Any]] = None,
) -> tuple[list[_SessionThinkingRule], _ForkWatchState]:
    """Compute per-session stripping boundaries and a bounded fork-watch witness."""
    empty_watch = _ForkWatchState(
        snapshot_max_rowid=0,
        sentinel_id=None,
        sentinel_created_at=None,
        watched_children_by_ancestor={},
    )
    if (
        "agent_sessions" not in tables
        or "messages" not in tables
        or (cancel_event is not None and cancel_event.is_set())
    ):
        return [], empty_watch
    if deadline is not None and time.monotonic() >= deadline:
        if stats_out is not None:
            stats_out.update({"total_sessions": 0, "processed_sessions": 0, "truncated": True})
        return [], empty_watch
    open_turns = _open_turn_session_ids(conn, tables, indexes=indexes)
    has_compaction_index = "ix_agent_events_session_type_context_seq" in indexes
    has_events_table = "agent_events" in tables

    sentinel_row = conn.exec_driver_sql(
        "SELECT rowid, id, created_at FROM agent_sessions NOT INDEXED ORDER BY rowid DESC LIMIT 1"
    ).first()
    if sentinel_row is None:
        return [], empty_watch
    snapshot_max_rowid = int(sentinel_row[0])
    sentinel_id = str(sentinel_row[1])
    sentinel_created_at = str(sentinel_row[2])
    session_rows = conn.execute(
        select(
            agent_sessions.c.id,
            agent_sessions.c.status,
            agent_sessions.c.visibility,
            agent_sessions.c.agent_status,
            agent_sessions.c.last_active_at,
            agent_sessions.c.updated_at,
            agent_sessions.c.metadata_json,
        ).order_by(agent_sessions.c.id)
    ).mappings().all()

    total_sessions = len(session_rows)
    iter_rows = _strided_order(list(session_rows)) if deadline is not None else session_rows
    processed_rows: list[Any] = []
    truncated = False

    rooted = set()
    if "context_roots" in tables:
        rooted = {sid for pair in conn.exec_driver_sql("SELECT session_id,source_id FROM context_roots") for sid in pair}
    whole_eligible: set[str] = set()
    compaction_floors: dict[str, Optional[int]] = {}
    open_turn_sessions: set[str] = set()
    live_fork_children: list[tuple[str, str]] = []
    all_fork_children: list[tuple[str, str]] = []

    for row in iter_rows:
        if cancel_event is not None and cancel_event.is_set():
            return [], empty_watch
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break
        processed_rows.append(row)
        sid = str(row["id"])
        meta_raw = str(row["metadata_json"] or "")
        if "fork_source_session_id" in meta_raw:
            all_fork_children.append((sid, meta_raw))
        has_open_turn = sid in open_turns or str(row["agent_status"] or "") == "running"
        if has_open_turn:
            open_turn_sessions.add(sid)
        status = str(row["status"] or "")
        visibility = str(row["visibility"] or "")
        activity_dt = _parse_iso(row["last_active_at"]) or _parse_iso(row["updated_at"])
        is_archived = status == "archived" and not has_open_turn
        is_stale_bg = (
            visibility == "background"
            and not has_open_turn
            and activity_dt is not None
            and activity_dt < cutoff
        )
        if sid in rooted:
            # Keep the fork walk for ancestors outside the direct root pair.
            if "fork_source_session_id" in meta_raw:
                live_fork_children.append((sid, meta_raw))
            continue
        if is_archived or is_stale_bg:
            whole_eligible.add(sid)
            continue

        try:
            floor = (
                _latest_clean_compaction_floor(conn, sid, has_compaction_index=has_compaction_index)
                if has_events_table
                else None
            )
        except (OperationalError, sqlite3.OperationalError) as exc:
            if deadline is not None and _is_sqlite_interrupted(exc):
                processed_rows.pop()
                truncated = True
                break
            raise
        compaction_floors[sid] = floor
        if "fork_source_session_id" in meta_raw:
            live_fork_children.append((sid, meta_raw))

    # Index pre-existing fork children (dormant or live) by ancestor so
    # _flush_thinking_batch only checks batch-scoped PKs under the write lock.
    # Read-only planning omits this loop via include_fork_watch=False.
    watched_children_by_ancestor: dict[str, set[str]] = {}
    if include_fork_watch and all_fork_children:
        from storage.agent_transcript import TranscriptError, _ancestry

        for child_id, meta_raw in all_fork_children:
            if cancel_event is not None and cancel_event.is_set():
                return [], empty_watch
            raw_source_id = _extract_raw_fork_source_id(meta_raw)
            try:
                chain = _ancestry(conn, child_id)
                for ancestor_id, _bound in chain[1:]:
                    watched_children_by_ancestor.setdefault(ancestor_id, set()).add(child_id)
            except (TranscriptError, ValueError, TypeError):
                if raw_source_id:
                    watched_children_by_ancestor.setdefault(raw_source_id, set()).add(child_id)

    if cancel_event is not None and cancel_event.is_set():
        return [], empty_watch

    ancestor_caps = (
        _protect_live_fork_ancestors(
            conn,
            live_fork_children=live_fork_children,
            compaction_floors=compaction_floors,
            has_compaction_index=has_compaction_index,
            has_events_table=has_events_table,
            deadline=deadline,
        )
        if live_fork_children and (deadline is None or time.monotonic() < deadline)
        else {}
    )

    rules: list[_SessionThinkingRule] = []
    for row in processed_rows:
        if cancel_event is not None and cancel_event.is_set():
            return [], empty_watch
        sid = str(row["id"])
        if sid in open_turn_sessions:
            # Never strip while a turn is in flight: a live user fork trims the
            # active turn and could land before a compaction written inside it.
            continue
        cap = ancestor_caps.get(sid)
        if sid in whole_eligible:
            if cap is None:
                rules.append(_SessionThinkingRule(sid, strip_all=True, strip_before_seq=None))
            elif cap > 1:
                rules.append(_SessionThinkingRule(sid, strip_all=False, strip_before_seq=cap))
            continue
        floor = compaction_floors.get(sid)
        if floor is None or floor <= 1:
            continue
        effective = floor if cap is None else min(floor, cap)
        if effective > 1:
            rules.append(_SessionThinkingRule(sid, strip_all=False, strip_before_seq=effective))
    if stats_out is not None:
        stats_out.update(
            {
                "total_sessions": total_sessions,
                "processed_sessions": len(processed_rows),
                "truncated": truncated,
            }
        )
    return rules, _ForkWatchState(
        snapshot_max_rowid=snapshot_max_rowid,
        sentinel_id=sentinel_id,
        sentinel_created_at=sentinel_created_at,
        watched_children_by_ancestor=watched_children_by_ancestor,
    )


def _strip_thinking_signatures_from_json(content_json: str) -> Optional[tuple[str, int]]:
    """Strip non-redacted ``thinking.signature`` fields if doing so shrinks bytes.

    Preserves ``redacted=True`` thinking blocks (required by
    ``ThinkingBlock.__post_init__``), text blocks, and tool_call blocks.
    Returns ``(new_json, saved_bytes)`` or ``None`` when unchanged.
    """
    try:
        content = json.loads(content_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(content, dict):
        return None
    model = content.get("model")
    if not isinstance(model, dict):
        return None
    message = model.get("message")
    if not isinstance(message, dict):
        return None
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return None

    changed = False
    new_blocks: list[Any] = []
    for block in blocks:
        if (
            isinstance(block, dict)
            and block.get("type") == "thinking"
            and not block.get("redacted")
            and "signature" in block
        ):
            new_blocks.append({k: v for k, v in block.items() if k != "signature"})
            changed = True
        else:
            new_blocks.append(block)
    if not changed:
        return None

    updated_message = dict(message)
    updated_message["content"] = new_blocks
    updated_model = dict(model)
    updated_model["message"] = updated_message
    updated_content = dict(content)
    updated_content["model"] = updated_model

    new_json = _dump_compact_json(updated_content)
    saved = _utf8_len(content_json) - _utf8_len(new_json)
    if saved <= 0:
        return None
    return new_json, saved


# --- Pass B helpers: Epoch-3/4 compact backfill -------------------------------


def _compact_backfill_status(conn: Connection, tables: set[str], indexes: set[str]) -> dict[str, Any]:
    """Check whether the shared writer gate and schema admit compact backfill.

    Delegates directly to ``compatibility.permits_compact_writes(conn)`` so
    Pass B shares one writer authority with ``session_cache``,
    ``skill_catalogs``, and ``vault_service``.
    """
    try:
        epoch = compatibility.read_compatibility_epoch(conn.connection.driver_connection)
        permitted = compatibility.permits_compact_writes(conn)
    except compatibility.CompatibilityEpochError as exc:
        return {
            "epoch": None,
            "eligible": False,
            "skip_reason": f"invalid_compatibility_epoch: {exc}",
            "skill_catalog_ready": False,
            "vault_snapshot_ready": False,
            "vault_snapshot_skip_reason": "compact_backfill_unavailable",
        }
    if not permitted:
        reason = (
            f"compact_writes_not_permitted (epoch={epoch}, "
            f"verified_writer_epoch={compatibility.VERIFIED_COMPACT_WRITER_EPOCH})"
        )
        return {
            "epoch": epoch,
            "eligible": False,
            "skip_reason": reason,
            "skill_catalog_ready": False,
            "vault_snapshot_ready": False,
            "vault_snapshot_skip_reason": reason,
        }
    missing = sorted(_REQUIRED_COMPACT_TABLES - tables)
    if missing:
        reason = f"missing_compact_tables: {', '.join(missing)}"
        return {
            "epoch": epoch,
            "eligible": False,
            "skip_reason": reason,
            "skill_catalog_ready": False,
            "vault_snapshot_ready": False,
            "vault_snapshot_skip_reason": reason,
        }
    skill_catalog_ready = "ix_agent_events_catalog_ref" in indexes
    vault_snapshot_ready, vault_skip_reason = _vault_high_water_ready(conn, tables)
    return {
        "epoch": epoch,
        "eligible": True,
        "skip_reason": None,
        "skill_catalog_ready": skill_catalog_ready,
        "vault_snapshot_ready": vault_snapshot_ready,
        "vault_snapshot_skip_reason": vault_skip_reason,
    }


def _vault_high_water_ready(conn: Connection, tables: set[str]) -> tuple[bool, Optional[str]]:
    if "state_meta" not in tables or "vault_audit" not in tables:
        return False, "missing_vault_tables"
    raw = conn.execute(
        select(state_meta.c.value_json).where(state_meta.c.key == vault_snapshots.HIGH_WATER_KEY)
    ).scalar_one_or_none()
    if raw is None:
        return False, "vault_snapshot_high_water_uninitialized"
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False, "vault_snapshot_high_water_invalid"
    if type(parsed) is not int or not 0 <= parsed < ((1 << 63) - 1):
        return False, "vault_snapshot_high_water_invalid"
    return True, None


def _strip_cache_baselines_from_json(content_json: str) -> Optional[tuple[dict[str, Any], str, int]]:
    """Extract a valid ``model.cache`` record and return ``(cache, new_json, saved_bytes)``."""
    try:
        content = json.loads(content_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(content, dict):
        return None
    model = content.get("model")
    if not isinstance(model, dict):
        return None
    cache = model.get("cache")
    if not isinstance(cache, dict) or not valid_record(cache):
        return None
    if not any(field in cache for field in BASELINE_FIELDS):
        return None

    stripped_cache = {key: value for key, value in cache.items() if key not in BASELINE_FIELDS}
    updated_model = dict(model)
    updated_model["cache"] = stripped_cache
    updated_content = dict(content)
    updated_content["model"] = updated_model
    new_json = _dump_compact_json(updated_content)
    saved = _utf8_len(content_json) - _utf8_len(new_json)
    if saved <= 0:
        return None
    return cache, new_json, saved


def _prepare_skill_catalog_compaction(content_json: str) -> Optional[tuple[str, str, str, int]]:
    """Return ``(digest, entries_json, new_content_json, saved_bytes)`` when shrinking."""
    try:
        content = json.loads(content_json)
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(content, dict)
        or "entries" not in content
        or "entries_ref" in content
        or not isinstance(content["entries"], list)
    ):
        return None
    try:
        entries_json = json.dumps(
            content["entries"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        digest = hashlib.sha256(entries_json.encode("utf-8")).hexdigest()
        body = {key: value for key, value in content.items() if key != "entries"}
        body["entries_ref"] = digest
        new_json = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    saved = _utf8_len(content_json) - _utf8_len(new_json)
    if saved <= 0:
        return None
    return digest, entries_json, new_json, saved


def _extract_inline_vault_snapshot(delivery_raw: str) -> Optional[tuple[dict[str, Any], dict[str, Any], int]]:
    """Return ``(delivery_dict, snapshot_dict, estimated_saved_bytes)`` for inline v1 ACL snapshots."""
    try:
        delivery = json.loads(delivery_raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(delivery, dict):
        return None
    snapshot = delivery.get(_AUDIT_ACCESS_SNAPSHOT_KEY)
    if (
        not isinstance(snapshot, dict)
        or "ref" in snapshot
        or type(snapshot.get("version")) is not int
        or snapshot["version"] != 1
        or not isinstance(snapshot.get("resources"), list)
    ):
        return None
    # Verify JSON-serializable with allow_nan=False matching vault_snapshots.intern.
    try:
        raw_snapshot = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    estimated_saved = max(_utf8_len(raw_snapshot) - len('{"ref":1}'), 0)
    return delivery, snapshot, estimated_saved


# --- Read-only planning -------------------------------------------------------


def plan_slim(
    engine: Engine,
    *,
    inactive_background_days: int = DEFAULT_INACTIVE_BACKGROUND_DAYS,
    now: Optional[datetime] = None,
    max_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Strictly read-only preview of reclaimable bytes, orphan indexes, and auto_vacuum.

    When ``max_seconds`` is ``None`` (CLI default), performs a complete exact scan.
    When ``max_seconds`` is set (e.g. HTTP status polling on a multi-GB database),
    bounds scan wall-clock time using strided sampling and proportional estimation
    so read requests never stall on gigabytes of ``content_json`` overflow pages.
    """
    days = validate_inactive_background_days(inactive_background_days)
    if max_seconds is not None and (
        isinstance(max_seconds, bool)
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or max_seconds < 0
    ):
        raise ValueError("max_seconds must be a finite non-negative number")
    cutoff = _cutoff_moment(days, now=now)
    cutoff_text = _iso(cutoff)
    started = time.monotonic()
    overall_deadline = started + float(max_seconds) if max_seconds is not None else None
    prep_deadline = started + float(max_seconds) * 0.25 if max_seconds is not None else None
    pass_a_deadline = started + float(max_seconds) * 0.65 if max_seconds is not None else None
    estimated = False

    with engine.connect() as conn:
        tables = _existing_tables(conn)
        indexes = _existing_indexes(conn)
        stats = _pragma_storage_stats(conn)
        orphans = _orphan_legacy_indexes_present(conn)
        backfill = _compact_backfill_status(conn, tables, indexes)
        last_run = get_last_run(conn)
        running_agents_count = count_running_agents(conn, tables=tables, indexes=indexes)
        legacy_indexes_bytes = _estimate_legacy_indexes_bytes(
            conn, tables, orphans, int(stats.get("page_size") or 4096)
        )

        # Attach a SQLite progress handler when bounded by max_seconds so long
        # single-query LIKE scans over overflow pages abort promptly on deadline.
        active_deadline: list[Optional[float]] = [None]
        raw_conn = getattr(getattr(conn, "connection", None), "driver_connection", None)
        has_progress_handler = (
            max_seconds is not None
            and raw_conn is not None
            and callable(getattr(raw_conn, "set_progress_handler", None))
        )
        if has_progress_handler:
            def _deadline_progress_handler() -> int:
                dl = active_deadline[0]
                if dl is not None and time.monotonic() >= dl:
                    return 1
                return 0

            raw_conn.set_progress_handler(_deadline_progress_handler, _PROGRESS_HANDLER_VM_STEPS)

        try:
            # Pass A preview (deadline-bounded rule prep + indexed keyset pagination).
            active_deadline[0] = prep_deadline
            prep_stats: dict[str, Any] = {}
            try:
                rules, _fork_watch = _compute_thinking_session_rules(
                    conn,
                    cutoff=cutoff,
                    tables=tables,
                    indexes=indexes,
                    deadline=prep_deadline,
                    include_fork_watch=False,
                    stats_out=prep_stats,
                )
            except (OperationalError, sqlite3.OperationalError) as exc:
                if prep_deadline is not None and _is_sqlite_interrupted(exc):
                    rules = []
                    prep_stats["truncated"] = True
                else:
                    raise
            if prep_stats.get("truncated"):
                estimated = True
            thinking_rows = 0
            thinking_bytes = 0
            thinking_sessions_with_hits = 0
            active_deadline[0] = pass_a_deadline
            if rules:
                ordered_rules = _strided_order(rules) if pass_a_deadline is not None else rules
                scanned_rules = 0
                pass_a_truncated = False
                for rule in ordered_rules:
                    if pass_a_deadline is not None and time.monotonic() >= pass_a_deadline:
                        pass_a_truncated = True
                        break
                    session_hits = 0
                    rule_finished = True
                    try:
                        for _row_id, content_json in _iter_thinking_candidates_readonly(
                            conn, rule, deadline=pass_a_deadline
                        ):
                            if pass_a_deadline is not None and time.monotonic() >= pass_a_deadline:
                                rule_finished = False
                                pass_a_truncated = True
                                break
                            stripped = _strip_thinking_signatures_from_json(content_json)
                            if stripped is not None:
                                session_hits += 1
                                thinking_rows += 1
                                thinking_bytes += stripped[1]
                    except (OperationalError, sqlite3.OperationalError) as exc:
                        if pass_a_deadline is not None and _is_sqlite_interrupted(exc):
                            rule_finished = False
                            pass_a_truncated = True
                        else:
                            raise
                    if session_hits > 0:
                        thinking_sessions_with_hits += 1
                    if rule_finished:
                        scanned_rules += 1
                    else:
                        break
                if pass_a_truncated and scanned_rules > 0 and scanned_rules < len(ordered_rules):
                    scale = len(ordered_rules) / scanned_rules
                    thinking_rows = round(thinking_rows * scale)
                    thinking_bytes = round(thinking_bytes * scale)
                    thinking_sessions_with_hits = min(
                        len(ordered_rules), round(thinking_sessions_with_hits * scale)
                    )
                    estimated = True
                elif pass_a_truncated:
                    estimated = True

            total_sessions = int(prep_stats.get("total_sessions") or 0)
            processed_sessions = int(prep_stats.get("processed_sessions") or 0)
            if prep_stats.get("truncated") and 0 < processed_sessions < total_sessions:
                prep_scale = total_sessions / processed_sessions
                thinking_rows = round(thinking_rows * prep_scale)
                thinking_bytes = round(thinking_bytes * prep_scale)
                thinking_sessions_with_hits = min(
                    total_sessions, round(thinking_sessions_with_hits * prep_scale)
                )

            # Pass B preview (read-only scans in bounded chunks).
            cache_rows = 0
            cache_bytes = 0
            skill_rows = 0
            skill_bytes = 0
            vault_rows = 0
            vault_bytes = 0

            if backfill["eligible"]:
                if "messages" in tables:
                    pass_b1_deadline = (
                        min(overall_deadline, time.monotonic() + float(max_seconds) * 0.25)
                        if overall_deadline is not None and max_seconds is not None
                        else None
                    )
                    active_deadline[0] = pass_b1_deadline
                    cache_rows, cache_bytes, b1_estimated = _scan_cache_baseline_candidates(
                        conn, deadline=pass_b1_deadline
                    )
                    if b1_estimated:
                        estimated = True
                active_deadline[0] = overall_deadline
                if backfill["skill_catalog_ready"] and "agent_events" in tables:
                    try:
                        for _row_id, content_json in _iter_skill_catalog_candidates(
                            conn, deadline=overall_deadline
                        ):
                            if overall_deadline is not None and time.monotonic() >= overall_deadline:
                                estimated = True
                                break
                            prepared = _prepare_skill_catalog_compaction(content_json)
                            if prepared is not None:
                                skill_rows += 1
                                skill_bytes += prepared[3]
                    except (OperationalError, sqlite3.OperationalError) as exc:
                        if overall_deadline is not None and _is_sqlite_interrupted(exc):
                            estimated = True
                        else:
                            raise
                if backfill["vault_snapshot_ready"] and "vault_audit" in tables:
                    try:
                        for _row_id, delivery_raw in _iter_vault_audit_candidates(
                            conn, deadline=overall_deadline
                        ):
                            if overall_deadline is not None and time.monotonic() >= overall_deadline:
                                estimated = True
                                break
                            extracted = _extract_inline_vault_snapshot(delivery_raw)
                            if extracted is not None:
                                vault_rows += 1
                                vault_bytes += extracted[2]
                    except (OperationalError, sqlite3.OperationalError) as exc:
                        if overall_deadline is not None and _is_sqlite_interrupted(exc):
                            estimated = True
                        else:
                            raise
        finally:
            if has_progress_handler:
                raw_conn.set_progress_handler(None, 0)

    total_rows = thinking_rows + cache_rows + skill_rows + vault_rows
    total_bytes = thinking_bytes + cache_bytes + skill_bytes + vault_bytes
    return {
        "inactive_background_days": days,
        "cutoff": cutoff_text,
        "compatibility_epoch": backfill["epoch"],
        "compact_backfill_eligible": backfill["eligible"],
        "compact_backfill_skip_reason": backfill["skip_reason"],
        **stats,
        "orphan_legacy_indexes": orphans,
        "legacy_indexes_bytes": legacy_indexes_bytes,
        "running_agents_count": running_agents_count,
        "estimated": estimated,
        "categories": {
            "thinking_signatures": {
                "eligible_sessions": thinking_sessions_with_hits,
                "eligible_rows": thinking_rows,
                "reclaimable_bytes": thinking_bytes,
            },
            "cache_baselines": {
                "eligible_rows": cache_rows,
                "reclaimable_bytes": cache_bytes,
            },
            "skill_catalogs": {
                "eligible_rows": skill_rows,
                "reclaimable_bytes": skill_bytes,
            },
            "vault_audit_snapshots": {
                "eligible_rows": vault_rows,
                "reclaimable_bytes": vault_bytes,
                "skipped_reason": None if backfill["vault_snapshot_ready"] else backfill["vault_snapshot_skip_reason"],
            },
        },
        "total_eligible_rows": total_rows,
        "total_reclaimable_bytes": total_bytes,
        "last_run": last_run,
    }


def build_storage_status_snapshot(
    engine: Engine,
    db_path: Path,
    *,
    inactive_background_days: int = DEFAULT_INACTIVE_BACKGROUND_DAYS,
    now: Optional[datetime] = None,
    max_seconds: Optional[float] = STATUS_SCAN_MAX_SECONDS,
    fast_only: bool = False,
    disk_usage: Optional[Callable[[str], Any]] = None,
    auto_slim_enabled: bool = True,
) -> dict[str, Any]:
    """Build the storage slimming status snapshot consumed by ``GET /api/storage/slim``.

    When ``fast_only=True``, reads only O(1) SQLite PRAGMAs, orphan-index metadata,
    ``state_meta`` last-run info, and O(active) ``session_turns`` counts without
    touching ``messages`` or ``agent_events`` overflow pages.
    """
    if fast_only:
        with engine.connect() as conn:
            tables = _existing_tables(conn)
            indexes = _existing_indexes(conn)
            stats = _pragma_storage_stats(conn)
            orphans = _orphan_legacy_indexes_present(conn)
            last_run = get_last_run(conn)
            running_agents_count = count_running_agents(conn, tables=tables, indexes=indexes)
            legacy_indexes_bytes = _estimate_legacy_indexes_bytes(
                conn, tables, orphans, int(stats.get("page_size") or 4096)
            )
        thinking_bytes = 0
        thinking_rows = 0
        backfill_bytes = 0
        backfill_rows = 0
    else:
        plan = plan_slim(
            engine,
            inactive_background_days=inactive_background_days,
            now=now,
            max_seconds=max_seconds,
        )
        stats = {
            "database_bytes": int(plan.get("database_bytes") or 0),
            "reclaimable_freelist_bytes": int(plan.get("reclaimable_freelist_bytes") or 0),
            "freelist_count": int(plan.get("freelist_count") or 0),
            "auto_vacuum_mode": str(plan.get("auto_vacuum_mode") or "NONE"),
        }
        orphans = list(plan.get("orphan_legacy_indexes") or [])
        last_run = plan.get("last_run")
        running_agents_count = int(plan.get("running_agents_count") or 0)
        legacy_indexes_bytes = int(plan.get("legacy_indexes_bytes") or 0)
        categories = plan.get("categories") or {}
        thinking = categories.get("thinking_signatures") or {}
        cache = categories.get("cache_baselines") or {}
        skills = categories.get("skill_catalogs") or {}
        vault = categories.get("vault_audit_snapshots") or {}
        thinking_bytes = int(thinking.get("reclaimable_bytes") or 0)
        thinking_rows = int(thinking.get("eligible_rows") or 0)
        backfill_bytes = (
            int(cache.get("reclaimable_bytes") or 0)
            + int(skills.get("reclaimable_bytes") or 0)
            + int(vault.get("reclaimable_bytes") or 0)
        )
        backfill_rows = (
            int(cache.get("eligible_rows") or 0)
            + int(skills.get("eligible_rows") or 0)
            + int(vault.get("eligible_rows") or 0)
        )

    try:
        file_bytes = db_path.stat().st_size if db_path.exists() else 0
    except OSError:
        file_bytes = 0
    db_bytes = max(file_bytes, int(stats.get("database_bytes") or 0))
    preflight = compact_disk_space_preflight(
        db_path,
        database_bytes=db_bytes,
        disk_usage=disk_usage,
    )
    freelist_bytes = int(stats.get("reclaimable_freelist_bytes") or 0)
    freelist_count = int(stats.get("freelist_count") or 0)
    auto_vacuum = str(stats.get("auto_vacuum_mode") or "NONE")

    # Clamp estimated non-freelist bytes so strided sampling or sparse rowid spans
    # can never report reclaimable_bytes > db_bytes.
    if db_bytes > 0:
        freelist_bytes = min(freelist_bytes, db_bytes)
        non_freelist_cap = max(0, db_bytes - freelist_bytes)
        non_freelist_total = thinking_bytes + backfill_bytes + legacy_indexes_bytes
        if non_freelist_total > non_freelist_cap and non_freelist_total > 0:
            ratio = non_freelist_cap / non_freelist_total
            thinking_bytes = int(thinking_bytes * ratio)
            backfill_bytes = int(backfill_bytes * ratio)
            legacy_indexes_bytes = int(legacy_indexes_bytes * ratio)
    else:
        freelist_bytes = 0
        thinking_bytes = 0
        backfill_bytes = 0
        legacy_indexes_bytes = 0

    raw_breakdown = [
        {"id": "thinking_signatures", "bytes": thinking_bytes, "count": thinking_rows},
        {"id": "compact_backfill", "bytes": backfill_bytes, "count": backfill_rows},
        {"id": "legacy_indexes", "bytes": legacy_indexes_bytes, "count": len(orphans)},
        {"id": "freelist_pages", "bytes": freelist_bytes, "count": freelist_count},
    ]
    breakdown = sorted(
        (entry for entry in raw_breakdown if entry["bytes"] > 0 or entry["count"] > 0),
        key=lambda entry: (-entry["bytes"], entry["id"]),
    )

    reclaimable_bytes = min(
        db_bytes,
        thinking_bytes + backfill_bytes + legacy_indexes_bytes + freelist_bytes,
    )
    estimated_after_bytes = max(0, db_bytes - reclaimable_bytes)
    active_percent = (
        max(0, min(100, round((estimated_after_bytes / db_bytes) * 100)))
        if db_bytes > 0
        else 100
    )

    last_run_at: Optional[str] = None
    last_freed_bytes: Optional[int] = None
    last_status: Optional[str] = None
    if isinstance(last_run, dict):
        raw_finished = last_run.get("finished_at")
        if isinstance(raw_finished, str) and raw_finished:
            last_run_at = raw_finished
        raw_saved = last_run.get("saved_bytes")
        if isinstance(raw_saved, int) and not isinstance(raw_saved, bool):
            last_freed_bytes = raw_saved
        raw_status = last_run.get("status")
        if isinstance(raw_status, str) and raw_status:
            last_status = raw_status
        elif last_run_at is not None:
            last_status = "ok"

    return {
        "db_bytes": db_bytes,
        "wal_bytes": int(preflight["wal_bytes"]),
        "freelist_bytes": freelist_bytes,
        "auto_vacuum": auto_vacuum,
        "reclaimable_bytes": reclaimable_bytes,
        "estimated_after_bytes": estimated_after_bytes,
        "active_percent": active_percent,
        "disk_free_bytes": preflight["disk_free_bytes"],
        "disk_required_bytes": int(preflight["disk_required_bytes"]),
        "disk_sufficient": bool(preflight["disk_sufficient"]),
        "disk_shortfall_bytes": int(preflight["disk_shortfall_bytes"]),
        "running_agents_count": running_agents_count,
        "breakdown": breakdown,
        "orphan_legacy_indexes": orphans,
        "auto_slim": {
            "enabled": bool(auto_slim_enabled),
            "last_run_at": last_run_at,
            "last_freed_bytes": last_freed_bytes,
            "last_status": last_status,
        },
    }


def _rowid_bounds(conn: Connection, table_name: str) -> tuple[int, int]:
    """O(1) B-tree boundary seeks for ``rowid`` window pagination."""
    assert table_name in {"agent_sessions", "agent_runs", "run_definitions", "messages", "vault_audit"}
    min_rid = int(conn.exec_driver_sql(f"SELECT COALESCE(MIN(rowid), 0) FROM {table_name}").scalar() or 0)
    max_rid = int(conn.exec_driver_sql(f"SELECT COALESCE(MAX(rowid), 0) FROM {table_name}").scalar() or 0)
    return min_rid, max_rid


def _iter_thinking_candidates_readonly(
    conn: Connection,
    rule: _SessionThinkingRule,
    *,
    deadline: Optional[float] = None,
):
    """Yield ``(id, content_json)`` for one session via indexed keyset pagination."""
    last_created = ""
    last_id = ""
    last_seq = -1
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            break
        chunk, last_created, last_id, last_seq, done = _fetch_thinking_chunk(
            conn,
            rule,
            last_created=last_created,
            last_id=last_id,
            last_seq=last_seq,
        )
        yield from chunk
        if done:
            break


def _scan_cache_baseline_candidates(
    conn: Connection,
    *,
    deadline: Optional[float] = None,
) -> tuple[int, int, bool]:
    """Scan ``messages`` for Pass B1 cache baselines in bounded ``rowid`` windows.

    Returns ``(rows_count, reclaimable_bytes, estimated)``. When ``deadline`` is
    set on a large table, visits windows in strided round-robin order and scales
    proportionally if the time budget expires before all windows finish.
    """
    min_rid, max_rid = _rowid_bounds(conn, "messages")
    if max_rid <= 0:
        return 0, 0, False
    windows: list[tuple[int, int]] = []
    lo = max(min_rid - 1, 0)
    while lo < max_rid:
        hi = min(lo + ROWID_WINDOW, max_rid)
        windows.append((lo, hi))
        lo = hi
    if not windows:
        return 0, 0, False
    ordered_windows = _strided_order(windows) if deadline is not None else windows
    cache_rows = 0
    cache_bytes = 0
    scanned_windows = 0.0
    truncated = False
    for w_lo, w_hi in ordered_windows:
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break
        try:
            rows = conn.execute(text(_PASS_B1_CACHE_ROWID_SQL), {"lo": w_lo, "hi": w_hi}).all()
        except (OperationalError, sqlite3.OperationalError) as exc:
            if deadline is not None and _is_sqlite_interrupted(exc):
                truncated = True
                break
            raise
        row_count = len(rows)
        for row_idx, (_rowid, _row_id, _session_id, _created_at, content_json) in enumerate(rows):
            if deadline is not None and time.monotonic() >= deadline:
                truncated = True
                if row_count > 0:
                    scanned_windows += row_idx / row_count
                break
            stripped = _strip_cache_baselines_from_json(str(content_json))
            if stripped is not None:
                cache_rows += 1
                cache_bytes += stripped[2]
        else:
            scanned_windows += 1.0
        if truncated:
            break
    if truncated and scanned_windows > 0.0 and scanned_windows < len(ordered_windows):
        scale = len(ordered_windows) / scanned_windows
        return round(cache_rows * scale), round(cache_bytes * scale), True
    return cache_rows, cache_bytes, truncated


def _iter_cache_baseline_candidates(conn: Connection):
    """Yield ``(id, session_id, content_json)`` in bounded ``rowid`` windows."""
    min_rid, max_rid = _rowid_bounds(conn, "messages")
    if max_rid <= 0:
        return
    lo = max(min_rid - 1, 0)
    while lo < max_rid:
        hi = min(lo + ROWID_WINDOW, max_rid)
        rows = conn.execute(text(_PASS_B1_CACHE_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        for _rowid, row_id, session_id, _created_at, content_json in rows:
            yield str(row_id), (str(session_id) if session_id is not None else None), str(content_json)
        lo = hi


def _iter_skill_catalog_candidates(conn: Connection, *, deadline: Optional[float] = None):
    """Yield ``(id, content_json)`` using ``ix_agent_events_skill_created_id``."""
    last_created = ""
    last_id = ""
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            break
        rows = conn.execute(
            text(_PASS_B2_SKILL_CATALOG_SQL),
            {"last_created": last_created, "last_id": last_id, "limit": SCAN_ROWS},
        ).all()
        if not rows:
            break
        for row_id, _created, content_json in rows:
            yield str(row_id), str(content_json)
        last_id, last_created = str(rows[-1][0]), str(rows[-1][1])
        if len(rows) < SCAN_ROWS:
            break


def _iter_vault_audit_candidates(conn: Connection, *, deadline: Optional[float] = None):
    """Yield ``(id, delivery)`` for inline ``proxied`` audit rows in bounded ``rowid`` windows."""
    min_rid, max_rid = _rowid_bounds(conn, "vault_audit")
    if max_rid <= 0:
        return
    lo = max(min_rid - 1, 0)
    while lo < max_rid:
        if deadline is not None and time.monotonic() >= deadline:
            break
        hi = min(lo + ROWID_WINDOW, max_rid)
        rows = conn.execute(text(_PASS_B3_VAULT_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        for _rowid, row_id, _ts, delivery_raw in rows:
            yield str(row_id), str(delivery_raw)
        lo = hi


# --- Write execution helpers --------------------------------------------------


_PENDING_DELIVERIES = tuple(k for k, v in DELIVERY_STATE_MATRIX.items() if v.ordering != "terminal")


def _rewrite_budget(conn: Connection, now: datetime, limit: int) -> tuple[str, int]:
    day = now.astimezone(timezone.utc).date().isoformat()
    raw = conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == SLIM_DAILY_BUDGET_KEY)).scalar_one_or_none()
    if raw is None:
        return day, 0
    try:
        budget = json.loads(raw)
    except (ValueError, TypeError):
        return day, limit
    if not isinstance(budget, dict):
        return day, limit
    if budget.get("day") != day:
        return day, 0
    used = budget.get("bytes")
    if type(used) is not int or used < 0 or budget.get("exhausted"):
        return day, limit
    return day, used


class _SlimDeferred(Exception):
    """Yield the scheduled slice, rolling back any in-progress transaction."""


@dataclass
class _RunState:
    batch_rows: int
    max_batches: Optional[int]
    token: str
    cancel_event: Optional[threading.Event]
    max_scan_chunks: Optional[int] = None
    deadline_monotonic: Optional[float] = None
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None
    batches: int = 0
    scan_chunks: int = 0
    freed_bytes: int = 0
    current_stage: str = "initializing"
    last_lease_renew: float = field(default_factory=time.monotonic)
    cancelled: bool = False
    lease_lost: bool = False
    budget_reached: bool = False
    scheduled: bool = False
    is_idle: Optional[Callable[[], bool]] = None
    should_stop: Optional[Callable[[], bool]] = None
    active_session_ids: Callable[[], Collection[str]] = tuple
    on_battery: bool = False
    busy: bool = False
    started: float = 0.0
    now: Optional[datetime] = None
    daily_limit: int = DAILY_REWRITE_LIMIT_BYTES
    daily_used: int = 0
    day: str = ""
    changed_sessions: set[str] = field(default_factory=set)
    epoch_sessions: set[str] = field(default_factory=set)
    scanned_payloads: dict[str, str] = field(default_factory=dict)
    exhausted: bool = False
    partial_batch: bool = False
    modified_rows: int = 0
    cursor: dict[str, Any] = field(default_factory=dict)
    next_position: dict[str, Any] = field(default_factory=dict)
    batch_sessions: set[str] = field(default_factory=set)
    sentinels: dict[str, tuple[int, str]] = field(default_factory=dict)
    tables: set[str] = field(default_factory=set)
    indexes: set[str] = field(default_factory=set)

    @property
    def rowid_window(self) -> int:
        return min(ROWID_WINDOW, 512) if self.scheduled else ROWID_WINDOW

    @property
    def lease_seconds(self) -> int:
        # A competing writer can also prevent the no-wait lease DELETE. Never
        # strand the normal hour-long lease when that happens on a short slice.
        return SCHEDULED_RETRY_SECONDS if self.scheduled else LEASE_TTL_SECONDS

    def interrupted(self) -> bool:
        if (
            (self.cancel_event is not None and self.cancel_event.is_set())
            or (self.should_stop is not None and self.should_stop())
            or (self.on_battery and self.is_idle is not None and not self.is_idle())
        ):
            self.cancelled = True
        return self.cancelled

    def check_idle(self) -> None:
        if self.scheduled and self.interrupted():
            raise _SlimDeferred("cancelled")

    @contextmanager
    def connection(self, engine: Engine, *, write: bool = False, cleanup: bool = False):
        """Never inherit the foreground busy wait, or leak this policy to the pool."""
        if not cleanup:
            self.check_idle()
        with engine.connect() as conn:
            # Install the handler *inside* the transaction so the finally below
            # disarms it before SQLite runs COMMIT or ROLLBACK, even on Stop.
            with (
                _capped_busy_timeout(conn, 0) if self.scheduled else nullcontext(),
                conn.begin() if write else nullcontext(),
            ):
                if not self.scheduled or cleanup:
                    yield conn
                    return
                raw = conn.connection.driver_connection
                raw.set_progress_handler(self.interrupted, _PROGRESS_HANDLER_VM_STEPS)
                try:
                    self.check_idle()
                    yield conn
                finally:
                    raw.set_progress_handler(None, 0)

    def pace(self, conn: Connection) -> None:
        """Downshift once, including when a Turn starts during the slice."""
        if self.busy:
            return
        if not (
            (self.is_idle is not None and not self.is_idle()) or self.active_session_ids()
            or _open_turn_session_ids(conn, self.tables, indexes=self.indexes)
            or ("ix_agent_sessions_agent_status" in self.indexes and conn.exec_driver_sql(
                "SELECT 1 FROM agent_sessions WHERE agent_status='running' LIMIT 1"
            ).first())
        ):
            return
        if self.on_battery:
            raise _SlimDeferred("busy")
        self.busy = True
        self.batch_rows = min(self.batch_rows, SCHEDULED_BUSY_BATCH_ROWS)
        self.max_batches = min(self.max_batches or SCHEDULED_BUSY_MAX_BATCHES, SCHEDULED_BUSY_MAX_BATCHES)
        deadline = self.started + SCHEDULED_BUSY_MAX_SECONDS
        self.deadline_monotonic = min(self.deadline_monotonic or deadline, deadline)

    def observe_appends(self, conn: Connection, *, initial: bool = False) -> None:
        """Witness new writes even after admission settles or a carry is backdated.

        Sample heads before discovery, then drain only their short tails under
        the writer. Losing a sentinel makes rowid reuse possible: retry rather
        than trusting the gap. Never walk a Session's message/Delivery history.
        """
        for table in (
            "messages", "message_deliveries", "session_turns", "agent_events", "agent_sessions", "context_message_epochs",
        ):
            if table not in self.tables:
                continue
            key = "message_id" if table == "context_message_epochs" else "id"
            head = conn.exec_driver_sql(f"SELECT rowid,{key} FROM {table} ORDER BY rowid DESC LIMIT 1").first()
            top = (int(head[0]), str(head[1])) if head else (0, "")
            previous = self.sentinels.get(table)
            self.sentinels[table] = top
            if initial or previous == top:
                continue
            assert previous is not None
            lo, sentinel = previous
            if lo and conn.exec_driver_sql(f"SELECT {key} FROM {table} WHERE rowid=?", (lo,)).scalar() != sentinel:
                raise _SlimDeferred("busy")
            if top[0] - lo > 512:
                raise _SlimDeferred("busy")
            if table == "agent_sessions":
                # All new descendants veto this slice, even a child that has
                # already compacted. Existing Pass A fork caps still apply.
                from storage.agent_transcript import TranscriptError, _ancestry

                children = conn.execute(text(_FORK_SESSIONS_ROWID_SQL), {"lo": lo, "hi": top[0]})
                for child in children.mappings():
                    source = _extract_raw_fork_source_id(child["metadata_json"])
                    if source:
                        self.changed_sessions.add(source)
                    try:
                        chain = _ancestry(conn, child["id"])
                        self.changed_sessions.update(sid for sid, _ in chain[1:])
                    except (TranscriptError, ValueError, TypeError):
                        pass  # The raw parent is already protected.
            elif table == "context_message_epochs":
                rows = conn.exec_driver_sql(
                    "SELECT m.session_id FROM context_message_epochs e CROSS JOIN messages m ON m.id=e.message_id "
                    "WHERE e.rowid>?", (lo,),
                )
                self.epoch_sessions.update(rows.scalars())
            else:
                rows = conn.exec_driver_sql(f"SELECT session_id FROM {table} WHERE rowid>?", (lo,))
                self.changed_sessions.update(sid for sid in rows.scalars() if sid)

    def has_restore_context(self, conn: Connection, sid: str) -> bool:
        # context_versions is content-addressed; points and roots are its
        # only Session owners. A frozen fork also protects its source.
        return bool(
            ("restore_points" in self.tables and conn.exec_driver_sql(
                "SELECT 1 FROM restore_points WHERE session_id=? LIMIT 1", (sid,),
            ).first())
            or ("context_roots" in self.tables and conn.exec_driver_sql(
                "SELECT 1 FROM context_roots WHERE session_id=? OR source_id=? LIMIT 1", (sid, sid),
            ).first())
        )

    def protected_sessions(
        self, conn: Connection, rows: Collection[Any], *, message_ids: Collection[str] = (),
    ) -> tuple[set[str], bool]:
        """Return (vetoed Sessions, any transient veto) under the write reservation.

        A durable context owner wins even if also busy: retrying that range
        every sweep would pin the backfill behind the first restore point.
        """
        if not self.scheduled:
            return set(), False
        self.observe_appends(conn)
        sids = {row.session_id for row in rows if row.session_id}
        # A foreground write can also replace a candidate in place. Veto
        # the entire Session before the first mutation, not just that row.
        self.changed_sessions.update(
            row.session_id for row in rows if row.content_json != self.scanned_payloads.get(row.id)
        )
        self.scanned_payloads.clear()
        durable = sids.intersection(self.epoch_sessions)
        durable.update(sid for sid in sids if self.has_restore_context(conn, sid))
        if message_ids and "context_message_epochs" in self.tables:
            epochs = conn.exec_driver_sql(
                "SELECT m.session_id FROM context_message_epochs e JOIN messages m ON m.id=e.message_id "
                "WHERE e.message_id IN (" + ",".join("?" * len(message_ids)) + ")", tuple(message_ids),
            )
            durable.update(epochs.scalars())
        candidates = sids - durable
        transient = candidates.intersection(self.changed_sessions)
        transient.update(candidates.intersection(self.active_session_ids()))
        transient.update(_open_turn_session_ids(conn, self.tables, session_ids=candidates, indexes=self.indexes))
        for sid in candidates - transient:
            if conn.exec_driver_sql("SELECT agent_status FROM agent_sessions WHERE id=?", (sid,)).scalar() in (
                None, "running",
            ):
                transient.add(sid)
            elif "message_deliveries" in self.tables and conn.exec_driver_sql(
                "SELECT 1 FROM message_deliveries WHERE session_id=? AND state IN ("
                + ",".join("?" * len(_PENDING_DELIVERIES)) + ") LIMIT 1", (sid, *_PENDING_DELIVERIES),
            ).first():
                transient.add(sid)
            elif (
                "ix_messages_vibey_recovery_input" in self.indexes
                and {"message_deliveries", "session_turns"} <= self.tables
                and conn.scalar(_PENDING_VIBEY_INPUT, {"sid": sid})
            ):
                # Only an accepted Vibey input can outlive its Turn here.
                # Native backends normally leave context_seq NULL forever.
                transient.add(sid)
        return durable | transient, bool(transient)

    def allow_rewrite(self, raw: str, modified: int, sid: str = "") -> bool:
        if not self.scheduled:
            return True
        self.check_idle()
        # The prepared page can be larger than the new busy-mode cap. Don't
        # advance past its tail; replaying the page is idempotent.
        if modified >= self.batch_rows:
            self.partial_batch = True
            return False
        size = _utf8_len(raw)
        if self.daily_used + size > self.daily_limit:
            self.exhausted = self.partial_batch = True
            return False
        self.daily_used += size
        if sid:
            self.batch_sessions.add(sid)
        return True

    def checkpoint(self, conn: Connection, modified: int, saved: int) -> None:
        """Commit cursor, unreported sweep totals and byte charge WITH the data.

        A foreground writer may prevent even the final marker/lease DELETE.
        Don't publish a completion marker until the slice finishes normally.
        """
        if not self.scheduled:
            return
        now = self.now or _utc_now()
        if now.astimezone(timezone.utc).date().isoformat() != self.day:
            raise _SlimDeferred("busy")  # Retry the whole batch on the new UTC ledger.
        budget = {"day": self.day, "bytes": self.daily_used}
        if self.exhausted:
            budget["exhausted"] = True  # The next whole payload did not fit.
        _write_meta(conn, SLIM_DAILY_BUDGET_KEY, budget, now=now)
        if not self.partial_batch:
            if self.cursor["phase"] == "pass_a":
                self.cursor["pass_a"].update(self.next_position)
            else:
                self.cursor.update(self.next_position)
        self.cursor["pending_rows"] += modified
        self.cursor["pending_saved"] += saved
        # Fork/discovery caches and skipped-Session lists grow with history.
        # Don't serialize them under every batch reservation. The final marker
        # publishes the full cursor. If interrupted, rebuild the witness outside
        # the writer and leave clean-watermark skipping disabled for that sweep.
        pa = self.cursor["pass_a"]
        position = {k: pa[k] for k in (
            "last_session_id", "msg_session_id", "msg_strip_all", "msg_last_created", "msg_last_id", "msg_last_seq",
        )}
        _write_meta(conn, SLIM_CURSOR_KEY, {**self.cursor, "pass_a": position}, now=now)

    def committed(self, modified: int, saved: int) -> None:
        self.batches += 1
        self.modified_rows += modified
        self.freed_bytes += saved
        self.emit_progress()
        if self.scheduled and (self.partial_batch or self.daily_used >= self.daily_limit):
            self.exhausted |= self.daily_used >= self.daily_limit
            raise _SlimDeferred("daily_limit" if self.exhausted else "busy")

    @contextmanager
    def transaction(self, engine: Engine, *, batch: bool = False, cleanup: bool = False):
        if self.scheduled and batch and self.batches:
            time.sleep(_SCHEDULED_YIELD_SECONDS)  # worker only, no connection held
        with self.connection(engine, write=True, cleanup=cleanup) as conn:
            if batch or (self.scheduled and not cleanup):
                reserve_write_lock(conn)
            if self.scheduled and not cleanup:
                started = time.monotonic()
                if batch:
                    if (_read_meta(conn, SLIM_LEASE_KEY) or {}).get("token") != self.token:
                        raise _SlimDeferred("lease_lost")
                    self.pace(conn)
                    if self.max_batches is not None and self.batches >= self.max_batches:
                        raise _SlimDeferred("busy")
                    self.batch_sessions.clear()
                    self.day, self.daily_used = _rewrite_budget(conn, self.now or _utc_now(), self.daily_limit)
                    if self.daily_used >= self.daily_limit:
                        raise _SlimDeferred("daily_limit")
                elif self.on_battery and self.tables:
                    self.pace(conn)
                self.check_idle()
            yield conn
            if self.scheduled and not cleanup:
                self.check_idle()
                if batch:
                    # In-memory admission can race even a reserved SQLite writer.
                    if self.batch_sessions.intersection(self.active_session_ids()):
                        raise _SlimDeferred("busy")
                    target = _SCHEDULED_BUSY_WRITE_TARGET_SECONDS if self.busy else _SCHEDULED_WRITE_TARGET_SECONDS
                    if time.monotonic() - started >= target:
                        self.batch_rows = max(1, self.batch_rows // 2)

    def renew(self, conn: Connection) -> bool:
        return renew_lease(conn, self.token, now=self.now if self.scheduled else None, ttl_seconds=self.lease_seconds)

    def emit_progress(
        self,
        stage: Optional[str] = None,
        *,
        percent_override: Optional[int] = None,
    ) -> None:
        if stage is not None:
            self.current_stage = stage
        if self.on_progress is None:
            return
        batches_total = int(self.max_batches or 0)
        if percent_override is not None:
            percent = max(0, min(100, int(percent_override)))
        elif batches_total > 0:
            percent = max(0, min(99, round((self.batches / batches_total) * 100)))
        else:
            stage_defaults = {
                "initializing": 0,
                "thinking_signatures": 25,
                "cache_baselines": 55,
                "skill_catalogs": 70,
                "vault_audit_snapshots": 80,
                "incremental_vacuum": 90,
                "compacting": 90,
                "completed": 100,
            }
            percent = stage_defaults.get(self.current_stage, 0)
        snapshot = {
            "stage": self.current_stage,
            "batches_done": self.batches,
            "batches_total": batches_total,
            "freed_bytes": self.freed_bytes,
            "percent": percent,
        }
        try:
            self.on_progress(snapshot)
        except Exception:
            logger.debug("Ignoring storage slimming progress callback error", exc_info=True)

    def stop_requested(self, *, check_deadline: bool = True) -> bool:
        if self.budget_reached or self.write_stop_requested(check_deadline=check_deadline):
            return True
        if self.max_scan_chunks is not None and self.scan_chunks >= self.max_scan_chunks:
            self.budget_reached = True
            return True
        return False

    def write_stop_requested(self, *, check_deadline: bool = True) -> bool:
        """Allow draining a chunk at the scan limit, never past cancellation
        or the batch cap. Pass A may defer the soft deadline until its first
        cursor advance when rebuilding the fork witness is itself expensive.
        """
        if self.lease_lost or self.cancelled:
            return True
        if self.interrupted():
            return True
        if self.max_batches is not None and self.batches >= self.max_batches:
            self.budget_reached = True
            return True
        if check_deadline and self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
            self.budget_reached = True
            return True
        return False


def _maybe_renew_lease_during_scan(engine: Engine, state: _RunState) -> bool:
    """Renew lease every ``LEASE_HEARTBEAT_SECONDS`` during read-only scans.

    Mirrors ``storage/agent_events_retention.py`` so long zero-hit scans or
    process pauses never silently lose lease ownership before writing markers.
    """
    if time.monotonic() - state.last_lease_renew < LEASE_HEARTBEAT_SECONDS:
        return True
    with state.transaction(engine) as conn:
        ownership = state.renew(conn)
    state.last_lease_renew = time.monotonic()
    if not ownership:
        state.lease_lost = True
    return ownership


def _flush_thinking_batch(
    engine: Engine,
    batch: list[tuple[str, str, bool, Optional[int]]],
    state: _RunState,
    *,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
    fork_watch: _ForkWatchState,
    skipped_open_sids: Optional[set[str]] = None,
) -> tuple[int, int, bool]:
    """Re-verify eligibility under the write lock and strip thinking signatures.

    Returns ``(modified_rows, saved_bytes, witness_invalidated)``. When the
    max-rowid sentinel row was deleted (making rowid reuse possible), the batch
    makes zero mutations and returns ``witness_invalidated=True`` so the caller
    can refresh ``_ForkWatchState`` outside SQLite's write lock.
    """
    if not batch:
        return 0, 0, False
    ids = [item[0] for item in batch]
    rules_by_id = {item[0]: (item[1], item[2], item[3]) for item in batch}
    batch_sids = {item[1] for item in batch}
    whole_sids = {item[1] for item in batch if item[2]}
    compacted_sids = {item[1] for item in batch if not item[2]}
    has_compaction_index = "ix_agent_events_session_type_context_seq" in indexes
    has_events_table = "agent_events" in tables
    watched_child_ids: set[str] = set()
    for sid_val in batch_sids:
        watched_child_ids.update(fork_watch.watched_children_by_ancestor.get(sid_val, ()))
    modified = 0
    saved_bytes = 0
    ownership = True
    witness_invalidated = False
    with state.transaction(engine, batch=True) as conn:
        # 0. Verify the highest-rowid sentinel row is intact (O(1) PK seek).
        # If it was deleted or replaced, rowid reuse is possible: bail out with
        # zero mutations and refresh the witness outside the write lock.
        if fork_watch.snapshot_max_rowid > 0:
            sentinel = conn.execute(
                text(_SESSION_SENTINEL_BY_ROWID_SQL),
                {"snapshot_max_rowid": fork_watch.snapshot_max_rowid},
            ).first()
            if (
                sentinel is None
                or str(sentinel[0]) != fork_watch.sentinel_id
                or str(sentinel[1]) != fork_watch.sentinel_created_at
            ):
                witness_invalidated = True
        if witness_invalidated:
            if not state.renew(conn):
                ownership = False
        else:
            # 1. Re-check open turns strictly for batch sessions via partial indexes.
            rows = conn.execute(
                select(messages.c.id, messages.c.session_id, messages.c.context_seq, messages.c.content_json).where(
                    messages.c.id.in_(ids)
                )
            ).all()
            if state.scheduled:
                open_sessions, _ = state.protected_sessions(conn, rows, message_ids=ids)
            else:
                open_sessions = _open_turn_session_ids(conn, tables, session_ids=batch_sids, indexes=indexes)
            running_sessions = set(open_sessions)
            still_whole_eligible: set[str] = set()
            sess_rows = conn.execute(
                select(
                    agent_sessions.c.id,
                    agent_sessions.c.status,
                    agent_sessions.c.visibility,
                    agent_sessions.c.agent_status,
                    agent_sessions.c.last_active_at,
                    agent_sessions.c.updated_at,
                ).where(agent_sessions.c.id.in_(batch_sids))
            ).mappings().all()
            for srow in sess_rows:
                sid_val = str(srow["id"])
                if sid_val in open_sessions or str(srow["agent_status"] or "") == "running":
                    running_sessions.add(sid_val)
                    continue
                if sid_val in whole_sids:
                    is_archived = str(srow["status"] or "") == "archived"
                    activity_dt = _parse_iso(srow["last_active_at"]) or _parse_iso(srow["updated_at"])
                    is_stale_bg = (
                        str(srow["visibility"] or "") == "background"
                        and activity_dt is not None
                        and activity_dt < cutoff
                    )
                    if is_archived or is_stale_bg:
                        still_whole_eligible.add(sid_val)
            if skipped_open_sids is not None and running_sessions:
                skipped_open_sids.update(running_sessions)

            # 2. Bounded live-fork revalidation (O(new sessions since snapshot) +
            # O(pre-existing fork children of batch_sids)); never scans agent_sessions.
            candidate_fork_rows = []
            new_sess_rows = conn.execute(
                text(_NEW_SESSIONS_SINCE_ROWID_SQL),
                {"snapshot_max_rowid": fork_watch.snapshot_max_rowid},
            ).mappings().all()
            for nrow in new_sess_rows:
                if "fork_source_session_id" in str(nrow["metadata_json"] or ""):
                    candidate_fork_rows.append(nrow)
            if watched_child_ids:
                seen_ids = {str(r["id"]) for r in candidate_fork_rows}
                remaining_watched = watched_child_ids - seen_ids
                if remaining_watched:
                    watched_rows = conn.execute(
                        select(
                            agent_sessions.c.id,
                            agent_sessions.c.status,
                            agent_sessions.c.visibility,
                            agent_sessions.c.agent_status,
                            agent_sessions.c.last_active_at,
                            agent_sessions.c.updated_at,
                            agent_sessions.c.metadata_json,
                        ).where(agent_sessions.c.id.in_(remaining_watched))
                    ).mappings().all()
                    candidate_fork_rows.extend(watched_rows)

            live_fork_children: list[tuple[str, str]] = []
            if candidate_fork_rows:
                fork_child_ids = {str(r["id"]) for r in candidate_fork_rows}
                fork_open = _open_turn_session_ids(conn, tables, session_ids=fork_child_ids, indexes=indexes)
                fork_open.update(state.active_session_ids())
                for frow in candidate_fork_rows:
                    fid = str(frow["id"])
                    f_open = fid in fork_open or str(frow["agent_status"] or "") == "running"
                    if str(frow["status"] or "") == "archived" and not f_open:
                        continue
                    f_act = _parse_iso(frow["last_active_at"]) or _parse_iso(frow["updated_at"])
                    f_stale_bg = (
                        str(frow["visibility"] or "") == "background"
                        and not f_open
                        and f_act is not None
                        and f_act < cutoff
                    )
                    if not f_stale_bg:
                        live_fork_children.append((fid, str(frow["metadata_json"] or "")))
            tx_ancestor_caps = (
                _protect_live_fork_ancestors(
                    conn,
                    live_fork_children=live_fork_children,
                    compaction_floors={},
                    has_compaction_index=has_compaction_index,
                    has_events_table=has_events_table,
                    target_ancestors=batch_sids,
                )
                if live_fork_children
                else {}
            )

            # 3. Re-verify clean compaction floor for compacted sessions in this batch.
            tx_compaction_floors: dict[str, Optional[int]] = {}
            for sid_val in compacted_sids:
                if sid_val in running_sessions:
                    tx_compaction_floors[sid_val] = None
                    continue
                tx_compaction_floors[sid_val] = (
                    _latest_clean_compaction_floor(conn, sid_val, has_compaction_index=has_compaction_index)
                    if has_events_table
                    else None
                )

            # A returned Session (including a frozen fork) may be archived or
            # stale. Its suffix is still the live continuation of a durable
            # root. Recheck under the writer, even for a pre-return slim plan.
            rooted = set()
            if not state.scheduled and "context_roots" in tables:
                rooted = {sid for sid in batch_sids if conn.exec_driver_sql(
                    "SELECT 1 FROM context_roots WHERE session_id=? OR source_id=? LIMIT 1", (sid, sid),
                ).first()}
            for row_id, sid, ctx_seq, content_json in rows:
                state.check_idle()
                expected_sid, strip_all, strip_before = rules_by_id[str(row_id)]
                if str(sid or "") != expected_sid or expected_sid in running_sessions or expected_sid in rooted:
                    continue
                cap = tx_ancestor_caps.get(expected_sid)
                if strip_all:
                    if expected_sid not in still_whole_eligible:
                        continue
                    if cap is not None:
                        if ctx_seq is None or int(ctx_seq) >= cap:
                            continue
                else:
                    fresh_floor = tx_compaction_floors.get(expected_sid)
                    if fresh_floor is None or strip_before is None:
                        continue
                    effective_floor = min(strip_before, fresh_floor)
                    if cap is not None:
                        effective_floor = min(effective_floor, cap)
                    if ctx_seq is None or int(ctx_seq) >= effective_floor:
                        continue
                stripped = _strip_thinking_signatures_from_json(str(content_json))
                if stripped is None:
                    continue
                new_json, delta = stripped
                if not state.allow_rewrite(content_json, modified, expected_sid):
                    break
                conn.execute(
                    messages.update().where(messages.c.id == row_id).values(content_json=new_json)
                )
                modified += 1
                saved_bytes += delta
            if state.scheduled and modified:
                # An admission on an inherited prefix can start after the fork
                # check above. Recheck those owners at the same commit edge.
                state.batch_sessions.update(watched_child_ids - {cid for cid, _ in live_fork_children})
            state.checkpoint(conn, modified, saved_bytes)
            if not state.renew(conn):
                ownership = False
            state.last_lease_renew = time.monotonic()
    if not witness_invalidated:
        state.committed(modified, saved_bytes)
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes, witness_invalidated


def _fetch_thinking_chunk(
    conn: Connection,
    rule: _SessionThinkingRule,
    *,
    last_created: str,
    last_id: str,
    last_seq: int,
    limit: int = SCAN_ROWS,
) -> tuple[list[tuple[str, str]], str, str, int, bool]:
    """Fetch one bounded chunk of thinking-signature candidates for ``rule``."""
    if rule.strip_all:
        rows = conn.execute(
            text(_PASS_A_STRIP_ALL_SQL),
            {
                "sid": rule.session_id,
                "last_created": last_created,
                "last_id": last_id,
                "limit": limit,
            },
        ).all()
        if not rows:
            return [], last_created, last_id, last_seq, True
        next_id, next_created = str(rows[-1][0]), str(rows[-1][1])
        items = [(str(row_id), str(content_json)) for row_id, _created, content_json in rows]
        return items, next_created, next_id, last_seq, len(rows) < limit

    assert rule.strip_before_seq is not None
    rows = conn.execute(
        text(_PASS_A_PRE_COMPACTION_SQL),
        {
            "sid": rule.session_id,
            "before_seq": rule.strip_before_seq,
            "last_seq": last_seq,
            "limit": limit,
        },
    ).all()
    if not rows:
        return [], last_created, last_id, last_seq, True
    next_seq = int(rows[-1][1])
    items = [(str(row_id), str(content_json)) for row_id, _seq, content_json in rows]
    return items, last_created, last_id, next_seq, len(rows) < limit


def _run_pass_a_thinking(
    engine: Engine,
    rules: list[_SessionThinkingRule],
    state: _RunState,
    *,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
    fork_watch: _ForkWatchState,
) -> dict[str, int]:
    modified_rows = 0
    saved_bytes = 0
    refreshes = 0
    current_rules = rules
    current_watch = fork_watch
    while not state.stop_requested():
        witness_invalidated = False
        pending: list[tuple[str, str, bool, Optional[int]]] = []
        for rule in current_rules:
            if state.stop_requested() or witness_invalidated:
                break
            last_created = ""
            last_id = ""
            last_seq = -1
            while not state.stop_requested() and not witness_invalidated:
                if not _maybe_renew_lease_during_scan(engine, state):
                    break
                with engine.connect() as read_conn:
                    chunk, last_created, last_id, last_seq, done = _fetch_thinking_chunk(
                        read_conn,
                        rule,
                        last_created=last_created,
                        last_id=last_id,
                        last_seq=last_seq,
                    )
                for row_id, content_json in chunk:
                    if state.stop_requested() or witness_invalidated:
                        break
                    if _strip_thinking_signatures_from_json(content_json) is None:
                        continue
                    pending.append((row_id, rule.session_id, rule.strip_all, rule.strip_before_seq))
                    if len(pending) >= state.batch_rows:
                        m, s, witness_invalidated = _flush_thinking_batch(
                            engine,
                            pending,
                            state,
                            cutoff=cutoff,
                            tables=tables,
                            indexes=indexes,
                            fork_watch=current_watch,
                        )
                        modified_rows += m
                        saved_bytes += s
                        pending = []
                        if state.stop_requested() or witness_invalidated:
                            break
                if done:
                    break
        if pending and not state.stop_requested() and not witness_invalidated:
            m, s, witness_invalidated = _flush_thinking_batch(
                engine,
                pending,
                state,
                cutoff=cutoff,
                tables=tables,
                indexes=indexes,
                fork_watch=current_watch,
            )
            modified_rows += m
            saved_bytes += s
        if not witness_invalidated or state.stop_requested():
            break
        refreshes += 1
        if refreshes > _MAX_FORK_WATCH_REFRESHES:
            break
        # Refresh rules and fork witness on an unlocked read snapshot.
        with engine.connect() as read_conn:
            current_rules, current_watch = _compute_thinking_session_rules(
                read_conn,
                cutoff=cutoff,
                tables=tables,
                indexes=indexes,
                cancel_event=state.cancel_event,
            )
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes}


def _flush_cache_baseline_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
    *,
    backfill_cutoff: Optional[datetime] = None,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with state.transaction(engine, batch=True) as conn:
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(
                    messages.c.id,
                    messages.c.session_id,
                    messages.c.created_at,
                    messages.c.content_json,
                ).where(messages.c.id.in_(ids))
            ).all()
            protected, retry = state.protected_sessions(conn, rows, message_ids=ids)
            if retry:
                state.cursor.setdefault("retry_b1", state.cursor["pass_b1_rowid"])
            for row_id, session_id, created_at, content_json in rows:
                state.check_idle()
                if session_id in protected or not _is_older_than_cutoff(created_at, backfill_cutoff):
                    continue
                stripped = _strip_cache_baselines_from_json(str(content_json))
                if stripped is None:
                    continue
                cache_record, new_json, delta = stripped
                if not state.allow_rewrite(content_json, modified, session_id):
                    break
                if session_id:
                    session_cache._upsert(conn, str(session_id), cache_record)
                conn.execute(
                    messages.update().where(messages.c.id == row_id).values(content_json=new_json)
                )
                modified += 1
                saved_bytes += delta
        state.checkpoint(conn, modified, saved_bytes)
        if not state.renew(conn):
            ownership = False
        state.last_lease_renew = time.monotonic()
    state.committed(modified, saved_bytes)
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b1_cache_baselines(
    engine: Engine,
    state: _RunState,
    *,
    start_rowid: int = 0,
    resumable: bool = False,
    backfill_cutoff: Optional[datetime] = None,
) -> dict[str, Any]:
    modified_rows = 0
    saved_bytes = 0
    with state.connection(engine) as read_conn:
        min_rid, max_rid = _rowid_bounds(read_conn, "messages")
    if max_rid <= 0:
        return {"modified_rows": 0, "saved_bytes": 0, "last_rowid": 0, "completed": True}
    lo = max(min_rid - 1, max(start_rowid, 0))
    if lo >= max_rid:
        return {"modified_rows": 0, "saved_bytes": 0, "last_rowid": max_rid, "completed": True}
    completed_rowid = lo
    reached_recent_cutoff = False
    pending: list[str] = []
    while lo < max_rid and not state.stop_requested():
        if not _maybe_renew_lease_during_scan(engine, state):
            break
        hi = min(lo + state.rowid_window, max_rid)
        with state.connection(engine) as read_conn:
            rows = read_conn.execute(text(_PASS_B1_CACHE_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        state.scan_chunks += 1
        window_finished = True
        for row_rowid, row_id, _sid, created_at, content_json in rows:
            if state.write_stop_requested():
                window_finished = False
                break
            if _strip_cache_baselines_from_json(str(content_json)) is None:
                continue
            if backfill_cutoff is not None:
                row_dt = _parse_iso(created_at)
                if row_dt is None:
                    continue
                if row_dt >= backfill_cutoff:
                    if resumable:
                        if pending:
                            if state.write_stop_requested():
                                window_finished = False
                            else:
                                m, s = _flush_cache_baseline_batch(
                                    engine, pending, state, backfill_cutoff=backfill_cutoff
                                )
                                modified_rows += m
                                saved_bytes += s
                                pending = []
                                if state.lease_lost or state.cancelled:
                                    window_finished = False
                        if window_finished:
                            completed_rowid = max(completed_rowid, int(row_rowid) - 1)
                            reached_recent_cutoff = True
                        break
                    continue
            pending.append(str(row_id))
            if resumable:
                state.scanned_payloads[str(row_id)] = content_json
                state.next_position = {"pass_b1_rowid": int(row_rowid)}
            if len(pending) >= state.batch_rows:
                m, s = _flush_cache_baseline_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if resumable:
                    completed_rowid = int(row_rowid)
                if state.write_stop_requested():
                    window_finished = False
                    break
        if reached_recent_cutoff:
            break
        if resumable and window_finished and pending:
            if state.write_stop_requested():
                window_finished = False
            else:
                m, s = _flush_cache_baseline_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.lease_lost or state.cancelled:
                    window_finished = False
        if window_finished:
            lo = hi
            completed_rowid = hi
        else:
            pending = []
            break
    if not resumable and pending and not state.write_stop_requested():
        m, s = _flush_cache_baseline_batch(
            engine, pending, state, backfill_cutoff=backfill_cutoff
        )
        modified_rows += m
        saved_bytes += s
    return {
        "modified_rows": modified_rows,
        "saved_bytes": saved_bytes,
        "last_rowid": completed_rowid,
        "completed": (
            (completed_rowid >= max_rid or reached_recent_cutoff)
            and not state.lease_lost
            and not state.cancelled
        ),
    }


def _flush_skill_catalog_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
    *,
    backfill_cutoff: Optional[datetime] = None,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with state.transaction(engine, batch=True) as conn:
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(
                    agent_events.c.id,
                    agent_events.c.session_id,
                    agent_events.c.event_type,
                    agent_events.c.visibility,
                    agent_events.c.created_at,
                    agent_events.c.content_json,
                ).where(agent_events.c.id.in_(ids))
            ).all()
            protected, retry = state.protected_sessions(conn, rows)
            if retry:
                state.cursor.setdefault("retry_b2", [state.cursor["pass_b2_created"], state.cursor["pass_b2_id"]])
            for row_id, sid, event_type, visibility, created_at, content_json in rows:
                state.check_idle()
                if sid in protected or event_type != "skill.catalog_result" or visibility != "trace":
                    continue
                if not _is_older_than_cutoff(created_at, backfill_cutoff):
                    continue
                prepared = _prepare_skill_catalog_compaction(str(content_json))
                if prepared is None:
                    continue
                digest, entries_json, new_json, delta = prepared
                if not state.allow_rewrite(content_json, modified, sid):
                    break
                conn.execute(
                    sqlite_insert(skill_catalogs)
                    .values(digest=digest, entries_json=entries_json)
                    .on_conflict_do_nothing(index_elements=["digest"])
                )
                stored = conn.execute(
                    select(skill_catalogs.c.entries_json).where(skill_catalogs.c.digest == digest)
                ).scalar_one()
                if stored != entries_json:
                    raise CatalogReferenceError("Skill catalog snapshot content conflict")
                conn.execute(
                    agent_events.update()
                    .where(agent_events.c.id == row_id)
                    .values(content_json=new_json)
                )
                modified += 1
                saved_bytes += delta
        state.checkpoint(conn, modified, saved_bytes)
        if not state.renew(conn):
            ownership = False
        state.last_lease_renew = time.monotonic()
    state.committed(modified, saved_bytes)
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b2_skill_catalogs(
    engine: Engine,
    state: _RunState,
    *,
    start_created: str = "",
    start_id: str = "",
    resumable: bool = False,
    backfill_cutoff: Optional[datetime] = None,
) -> dict[str, Any]:
    modified_rows = 0
    saved_bytes = 0
    last_created = start_created
    last_id = start_id
    cutoff_iso = _iso(backfill_cutoff) if backfill_cutoff is not None else None
    if cutoff_iso is not None and last_created >= cutoff_iso:
        return {
            "modified_rows": 0,
            "saved_bytes": 0,
            "last_created": last_created,
            "last_id": last_id,
            "completed": True,
        }
    completed = False
    pending: list[str] = []
    sql = _PASS_B2_SKILL_CATALOG_BOUNDED_SQL if cutoff_iso is not None else _PASS_B2_SKILL_CATALOG_SQL
    while not state.stop_requested():
        if not _maybe_renew_lease_during_scan(engine, state):
            break
        params: dict[str, Any] = {
            "last_created": last_created,
            "last_id": last_id,
            "limit": state.batch_rows if resumable else SCAN_ROWS,
        }
        if cutoff_iso is not None:
            params["cutoff"] = cutoff_iso
        with state.connection(engine) as read_conn:
            rows = read_conn.execute(text(sql), params).all()
        state.scan_chunks += 1
        if not rows:
            if resumable and cutoff_iso is not None and cutoff_iso > last_created:
                last_created = cutoff_iso
                last_id = ""
            completed = True
            break
        page_last_id, page_last_created = str(rows[-1][0]), str(rows[-1][1])
        page_finished = True
        reached_recent_cutoff = False
        safe_created = last_created
        safe_id = last_id
        for row_id, created_at, content_json in rows:
            if state.write_stop_requested():
                page_finished = False
                break
            row_id_str = str(row_id)
            created_str = str(created_at)
            if _prepare_skill_catalog_compaction(str(content_json)) is None:
                safe_created = created_str
                safe_id = row_id_str
                continue
            if backfill_cutoff is not None:
                row_dt = _parse_iso(created_str)
                if row_dt is None:
                    safe_created = created_str
                    safe_id = row_id_str
                    continue
                if row_dt >= backfill_cutoff:
                    if resumable:
                        if pending:
                            if state.write_stop_requested():
                                page_finished = False
                            else:
                                m, s = _flush_skill_catalog_batch(
                                    engine, pending, state, backfill_cutoff=backfill_cutoff
                                )
                                modified_rows += m
                                saved_bytes += s
                                pending = []
                                if state.lease_lost or state.cancelled:
                                    page_finished = False
                        if page_finished:
                            last_created = safe_created
                            last_id = safe_id
                            reached_recent_cutoff = True
                        break
                    continue
            pending.append(row_id_str)
            if resumable:
                state.scanned_payloads[row_id_str] = content_json
                state.next_position = {"pass_b2_created": created_str, "pass_b2_id": row_id_str}
            if len(pending) >= state.batch_rows:
                m, s = _flush_skill_catalog_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if resumable:
                    last_created, last_id = created_str, row_id_str
                if state.write_stop_requested():
                    page_finished = False
                    break
            safe_created = created_str
            safe_id = row_id_str
        if reached_recent_cutoff:
            completed = not state.lease_lost and not state.cancelled
            break
        if resumable and page_finished and pending:
            if state.write_stop_requested():
                page_finished = False
            else:
                m, s = _flush_skill_catalog_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.lease_lost or state.cancelled:
                    page_finished = False
        if page_finished:
            last_created = page_last_created
            last_id = page_last_id
            if len(rows) < params["limit"]:
                if resumable and cutoff_iso is not None and cutoff_iso > last_created:
                    last_created = cutoff_iso
                    last_id = ""
                completed = True
                break
        else:
            pending = []
            break
    if not resumable and pending and not state.write_stop_requested():
        m, s = _flush_skill_catalog_batch(
            engine, pending, state, backfill_cutoff=backfill_cutoff
        )
        modified_rows += m
        saved_bytes += s
    return {
        "modified_rows": modified_rows,
        "saved_bytes": saved_bytes,
        "last_created": last_created,
        "last_id": last_id,
        "completed": completed,
    }


def _flush_vault_audit_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
    *,
    backfill_cutoff: Optional[datetime] = None,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with state.transaction(engine, batch=True) as conn:
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(
                    vault_audit.c.id,
                    vault_audit.c.event,
                    vault_audit.c.ts,
                    vault_audit.c.delivery,
                ).where(vault_audit.c.id.in_(ids))
            ).all()
            for row_id, event_name, ts_raw, delivery_raw in rows:
                state.check_idle()
                if event_name != "proxied" or not delivery_raw:
                    continue
                if not _is_older_than_cutoff(ts_raw, backfill_cutoff):
                    continue
                extracted = _extract_inline_vault_snapshot(str(delivery_raw))
                if extracted is None:
                    continue
                # A proxied audit is an already-completed egress. requester
                # can attribute it to a Session, but owns no Turn/context.
                delivery_dict, snapshot_dict, _ = extracted
                if not state.allow_rewrite(delivery_raw, modified):
                    break
                ref_id = vault_snapshots.intern(conn, snapshot_dict)
                updated_delivery = dict(delivery_dict)
                updated_delivery[_AUDIT_ACCESS_SNAPSHOT_KEY] = {"ref": ref_id}
                new_delivery = _dump_compact_json(updated_delivery)
                conn.execute(
                    vault_audit.update()
                    .where(vault_audit.c.id == row_id)
                    .values(delivery=new_delivery)
                )
                modified += 1
                saved_bytes += max(_utf8_len(str(delivery_raw)) - _utf8_len(new_delivery), 0)
        state.checkpoint(conn, modified, saved_bytes)
        if not state.renew(conn):
            ownership = False
        state.last_lease_renew = time.monotonic()
    state.committed(modified, saved_bytes)
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b3_vault_audit(
    engine: Engine,
    state: _RunState,
    *,
    start_rowid: int = 0,
    resumable: bool = False,
    backfill_cutoff: Optional[datetime] = None,
) -> dict[str, Any]:
    modified_rows = 0
    saved_bytes = 0
    with state.connection(engine) as read_conn:
        min_rid, max_rid = _rowid_bounds(read_conn, "vault_audit")
    if max_rid <= 0:
        return {"modified_rows": 0, "saved_bytes": 0, "last_rowid": 0, "completed": True}
    lo = max(min_rid - 1, max(start_rowid, 0))
    if lo >= max_rid:
        return {"modified_rows": 0, "saved_bytes": 0, "last_rowid": max_rid, "completed": True}
    completed_rowid = lo
    reached_recent_cutoff = False
    pending: list[str] = []
    while lo < max_rid and not state.stop_requested():
        if not _maybe_renew_lease_during_scan(engine, state):
            break
        hi = min(lo + state.rowid_window, max_rid)
        with state.connection(engine) as read_conn:
            rows = read_conn.execute(text(_PASS_B3_VAULT_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        state.scan_chunks += 1
        window_finished = True
        for row_rowid, row_id, ts_raw, delivery_raw in rows:
            if state.write_stop_requested():
                window_finished = False
                break
            if _extract_inline_vault_snapshot(str(delivery_raw)) is None:
                continue
            if backfill_cutoff is not None:
                row_dt = _parse_iso(ts_raw)
                if row_dt is None:
                    continue
                if row_dt >= backfill_cutoff:
                    if resumable:
                        if pending:
                            if state.write_stop_requested():
                                window_finished = False
                            else:
                                m, s = _flush_vault_audit_batch(
                                    engine, pending, state, backfill_cutoff=backfill_cutoff
                                )
                                modified_rows += m
                                saved_bytes += s
                                pending = []
                                if state.lease_lost or state.cancelled:
                                    window_finished = False
                        if window_finished:
                            completed_rowid = max(completed_rowid, int(row_rowid) - 1)
                            reached_recent_cutoff = True
                        break
                    continue
            pending.append(str(row_id))
            if resumable:
                state.next_position = {"pass_b3_rowid": int(row_rowid)}
            if len(pending) >= state.batch_rows:
                m, s = _flush_vault_audit_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if resumable:
                    completed_rowid = int(row_rowid)
                if state.write_stop_requested():
                    window_finished = False
                    break
        if reached_recent_cutoff:
            break
        if resumable and window_finished and pending:
            if state.write_stop_requested():
                window_finished = False
            else:
                m, s = _flush_vault_audit_batch(
                    engine, pending, state, backfill_cutoff=backfill_cutoff
                )
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.lease_lost or state.cancelled:
                    window_finished = False
        if window_finished:
            lo = hi
            completed_rowid = hi
        else:
            pending = []
            break
    if not resumable and pending and not state.write_stop_requested():
        m, s = _flush_vault_audit_batch(
            engine, pending, state, backfill_cutoff=backfill_cutoff
        )
        modified_rows += m
        saved_bytes += s
    return {
        "modified_rows": modified_rows,
        "saved_bytes": saved_bytes,
        "last_rowid": completed_rowid,
        "completed": (
            (completed_rowid >= max_rid or reached_recent_cutoff)
            and not state.lease_lost
            and not state.cancelled
        ),
    }


# --- Pass C: offline compaction, orphan index cleanup, auto_vacuum upgrade ----


def _default_wal_checkpoint(engine: Engine) -> tuple:
    with engine.connect() as conn:
        return conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


def _wal_size(db_path: Path) -> int:
    wal = db_path.parent / f"{db_path.name}-wal"
    try:
        return wal.stat().st_size
    except OSError:
        return 0


def _offline_compact(
    engine: Engine,
    *,
    modified_rows: int,
    db_path: Optional[Path] = None,
    free_space_margin_bytes: int = VACUUM_FREE_SPACE_MARGIN_BYTES,
    wal_checkpoint: Optional[Callable[[Engine], tuple]] = None,
    disk_usage: Optional[Callable[[str], Any]] = None,
    lease_heartbeat: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Offline-only orphan index drop, ``auto_vacuum = INCREMENTAL``, and ``VACUUM``.

    Callers MUST hold ``vibe.runtime.offline_maintenance()`` through engine
    disposal.
    """
    if db_path is None:
        raw_db = engine.url.database or ""
        db_path = Path(raw_db) if raw_db and raw_db != ":memory:" else None

    with engine.connect() as conn:
        stats = _pragma_storage_stats(conn)
        orphans = _orphan_legacy_indexes_present(conn)

    needs_auto_vacuum_upgrade = stats["auto_vacuum"] == 0
    needs_vacuum = (
        needs_auto_vacuum_upgrade
        or bool(orphans)
        or stats["freelist_count"] > 0
        or modified_rows > 0
    )
    if not needs_vacuum:
        return {
            "status": "skipped",
            "reason": "nothing_to_compact",
            "dropped_indexes": [],
            **stats,
        }

    _checkpoint = wal_checkpoint or _default_wal_checkpoint
    try:
        checkpoint = _checkpoint(engine)
    except OperationalError:
        return {"status": "deferred", "reason": "checkpoint_busy", "dropped_indexes": [], **stats}
    if checkpoint and int(checkpoint[0]) != 0:
        return {"status": "deferred", "reason": "checkpoint_busy", "dropped_indexes": [], **stats}

    if db_path is not None:
        preflight = compact_disk_space_preflight(
            db_path,
            database_bytes=stats["database_bytes"],
            free_space_margin_bytes=free_space_margin_bytes,
            disk_usage=disk_usage,
        )
        if preflight["error"] == "free_space_unknown":
            return {"status": "deferred", "reason": "free_space_unknown", "dropped_indexes": [], **stats}
        if not preflight["disk_sufficient"]:
            return {
                "status": "deferred",
                "reason": "insufficient_free_space",
                "dropped_indexes": [],
                "free_bytes": preflight["disk_free_bytes"],
                "required_bytes": preflight["disk_required_bytes"],
                **stats,
            }

    before = db_path.stat().st_size if db_path is not None and db_path.exists() else stats["database_bytes"]

    dropped_indexes: list[str] = []
    if orphans:
        with engine.begin() as conn:
            for name in _orphan_legacy_indexes_present(conn):
                conn.exec_driver_sql(f'DROP INDEX IF EXISTS main."{name}"')
                dropped_indexes.append(name)

    lease_state = {"owned": True, "lost": False}
    heartbeat_stop: Optional[threading.Event] = None
    heartbeat: Optional[threading.Thread] = None
    if lease_heartbeat is not None:
        heartbeat_stop = threading.Event()

        def _beat() -> None:
            while not heartbeat_stop.is_set():
                try:
                    renewed = lease_heartbeat()
                except OperationalError:
                    heartbeat_stop.wait(LEASE_HEARTBEAT_SECONDS)
                    continue
                if not renewed:
                    lease_state["lost"] = True
                    return
                heartbeat_stop.wait(LEASE_HEARTBEAT_SECONDS)

        heartbeat = threading.Thread(target=_beat, daemon=True)
        heartbeat.start()

    try:
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                if int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0:
                    conn.exec_driver_sql("PRAGMA auto_vacuum = INCREMENTAL")
                conn.exec_driver_sql("VACUUM")
        finally:
            lease_state["owned"] = False
            if heartbeat_stop is not None:
                heartbeat_stop.set()
            if heartbeat is not None:
                heartbeat.join(timeout=LEASE_HEARTBEAT_SECONDS * 2)
        if lease_state["lost"]:
            return {
                "status": "deferred",
                "reason": "lease_lost_during_compaction",
                "dropped_indexes": dropped_indexes,
                **stats,
            }
        post_checkpoint = _checkpoint(engine)
    except OperationalError as exc:
        return {
            "status": "deferred",
            "reason": f"vacuum_failed: {exc.__class__.__name__}",
            "dropped_indexes": dropped_indexes,
            **stats,
        }

    if post_checkpoint and int(post_checkpoint[0]) != 0:
        return {
            "status": "deferred",
            "reason": "post_checkpoint_busy",
            "dropped_indexes": dropped_indexes,
            **stats,
        }

    with engine.connect() as conn:
        after_stats = _pragma_storage_stats(conn)
    after = db_path.stat().st_size if db_path is not None and db_path.exists() else after_stats["database_bytes"]
    return {
        "status": "vacuumed",
        "database_bytes_before": before,
        "database_bytes_after": after,
        "reclaimed_bytes": max(before - after, 0),
        "auto_vacuum_before": stats["auto_vacuum"],
        "auto_vacuum_after": after_stats["auto_vacuum"],
        "auto_vacuum_mode": after_stats["auto_vacuum_mode"],
        "dropped_indexes": dropped_indexes,
        "freelist_count": after_stats["freelist_count"],
    }


# --- Resumable scheduled cursor & Pass A pagination ---------------------------

_VALID_PHASES = ("pass_a", "pass_b1", "pass_b2", "pass_b3")


def _default_cursor() -> dict[str, Any]:
    return {
        "version": 1,
        "phase": "pass_a",
        "pending_rows": 0,
        "pending_saved": 0,
        "pass_a": {
            "last_session_id": "",
            "msg_session_id": "",
            "msg_strip_all": None,
            "msg_last_created": "",
            "msg_last_id": "",
            "msg_last_seq": -1,
            "fork_scan_rowid": 0,
            "fork_sentinel_rowid": 0,
            "fork_sentinel_id": None,
            "fork_sentinel_created_at": None,
            "fork_child_ids": [],
            "sweep_started_at": None,
            "sweep_cutoff_at": None,
            "sweep_max_session_rowid": 0,
            "sweep_max_msg_rowid": 0,
            "sweep_skipped_open_sids": [],
            "clean_watermark_at": None,
            "clean_cutoff_at": None,
            "clean_max_session_rowid": 0,
            "clean_max_msg_rowid": 0,
            "prev_skipped_open_sids": [],
        },
        "pass_b1_rowid": 0,
        "pass_b2_created": "",
        "pass_b2_id": "",
        "pass_b3_rowid": 0,
    }


def _load_cursor(conn: Connection) -> dict[str, Any]:
    base = _default_cursor()
    if "state_meta" not in _existing_tables(conn):
        return base
    raw = _read_meta(conn, SLIM_CURSOR_KEY)
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return base
    phase = raw.get("phase")
    if phase in _VALID_PHASES:
        base["phase"] = phase
    pa = raw.get("pass_a")
    if isinstance(pa, dict):
        target = base["pass_a"]
        if isinstance(pa.get("last_session_id"), str):
            target["last_session_id"] = pa["last_session_id"]
        if isinstance(pa.get("msg_session_id"), str):
            target["msg_session_id"] = pa["msg_session_id"]
        if isinstance(pa.get("msg_strip_all"), bool):
            target["msg_strip_all"] = pa["msg_strip_all"]
        if isinstance(pa.get("msg_last_created"), str):
            target["msg_last_created"] = pa["msg_last_created"]
        if isinstance(pa.get("msg_last_id"), str):
            target["msg_last_id"] = pa["msg_last_id"]
        if isinstance(pa.get("msg_last_seq"), int) and not isinstance(pa.get("msg_last_seq"), bool):
            target["msg_last_seq"] = pa["msg_last_seq"]
        for key in (
            "fork_scan_rowid",
            "fork_sentinel_rowid",
            "sweep_max_session_rowid",
            "sweep_max_msg_rowid",
            "clean_max_session_rowid",
            "clean_max_msg_rowid",
        ):
            val = pa.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                target[key] = val
        for key in (
            "fork_sentinel_id",
            "fork_sentinel_created_at",
            "sweep_started_at",
            "sweep_cutoff_at",
            "clean_watermark_at",
            "clean_cutoff_at",
        ):
            val = pa.get(key)
            if val is None or isinstance(val, str):
                target[key] = val
        for key in ("fork_child_ids", "sweep_skipped_open_sids", "prev_skipped_open_sids"):
            vals = pa.get(key)
            if isinstance(vals, list) and all(isinstance(x, str) for x in vals):
                target[key] = list(dict.fromkeys(vals))
    retry_b2 = raw.get("retry_b2")
    if isinstance(retry_b2, list) and len(retry_b2) == 2 and all(isinstance(k, str) for k in retry_b2):
        base["retry_b2"] = retry_b2
    for key in ("pass_b1_rowid", "pass_b3_rowid", "pending_rows", "pending_saved", "retry_b1"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            base[key] = val
    for key in ("pass_b2_created", "pass_b2_id"):
        val = raw.get(key)
        if isinstance(val, str):
            base[key] = val
    return base


def _clear_pass_a_msg_cursor(pa: dict[str, Any]) -> None:
    pa["msg_session_id"] = ""
    pa["msg_strip_all"] = None
    pa["msg_last_created"] = ""
    pa["msg_last_id"] = ""
    pa["msg_last_seq"] = -1


def _reset_fork_scan_cursor(pa: dict[str, Any]) -> None:
    pa["fork_scan_rowid"] = 0
    pa["fork_sentinel_rowid"] = 0
    pa["fork_sentinel_id"] = None
    pa["fork_sentinel_created_at"] = None
    pa["fork_child_ids"] = []


def _advance_resumable_fork_watch(
    engine: Engine,
    pa: dict[str, Any],
    state: _RunState,
    *,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
    force_reset: bool = False,
) -> tuple[Optional[_ForkWatchState], list[tuple[str, str]], set[str], bool]:
    """Scan/resume fork children in bounded rowid windows up to ``snapshot_max_rowid``.

    Returns ``(fork_watch, live_fork_children, open_turns, empty_sessions)``.
    When budget is reached before finishing the fork scan, returns ``(None, [], set(), False)``
    so Pass A stops fail-closed and resumes from ``pa['fork_scan_rowid']`` on the next run.
    """
    prev_fork_child_ids = set(pa["fork_child_ids"])
    with state.connection(engine) as read_conn:
        sentinel_row = read_conn.exec_driver_sql(
            "SELECT rowid, id, created_at FROM agent_sessions NOT INDEXED ORDER BY rowid DESC LIMIT 1"
        ).first()
        if sentinel_row is None:
            _reset_fork_scan_cursor(pa)
            if prev_fork_child_ids:
                pa["clean_watermark_at"] = None
            return None, [], set(), True
        snapshot_max_rowid = int(sentinel_row[0])
        sentinel_id = str(sentinel_row[1])
        sentinel_created_at = str(sentinel_row[2])

        saved_rowid = int(pa["fork_sentinel_rowid"])
        saved_id = pa["fork_sentinel_id"]
        saved_created = pa["fork_sentinel_created_at"]
        reuse = False
        if (
            not force_reset
            and saved_rowid > 0
            and saved_rowid <= snapshot_max_rowid
            and saved_id is not None
            and saved_created is not None
            and int(pa["fork_scan_rowid"]) <= snapshot_max_rowid
        ):
            check_row = read_conn.execute(
                text(_SESSION_SENTINEL_BY_ROWID_SQL),
                {"snapshot_max_rowid": saved_rowid},
            ).first()
            if (
                check_row is not None
                and str(check_row[0]) == saved_id
                and str(check_row[1]) == saved_created
            ):
                reuse = True

    if reuse:
        lo = int(pa["fork_scan_rowid"])
        fork_child_ids = list(pa["fork_child_ids"])
    else:
        lo = 0
        fork_child_ids = []

    seen_forks = set(fork_child_ids)
    while lo < snapshot_max_rowid and not state.stop_requested():
        if not _maybe_renew_lease_during_scan(engine, state):
            break
        hi = min(lo + ROWID_WINDOW, snapshot_max_rowid)
        with state.connection(engine) as read_conn:
            rows = read_conn.execute(text(_FORK_SESSIONS_ROWID_SQL), {"lo": lo, "hi": hi}).mappings().all()
        state.scan_chunks += 1
        for row in rows:
            fid = str(row["id"])
            if fid not in seen_forks:
                seen_forks.add(fid)
                fork_child_ids.append(fid)
        lo = hi

    pa["fork_scan_rowid"] = lo
    pa["fork_sentinel_rowid"] = snapshot_max_rowid
    pa["fork_sentinel_id"] = sentinel_id
    pa["fork_sentinel_created_at"] = sentinel_created_at
    pa["fork_child_ids"] = fork_child_ids

    if lo < snapshot_max_rowid:
        return None, [], set(), False

    with state.connection(engine) as read_conn:
        open_turns = _open_turn_session_ids(read_conn, tables, indexes=indexes)
        open_turns.update(state.active_session_ids())
        watched_children_by_ancestor: dict[str, set[str]] = {}
        live_fork_children: list[tuple[str, str]] = []
        existing_fork_ids: list[str] = []
        if fork_child_ids:
            from storage.agent_transcript import TranscriptError, _ancestry

            fork_rows: list[Any] = []
            for start in range(0, len(fork_child_ids), 500):
                state.check_idle()
                chunk_ids = fork_child_ids[start : start + 500]
                fork_rows.extend(
                    read_conn.execute(
                        select(
                            agent_sessions.c.id,
                            agent_sessions.c.status,
                            agent_sessions.c.visibility,
                            agent_sessions.c.agent_status,
                            agent_sessions.c.last_active_at,
                            agent_sessions.c.updated_at,
                            agent_sessions.c.metadata_json,
                        ).where(agent_sessions.c.id.in_(chunk_ids))
                    ).mappings().all()
                )
            existing_fork_ids = [str(row["id"]) for row in fork_rows]
            for row in fork_rows:
                state.check_idle()
                fid = str(row["id"])
                meta_raw = str(row["metadata_json"] or "")
                raw_source_id = _extract_raw_fork_source_id(meta_raw)
                try:
                    chain = _ancestry(read_conn, fid)
                    for ancestor_id, _bound in chain[1:]:
                        watched_children_by_ancestor.setdefault(ancestor_id, set()).add(fid)
                except (TranscriptError, ValueError, TypeError):
                    if raw_source_id:
                        watched_children_by_ancestor.setdefault(raw_source_id, set()).add(fid)

                f_open = fid in open_turns or str(row["agent_status"] or "") == "running"
                f_archived = str(row["status"] or "") == "archived" and not f_open
                f_act = _parse_iso(row["last_active_at"]) or _parse_iso(row["updated_at"])
                f_stale_bg = (
                    str(row["visibility"] or "") == "background"
                    and not f_open
                    and f_act is not None
                    and f_act < cutoff
                )
                if not f_archived and not f_stale_bg:
                    live_fork_children.append((fid, meta_raw))
        if prev_fork_child_ids - set(existing_fork_ids):
            # A previously tracked fork child disappeared (under either reuse=True or reuse=False);
            # invalidate clean_watermark_at so previously capped ancestors are re-evaluated.
            pa["clean_watermark_at"] = None
        pa["fork_child_ids"] = existing_fork_ids

    watch = _ForkWatchState(
        snapshot_max_rowid=snapshot_max_rowid,
        sentinel_id=sentinel_id,
        sentinel_created_at=sentinel_created_at,
        watched_children_by_ancestor=watched_children_by_ancestor,
    )
    return watch, live_fork_children, open_turns, False


def _compute_single_session_rule(
    conn: Connection,
    row: Any,
    *,
    cutoff: datetime,
    open_turns: set[str],
    live_fork_children: list[tuple[str, str]],
    fork_compaction_floors: dict[str, Optional[int]],
    watched_children_by_ancestor: dict[str, set[str]],
    has_compaction_index: bool,
    has_events_table: bool,
) -> tuple[Optional[_SessionThinkingRule], Optional[str], bool]:
    """Return ``(rule, compaction_created_at, skipped_open_turn)`` for one session."""
    sid = str(row["id"])
    has_open_turn = sid in open_turns or str(row["agent_status"] or "") == "running"
    if has_open_turn:
        return None, None, True
    status = str(row["status"] or "")
    visibility = str(row["visibility"] or "")
    activity_dt = _parse_iso(row["last_active_at"]) or _parse_iso(row["updated_at"])
    is_archived = status == "archived"
    is_stale_bg = visibility == "background" and activity_dt is not None and activity_dt < cutoff

    cap: Optional[int] = None
    if sid in watched_children_by_ancestor and live_fork_children:
        relevant_ids = watched_children_by_ancestor[sid]
        relevant_children = [(cid, meta) for cid, meta in live_fork_children if cid in relevant_ids]
        if relevant_children:
            caps = _protect_live_fork_ancestors(
                conn,
                live_fork_children=relevant_children,
                compaction_floors=fork_compaction_floors,
                has_compaction_index=has_compaction_index,
                has_events_table=has_events_table,
                target_ancestors={sid},
            )
            cap = caps.get(sid)

    if is_archived or is_stale_bg:
        if cap is None:
            return _SessionThinkingRule(sid, strip_all=True, strip_before_seq=None), None, False
        if cap > 1:
            return _SessionThinkingRule(sid, strip_all=False, strip_before_seq=cap), None, False
        return None, None, False

    info = (
        _latest_clean_compaction_info(conn, sid, has_compaction_index=has_compaction_index)
        if has_events_table
        else None
    )
    if info is None:
        return None, None, False
    floor, compaction_created_at = info
    if floor <= 1:
        return None, None, False
    effective = floor if cap is None else min(floor, cap)
    if effective > 1:
        return _SessionThinkingRule(sid, strip_all=False, strip_before_seq=effective), compaction_created_at, False
    return None, None, False


def _can_fast_skip_clean_session(
    conn: Connection,
    row: Any,
    rule: _SessionThinkingRule,
    *,
    compaction_created_at: Optional[str],
    watched_children_by_ancestor: dict[str, set[str]],
    prev_skipped_open: set[str],
    clean_watermark_dt: Optional[datetime],
    clean_cutoff_dt: Optional[datetime],
    clean_max_session_rowid: int,
    clean_max_msg_rowid: int,
) -> bool:
    """Skip reading ``content_json`` overflow pages for sessions provably clean since last sweep.

    Uses only ``agent_sessions`` metadata and a covering-index seek on
    ``ix_messages_session_created_id`` — zero table/overflow page reads.
    Never skips newly inserted sessions/messages (even with backdated timestamps),
    sessions with fork children, sessions that had an open turn during the previous
    sweep, sessions updated or receiving messages since the watermark, or background
    sessions that became stale after the previous cutoff.
    """
    if clean_watermark_dt is None or clean_max_session_rowid <= 0:
        return False
    if int(row["_rowid"]) > clean_max_session_rowid:
        return False
    sid = rule.session_id
    if sid in watched_children_by_ancestor or sid in prev_skipped_open:
        return False
    if rule.strip_all:
        status = str(row["status"] or "")
        row_updated = _parse_iso(row["updated_at"])
        row_activity = _parse_iso(row["last_active_at"]) or row_updated
        if row_updated is None or row_updated >= clean_watermark_dt:
            return False
        if status != "archived":
            if row_activity is None or clean_cutoff_dt is None or row_activity >= clean_cutoff_dt:
                return False
        latest_row = conn.execute(text(_PASS_A_LATEST_MSG_CREATED_SQL), {"sid": sid}).first()
        if latest_row is None:
            return True
        latest_dt = _parse_iso(latest_row[0])
        latest_rowid = int(latest_row[1] or 0)
        return (
            latest_dt is not None
            and latest_dt < clean_watermark_dt
            and latest_rowid <= clean_max_msg_rowid
        )

    comp_dt = _parse_iso(compaction_created_at)
    return comp_dt is not None and comp_dt < clean_watermark_dt


def _finish_pass_a_sweep(pa: dict[str, Any], *, moment: datetime, cutoff: datetime) -> None:
    started_dt = _parse_iso(pa.get("sweep_started_at")) or moment
    watermark_dt = started_dt - timedelta(seconds=_CLEAN_WATERMARK_SKEW_SECONDS)
    pa["clean_watermark_at"] = _iso(watermark_dt)
    pa["clean_cutoff_at"] = pa.get("sweep_cutoff_at") or _iso(cutoff)
    pa["clean_max_session_rowid"] = int(pa.get("sweep_max_session_rowid") or 0)
    pa["clean_max_msg_rowid"] = int(pa.get("sweep_max_msg_rowid") or 0)
    pa["prev_skipped_open_sids"] = list(dict.fromkeys(pa.get("sweep_skipped_open_sids") or ()))
    pa["sweep_started_at"] = None
    pa["sweep_cutoff_at"] = None
    pa["sweep_max_session_rowid"] = 0
    pa["sweep_max_msg_rowid"] = 0
    pa["sweep_skipped_open_sids"] = []
    pa["last_session_id"] = ""
    _clear_pass_a_msg_cursor(pa)


def _run_pass_a_resumable(
    engine: Engine,
    pa: dict[str, Any],
    state: _RunState,
    *,
    moment: datetime,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
) -> dict[str, Any]:
    """Bounded, resumable Pass A combining paginated session discovery and chunked stripping."""
    if "agent_sessions" not in tables or "messages" not in tables:
        _finish_pass_a_sweep(pa, moment=moment, cutoff=cutoff)
        return {"modified_rows": 0, "saved_bytes": 0, "completed": True}

    if not pa["last_session_id"] and not pa["msg_session_id"] and not pa.get("sweep_started_at"):
        with state.connection(engine) as read_conn:
            _, max_sess_rowid = _rowid_bounds(read_conn, "agent_sessions")
            _, max_msg_rowid = _rowid_bounds(read_conn, "messages")
        pa["sweep_started_at"] = _iso(moment)
        pa["sweep_cutoff_at"] = _iso(cutoff)
        pa["sweep_max_session_rowid"] = max_sess_rowid
        pa["sweep_max_msg_rowid"] = max_msg_rowid
        pa["sweep_skipped_open_sids"] = []

    clean_watermark_dt = _parse_iso(pa.get("clean_watermark_at"))
    clean_cutoff_dt = _parse_iso(pa.get("clean_cutoff_at"))
    clean_max_session_rowid = int(pa.get("clean_max_session_rowid") or 0)
    clean_max_msg_rowid = int(pa.get("clean_max_msg_rowid") or 0)
    prev_skipped_open = set(pa.get("prev_skipped_open_sids") or ())
    current_skipped_open = set(pa.get("sweep_skipped_open_sids") or ())

    modified_rows = 0
    saved_bytes = 0
    has_compaction_index = "ix_agent_events_session_type_context_seq" in indexes
    has_events_table = "agent_events" in tables
    refreshes = 0
    made_progress = False

    while not state.stop_requested():
        if not _maybe_renew_lease_during_scan(engine, state):
            break
        watch, live_fork_children, open_turns, empty_sessions = _advance_resumable_fork_watch(
            engine,
            pa,
            state,
            cutoff=cutoff,
            tables=tables,
            indexes=indexes,
            force_reset=refreshes > 0,
        )
        if empty_sessions:
            _finish_pass_a_sweep(pa, moment=moment, cutoff=cutoff)
            return {"modified_rows": modified_rows, "saved_bytes": saved_bytes, "completed": True}
        if watch is None:
            return {"modified_rows": modified_rows, "saved_bytes": saved_bytes, "completed": False}
        # Refresh watermark in case _advance_resumable_fork_watch invalidated it after a fork child vanished.
        clean_watermark_dt = _parse_iso(pa.get("clean_watermark_at"))

        fork_compaction_floors: dict[str, Optional[int]] = {}
        witness_invalidated = False

        # The witness is rebuilt each slice. If that consumed the deadline,
        # allow one Session (at most one message page) to move the cursor.
        while not state.stop_requested(check_deadline=made_progress) and not witness_invalidated:
            if not _maybe_renew_lease_during_scan(engine, state):
                break
            with state.connection(engine) as read_conn:
                page_rows = read_conn.execute(
                    text(_PASS_A_SESSION_PAGE_SQL),
                    {"last_id": pa["last_session_id"], "limit": SESSION_DISCOVERY_PAGE},
                ).mappings().all()
            state.scan_chunks += 1
            if not page_rows:
                pa["sweep_skipped_open_sids"] = sorted(current_skipped_open)
                _finish_pass_a_sweep(pa, moment=moment, cutoff=cutoff)
                return {"modified_rows": modified_rows, "saved_bytes": saved_bytes, "completed": True}

            page_finished = True
            for row in page_rows:
                sid = str(row["id"])
                if pa["msg_session_id"] and pa["msg_session_id"] != sid:
                    _clear_pass_a_msg_cursor(pa)
                if state.write_stop_requested(check_deadline=made_progress):
                    page_finished = False
                    break

                with state.connection(engine) as read_conn:
                    rule, compaction_created_at, skipped_open = _compute_single_session_rule(
                        read_conn,
                        row,
                        cutoff=cutoff,
                        open_turns=open_turns,
                        live_fork_children=live_fork_children,
                        fork_compaction_floors=fork_compaction_floors,
                        watched_children_by_ancestor=watch.watched_children_by_ancestor,
                        has_compaction_index=has_compaction_index,
                        has_events_table=has_events_table,
                    )
                    if rule is not None and state.has_restore_context(read_conn, sid):
                        # Avoid even reading the protected payloads. Re-evaluate
                        # if the last point disappears without touching updated_at.
                        rule = None
                        skipped_open = True
                    if skipped_open:
                        current_skipped_open.add(sid)
                    can_skip_clean = (
                        rule is not None
                        and not (pa["msg_session_id"] == sid)
                        and _can_fast_skip_clean_session(
                            read_conn,
                            row,
                            rule,
                            compaction_created_at=compaction_created_at,
                            watched_children_by_ancestor=watch.watched_children_by_ancestor,
                            prev_skipped_open=prev_skipped_open,
                            clean_watermark_dt=clean_watermark_dt,
                            clean_cutoff_dt=clean_cutoff_dt,
                            clean_max_session_rowid=clean_max_session_rowid,
                            clean_max_msg_rowid=clean_max_msg_rowid,
                        )
                    )
                if rule is None or can_skip_clean:
                    pa["last_session_id"] = sid
                    _clear_pass_a_msg_cursor(pa)
                    made_progress = True
                    continue

                if pa["msg_session_id"] == sid and pa["msg_strip_all"] is rule.strip_all:
                    last_created = str(pa["msg_last_created"])
                    last_id = str(pa["msg_last_id"])
                    last_seq = int(pa["msg_last_seq"])
                else:
                    last_created = ""
                    last_id = ""
                    last_seq = -1

                session_done = False
                while True:
                    if state.write_stop_requested(check_deadline=made_progress):
                        break
                    if (
                        made_progress
                        or state.max_scan_chunks is None
                        or state.max_scan_chunks > 1
                    ) and state.stop_requested(check_deadline=made_progress):
                        break
                    if not _maybe_renew_lease_during_scan(engine, state):
                        break
                    with state.connection(engine) as read_conn:
                        chunk, next_created, next_id, next_seq, done = _fetch_thinking_chunk(
                            read_conn,
                            rule,
                            last_created=last_created,
                            last_id=last_id,
                            last_seq=last_seq,
                            limit=state.batch_rows,
                        )
                    state.scan_chunks += 1
                    chunk_finished = True
                    pending: list[tuple[str, str, bool, Optional[int]]] = []
                    for row_id, content_json in chunk:
                        if state.lease_lost or state.interrupted() or witness_invalidated:
                            chunk_finished = False
                            break
                        if _strip_thinking_signatures_from_json(content_json) is None:
                            continue
                        pending.append((row_id, rule.session_id, rule.strip_all, rule.strip_before_seq))
                    # One page fits one write. Advance its key even on the last
                    # batch: a redacted block can keep a rewritten row matching
                    # the LIKE filter, so restarting a page can starve the tail.
                    if chunk_finished and pending:
                        if state.lease_lost or state.interrupted() or witness_invalidated:
                            chunk_finished = False
                        else:
                            state.scanned_payloads = dict(chunk)
                            state.next_position = {
                                "msg_session_id": sid, "msg_strip_all": rule.strip_all,
                                "msg_last_created": next_created, "msg_last_id": next_id, "msg_last_seq": next_seq,
                            }
                            m, s, witness_invalidated = _flush_thinking_batch(
                                engine,
                                pending,
                                state,
                                cutoff=cutoff,
                                tables=tables,
                                indexes=indexes,
                                fork_watch=watch,
                                skipped_open_sids=current_skipped_open,
                            )
                            modified_rows += m
                            saved_bytes += s
                            if sid in current_skipped_open:
                                session_done = True
                                made_progress = True
                                break
                            if witness_invalidated or state.lease_lost or state.cancelled:
                                chunk_finished = False
                    if not chunk_finished:
                        pa["msg_session_id"] = sid
                        pa["msg_strip_all"] = rule.strip_all
                        pa["msg_last_created"] = last_created
                        pa["msg_last_id"] = last_id
                        pa["msg_last_seq"] = last_seq
                        break

                    last_created, last_id, last_seq = next_created, next_id, next_seq
                    made_progress = True
                    if done:
                        session_done = True
                        break
                    pa["msg_session_id"] = sid
                    pa["msg_strip_all"] = rule.strip_all
                    pa["msg_last_created"] = last_created
                    pa["msg_last_id"] = last_id
                    pa["msg_last_seq"] = last_seq

                if session_done:
                    pa["last_session_id"] = sid
                    _clear_pass_a_msg_cursor(pa)
                else:
                    page_finished = False
                    break

            pa["sweep_skipped_open_sids"] = sorted(current_skipped_open)
            if page_finished and len(page_rows) < SESSION_DISCOVERY_PAGE:
                _finish_pass_a_sweep(pa, moment=moment, cutoff=cutoff)
                return {"modified_rows": modified_rows, "saved_bytes": saved_bytes, "completed": True}
            if not page_finished:
                break

        if not witness_invalidated:
            break
        refreshes += 1
        if refreshes > _MAX_FORK_WATCH_REFRESHES:
            break

    pa["sweep_skipped_open_sids"] = sorted(current_skipped_open)
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes, "completed": False}


# --- Main orchestrator --------------------------------------------------------


def run_slim(
    engine: Engine,
    *,
    inactive_background_days: int = DEFAULT_INACTIVE_BACKGROUND_DAYS,
    max_batches: Optional[int] = None,
    compact: bool = False,
    now: Optional[datetime] = None,
    cancel_event: Optional[threading.Event] = None,
    batch_rows: int = BATCH_ROWS,
    db_path: Optional[Path] = None,
    free_space_margin_bytes: int = VACUUM_FREE_SPACE_MARGIN_BYTES,
    wal_checkpoint: Optional[Callable[[Engine], tuple]] = None,
    disk_usage: Optional[Callable[[str], Any]] = None,
    min_run_interval_seconds: Optional[int] = None,
    max_scan_chunks: Optional[int] = None,
    max_seconds: Optional[float] = None,
    resumable: bool = False,
    backfill_older_than_days: Optional[int] = None,
    is_idle: Optional[Callable[[], bool]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    active_session_ids: Callable[[], Collection[str]] = tuple,
    on_battery: bool = False,
    daily_limit: int = DAILY_REWRITE_LIMIT_BYTES,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Run bounded, idempotent SQLite slimming passes serialized via ``state_meta``."""
    days = validate_inactive_background_days(inactive_background_days)
    if max_batches is not None:
        validate_max_batches(max_batches)
    if isinstance(batch_rows, bool) or not isinstance(batch_rows, int) or batch_rows < 1:
        raise ValueError("batch_rows must be a positive integer")
    if min_run_interval_seconds is not None and (
        isinstance(min_run_interval_seconds, bool)
        or not isinstance(min_run_interval_seconds, int)
        or min_run_interval_seconds < 0
    ):
        raise ValueError("min_run_interval_seconds must be a non-negative integer")
    if max_scan_chunks is not None:
        validate_max_batches(max_scan_chunks, field="max_scan_chunks")
    if max_seconds is not None and (
        isinstance(max_seconds, bool)
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or max_seconds < 0
    ):
        raise ValueError("max_seconds must be a finite non-negative number")

    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff = _cutoff_moment(days, now=moment)
    backfill_cutoff = _backfill_cutoff_moment(backfill_older_than_days, now=moment)

    state = _RunState(
        batch_rows=batch_rows,
        max_batches=max_batches,
        token="",
        cancel_event=cancel_event,
        max_scan_chunks=max_scan_chunks,
        on_progress=on_progress,
        scheduled=resumable,
        is_idle=is_idle,
        should_stop=should_stop,
        active_session_ids=active_session_ids,
        on_battery=on_battery,
        now=moment if now is not None else None,
        daily_limit=daily_limit,
    )
    if min_run_interval_seconds is not None:
        with state.connection(engine) as conn:
            if resumable and _rewrite_budget(conn, moment, daily_limit)[1] >= daily_limit:
                return {"status": "throttled", "daily_budget_exhausted": True}
            if not should_run(conn, now=moment, min_interval_seconds=min_run_interval_seconds):
                return {"status": "throttled", "last_run": get_last_run(conn)}

    with state.transaction(engine) as conn:
        token = try_acquire_lease(conn, now=moment, ttl_seconds=state.lease_seconds)
    if token is None:
        with state.connection(engine) as conn:
            last_run = get_last_run(conn)
        return {"status": "busy", "last_run": last_run}

    started = state.started = time.monotonic()
    state.token = token
    state.deadline_monotonic = started + float(max_seconds) if max_seconds is not None else None
    try:
        if min_run_interval_seconds is not None:
            with state.connection(engine) as read_conn:
                if not should_run(read_conn, now=moment, min_interval_seconds=min_run_interval_seconds):
                    return {"status": "throttled", "last_run": get_last_run(read_conn)}
        with state.connection(engine) as read_conn:
            tables = state.tables = _existing_tables(read_conn)
            indexes = state.indexes = _existing_indexes(read_conn)
            backfill = _compact_backfill_status(read_conn, tables, indexes)
            cursor = _load_cursor(read_conn) if resumable else None
            if cursor is not None:
                state.cursor = cursor
                state.pace(read_conn)
                state.observe_appends(read_conn, initial=True)
            else:
                thinking_rules, fork_watch = _compute_thinking_session_rules(
                    read_conn,
                    cutoff=cutoff,
                    tables=tables,
                    indexes=indexes,
                    cancel_event=cancel_event,
                )

        if cancel_event is not None and cancel_event.is_set():
            state.cancelled = True

        thinking_res = {"modified_rows": 0, "saved_bytes": 0}
        cache_res = {"modified_rows": 0, "saved_bytes": 0}
        skill_res = {"modified_rows": 0, "saved_bytes": 0}
        vault_res = {"modified_rows": 0, "saved_bytes": 0}

        if resumable:
            assert cursor is not None
            if cursor["phase"] == "pass_a" and not state.stop_requested():
                state.emit_progress(stage="thinking_signatures")
                res_a = _run_pass_a_resumable(
                    engine,
                    cursor["pass_a"],
                    state,
                    moment=moment,
                    cutoff=cutoff,
                    tables=tables,
                    indexes=indexes,
                )
                thinking_res = {
                    "modified_rows": res_a["modified_rows"],
                    "saved_bytes": res_a["saved_bytes"],
                }
                if res_a["completed"]:
                    cursor["phase"] = "pass_b1"
                else:
                    # A changing fork witness can also end a slice early.
                    state.budget_reached = True

            if cursor["phase"] == "pass_b1" and not state.stop_requested():
                if backfill["eligible"] and "messages" in tables:
                    state.emit_progress(stage="cache_baselines")
                    res_b1 = _run_pass_b1_cache_baselines(
                        engine,
                        state,
                        start_rowid=int(cursor["pass_b1_rowid"]),
                        resumable=True,
                        backfill_cutoff=backfill_cutoff,
                    )
                    cache_res = {
                        "modified_rows": res_b1["modified_rows"],
                        "saved_bytes": res_b1["saved_bytes"],
                    }
                    cursor["pass_b1_rowid"] = int(res_b1["last_rowid"])
                    if res_b1["completed"]:
                        # Revisit protected rows next sweep, without pinning this
                        # sweep behind a hot Session or starving later phases.
                        cursor["pass_b1_rowid"] = cursor.pop("retry_b1", cursor["pass_b1_rowid"])
                        cursor["phase"] = "pass_b2"
                else:
                    cursor["phase"] = "pass_b2"

            if cursor["phase"] == "pass_b2" and not state.stop_requested():
                if backfill["eligible"] and backfill["skill_catalog_ready"] and "agent_events" in tables:
                    state.emit_progress(stage="skill_catalogs")
                    res_b2 = _run_pass_b2_skill_catalogs(
                        engine,
                        state,
                        start_created=str(cursor["pass_b2_created"]),
                        start_id=str(cursor["pass_b2_id"]),
                        resumable=True,
                        backfill_cutoff=backfill_cutoff,
                    )
                    skill_res = {
                        "modified_rows": res_b2["modified_rows"],
                        "saved_bytes": res_b2["saved_bytes"],
                    }
                    cursor["pass_b2_created"] = str(res_b2["last_created"])
                    cursor["pass_b2_id"] = str(res_b2["last_id"])
                    if res_b2["completed"]:
                        if "retry_b2" in cursor:
                            cursor["pass_b2_created"], cursor["pass_b2_id"] = cursor.pop("retry_b2")
                        cursor["phase"] = "pass_b3"
                else:
                    cursor["phase"] = "pass_b3"

            if cursor["phase"] == "pass_b3" and not state.stop_requested():
                if backfill["eligible"] and backfill["vault_snapshot_ready"] and "vault_audit" in tables:
                    state.emit_progress(stage="vault_audit_snapshots")
                    res_b3 = _run_pass_b3_vault_audit(
                        engine,
                        state,
                        start_rowid=int(cursor["pass_b3_rowid"]),
                        resumable=True,
                        backfill_cutoff=backfill_cutoff,
                    )
                    vault_res = {
                        "modified_rows": res_b3["modified_rows"],
                        "saved_bytes": res_b3["saved_bytes"],
                    }
                    cursor["pass_b3_rowid"] = int(res_b3["last_rowid"])
                    if res_b3["completed"]:
                        cursor["phase"] = "pass_a"
                        # The last write may exactly hit max_batches but still
                        # finish the sweep at the vault high-water mark.
                        state.budget_reached = False
                else:
                    cursor["phase"] = "pass_a"
        else:
            state.emit_progress(stage="thinking_signatures")
            thinking_res = _run_pass_a_thinking(
                engine,
                thinking_rules,
                state,
                cutoff=cutoff,
                tables=tables,
                indexes=indexes,
                fork_watch=fork_watch,
            )

            if backfill["eligible"] and not state.stop_requested():
                if "messages" in tables:
                    state.emit_progress(stage="cache_baselines")
                    res_b1 = _run_pass_b1_cache_baselines(
                        engine, state, backfill_cutoff=backfill_cutoff
                    )
                    cache_res = {
                        "modified_rows": res_b1["modified_rows"],
                        "saved_bytes": res_b1["saved_bytes"],
                    }
                if backfill["skill_catalog_ready"] and "agent_events" in tables and not state.stop_requested():
                    state.emit_progress(stage="skill_catalogs")
                    res_b2 = _run_pass_b2_skill_catalogs(
                        engine, state, backfill_cutoff=backfill_cutoff
                    )
                    skill_res = {
                        "modified_rows": res_b2["modified_rows"],
                        "saved_bytes": res_b2["saved_bytes"],
                    }
                if backfill["vault_snapshot_ready"] and "vault_audit" in tables and not state.stop_requested():
                    state.emit_progress(stage="vault_audit_snapshots")
                    res_b3 = _run_pass_b3_vault_audit(
                        engine, state, backfill_cutoff=backfill_cutoff
                    )
                    vault_res = {
                        "modified_rows": res_b3["modified_rows"],
                        "saved_bytes": res_b3["saved_bytes"],
                    }

        total_modified = (
            thinking_res["modified_rows"]
            + cache_res["modified_rows"]
            + skill_res["modified_rows"]
            + vault_res["modified_rows"]
        )
        total_saved = (
            thinking_res["saved_bytes"]
            + cache_res["saved_bytes"]
            + skill_res["saved_bytes"]
            + vault_res["saved_bytes"]
        )
        categories = {
            "thinking_signatures": thinking_res,
            "cache_baselines": cache_res,
            "skill_catalogs": skill_res,
            "vault_audit_snapshots": {
                **vault_res,
                **(
                    {"skipped_reason": backfill["vault_snapshot_skip_reason"]}
                    if not backfill["vault_snapshot_ready"]
                    else {}
                ),
            },
        }

        if state.lease_lost:
            return {
                "status": "lease_lost",
                "inactive_background_days": days,
                "cutoff": _iso(cutoff),
                "batches": state.batches,
                "scan_chunks": state.scan_chunks,
                "modified_rows": total_modified,
                "saved_bytes": total_saved,
                "categories": categories,
                "compact_backfill_eligible": backfill["eligible"],
                "compact_backfill_skip_reason": backfill["skip_reason"],
            }
        if state.cancelled or (cancel_event is not None and cancel_event.is_set()):
            return {
                "status": "cancelled",
                "inactive_background_days": days,
                "cutoff": _iso(cutoff),
                "batches": state.batches,
                "scan_chunks": state.scan_chunks,
                "modified_rows": total_modified,
                "saved_bytes": total_saved,
                "categories": categories,
                "compact_backfill_eligible": backfill["eligible"],
                "compact_backfill_skip_reason": backfill["skip_reason"],
            }

        duration_seconds = round(time.monotonic() - started, 3)
        finished = moment + timedelta(seconds=duration_seconds)
        result_marker: Optional[dict[str, Any]] = None
        with state.transaction(engine) as conn:
            if not state.renew(conn):
                state.lease_lost = True
            else:
                state.last_lease_renew = time.monotonic()
                marker_rows, marker_bytes = total_modified, total_saved
                if resumable and cursor is not None:
                    # Status reports the whole drain even when a final empty
                    # scan closes it. Per-call results still describe one slice.
                    marker_rows, marker_bytes = cursor["pending_rows"], cursor["pending_saved"]
                    cursor["pending_rows"] = cursor["pending_saved"] = 0
                    previous = _read_meta(conn, SLIM_MARKER_KEY) or {}
                    if previous.get("truncated") is True:
                        rows, saved = previous.get("modified_rows"), previous.get("saved_bytes")
                        if type(rows) is int and rows > 0:
                            marker_rows += rows
                        if type(saved) is int and saved > 0:
                            marker_bytes += saved
                    _write_meta(conn, SLIM_CURSOR_KEY, cursor, now=finished)
                _write_meta(
                    conn,
                    SLIM_MARKER_KEY,
                    {
                        "status": "ok",
                        "finished_at": _iso(finished),
                        "inactive_background_days": days,
                        "modified_rows": marker_rows,
                        "saved_bytes": marker_bytes,
                        "batches": state.batches,
                        "scan_chunks": state.scan_chunks,
                        "truncated": state.budget_reached,
                        "duration_seconds": duration_seconds,
                    },
                    now=finished,
                )
                result_marker = get_last_run(conn)

        if state.lease_lost:
            return {
                "status": "lease_lost",
                "inactive_background_days": days,
                "cutoff": _iso(cutoff),
                "batches": state.batches,
                "scan_chunks": state.scan_chunks,
                "modified_rows": total_modified,
                "saved_bytes": total_saved,
                "categories": categories,
                "compact_backfill_eligible": backfill["eligible"],
                "compact_backfill_skip_reason": backfill["skip_reason"],
            }

        compaction: dict[str, Any] = {"status": "not_attempted", "dropped_indexes": []}
        incremental_reclaimed_pages = 0

        if compact:
            lease_replaced = {"flag": False}

            def _lease_heartbeat() -> bool:
                with engine.begin() as hb_conn:
                    renewed = renew_lease(hb_conn, token)
                if not renewed:
                    lease_replaced["flag"] = True
                return renewed

            _lease_heartbeat()
            if lease_replaced["flag"]:
                return {
                    "status": "ok_with_contested_compaction",
                    "inactive_background_days": days,
                    "cutoff": _iso(cutoff),
                    "batches": state.batches,
                    "scan_chunks": state.scan_chunks,
                    "truncated": state.budget_reached,
                    "modified_rows": total_modified,
                    "saved_bytes": total_saved,
                    "categories": categories,
                    "compact_backfill_eligible": backfill["eligible"],
                    "compact_backfill_skip_reason": backfill["skip_reason"],
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "last_run": result_marker,
                    "compaction": {
                        "status": "deferred",
                        "reason": "lease_lost_during_compaction",
                        "dropped_indexes": [],
                    },
                    "incremental_reclaimed_pages": 0,
                }

            state.emit_progress(stage="compacting")
            compaction = _offline_compact(
                engine,
                modified_rows=total_modified,
                db_path=db_path,
                free_space_margin_bytes=free_space_margin_bytes,
                wal_checkpoint=wal_checkpoint,
                disk_usage=disk_usage,
                lease_heartbeat=_lease_heartbeat,
            )
            with engine.begin() as post_conn:
                renewed_after = renew_lease(post_conn, token)
            if (
                lease_replaced["flag"]
                or not renewed_after
                or str(compaction.get("reason")) == "lease_lost_during_compaction"
            ):
                if str(compaction.get("reason")) != "lease_lost_during_compaction":
                    compaction = {**compaction, "status": "deferred", "reason": "lease_lost_during_compaction"}
                return {
                    "status": "ok_with_contested_compaction",
                    "inactive_background_days": days,
                    "cutoff": _iso(cutoff),
                    "batches": state.batches,
                    "scan_chunks": state.scan_chunks,
                    "truncated": state.budget_reached,
                    "modified_rows": total_modified,
                    "saved_bytes": total_saved,
                    "categories": categories,
                    "compact_backfill_eligible": backfill["eligible"],
                    "compact_backfill_skip_reason": backfill["skip_reason"],
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "last_run": result_marker,
                    "compaction": compaction,
                    "incremental_reclaimed_pages": 0,
                }
        elif not resumable:
            if cancel_event is None or not cancel_event.is_set():
                state.emit_progress(stage="incremental_vacuum")
                inc = run_incremental_vacuum(engine, max_pages=INCREMENTAL_VACUUM_PAGES)
                incremental_reclaimed_pages = int(inc.get("reclaimed_pages") or 0)
                if incremental_reclaimed_pages > 0:
                    try:
                        with engine.connect() as size_conn:
                            page_size = int(size_conn.exec_driver_sql("PRAGMA page_size").scalar() or 4096)
                    except (OperationalError, sqlite3.OperationalError):
                        page_size = 4096
                    state.freed_bytes = max(state.freed_bytes, incremental_reclaimed_pages * page_size)

        state.emit_progress(stage="completed", percent_override=100)
        return {
            "status": "ok",
            "inactive_background_days": days,
            "cutoff": _iso(cutoff),
            "batches": state.batches,
            "scan_chunks": state.scan_chunks,
            "truncated": state.budget_reached,
            "modified_rows": total_modified,
            "saved_bytes": total_saved,
            "categories": categories,
            "compact_backfill_eligible": backfill["eligible"],
            "compact_backfill_skip_reason": backfill["skip_reason"],
            "duration_seconds": round(time.monotonic() - started, 3),
            "last_run": result_marker,
            "compaction": compaction,
            "incremental_reclaimed_pages": incremental_reclaimed_pages,
        }
    except (_SlimDeferred, OperationalError, sqlite3.OperationalError) as exc:
        if not resumable:
            raise
        if isinstance(exc, _SlimDeferred):
            if str(exc) not in ("daily_limit", "busy"):
                raise
        elif not _is_sqlite_busy(exc):
            raise
        exhausted = isinstance(exc, _SlimDeferred) and str(exc) == "daily_limit"
        if state.interrupted():
            return {"status": "cancelled"}
        if not state.batches:
            if exhausted:
                return {"status": "throttled", "daily_budget_exhausted": True}
            return {"status": "busy"}
        # The writer can still be held by the foreground. The last batch
        # already committed its checkpoint; no further writer is required.
        return {
            "status": "ok", "truncated": True, "batches": state.batches, "scan_chunks": state.scan_chunks,
            "modified_rows": state.modified_rows, "saved_bytes": state.freed_bytes,
            "daily_budget_exhausted": exhausted,
        }
    finally:
        try:
            with state.transaction(engine, cleanup=True) as conn:
                release_lease(conn, token)
        except (OperationalError, sqlite3.OperationalError) as exc:
            if not resumable or not _is_sqlite_busy(exc):
                raise  # Contended scheduled leases expire at the next retry.


def run_scheduled_online_slim(
    engine: Engine,
    *,
    policy: Any,
    now: Optional[datetime] = None,
    cancel_event: Optional[threading.Event] = None,
    is_idle: Optional[Callable[[], bool]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    active_session_ids: Callable[[], Collection[str]] = tuple,
    on_battery: bool = False,
    daily_limit: Optional[int] = None,
    max_batches: int = SCHEDULED_MAX_BATCHES,
    max_scan_chunks: int = SCHEDULED_MAX_SCAN_CHUNKS,
    max_seconds: Optional[float] = SCHEDULED_MAX_SECONDS,
    backfill_older_than_days: int = SCHEDULED_BACKFILL_MIN_AGE_DAYS,
) -> dict[str, Any]:
    """Pace one slice by activity. Resume backlog after a minute, completed sweeps daily.

    Fails closed when ``policy`` is missing, recovered, disabled, or carries an
    invalid retention window. Bounds both write batches and read-scan chunks /
    wall-clock time with resumable ``state_meta`` cursors so large or already-
    slimmed databases never stall the controller's storage-maintenance worker.
    Leaves recent Pass B1/B2/B3 rows (younger than ``backfill_older_than_days``,
    default 7 days) untouched without advancing cursors past them. Never runs
    offline ``VACUUM`` (``compact=False``).
    """
    validate_max_batches(max_batches)
    if daily_limit is None:
        daily_limit = DAILY_REWRITE_LIMIT_BYTES
    if type(daily_limit) is not int or daily_limit < 0:
        raise ValueError("daily_limit must be a non-negative integer")
    validate_max_batches(max_scan_chunks, field="max_scan_chunks")
    _validate_backfill_older_than_days(backfill_older_than_days)
    if max_seconds is not None and (
        isinstance(max_seconds, bool)
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or max_seconds < 0
    ):
        raise ValueError("max_seconds must be a finite non-negative number")
    if cancel_event is not None and cancel_event.is_set():
        return {"status": "cancelled"}
    if policy is None:
        return {"status": "disabled", "reason": "policy_unavailable"}
    if getattr(policy, "recovered", True) is not False:
        return {"status": "disabled", "reason": "policy_recovered"}
    if getattr(policy, "enabled", None) is not True:
        return {"status": "disabled", "reason": "policy_disabled"}
    days = getattr(policy, "days", None)
    if (
        isinstance(days, bool)
        or not isinstance(days, int)
        or not 1 <= days <= MAX_INACTIVE_BACKGROUND_DAYS
    ):
        return {"status": "disabled", "reason": "invalid_policy_days"}
    try:
        with track_read_op("sqlite_slimming"):
            return run_slim(
                engine,
                inactive_background_days=max(DEFAULT_INACTIVE_BACKGROUND_DAYS, days),
                batch_rows=SCHEDULED_BATCH_ROWS,
                max_batches=max_batches,
                compact=False,
                now=now,
                cancel_event=cancel_event,
                is_idle=is_idle,
                should_stop=should_stop,
                active_session_ids=active_session_ids,
                on_battery=on_battery,
                daily_limit=daily_limit,
                min_run_interval_seconds=MIN_RUN_INTERVAL_SECONDS,
                max_scan_chunks=max_scan_chunks,
                max_seconds=max_seconds,
                resumable=True,
                backfill_older_than_days=backfill_older_than_days,
            )
    except _SlimDeferred as exc:
        return {"status": str(exc)}
    except (OperationalError, sqlite3.OperationalError) as exc:
        if _is_sqlite_busy(exc):
            return {"status": "busy"}
        if _is_sqlite_interrupted(exc):
            return {"status": "cancelled"}
        raise
