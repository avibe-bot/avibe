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
* Pass C (offline ``compact=True`` only) — Drop the three verified-orphan
  legacy ``ix_background_runs_*`` indexes on ``agent_runs``, switch
  ``auto_vacuum`` from ``NONE`` (0) to ``INCREMENTAL`` (2) when needed, and run
  ``VACUUM`` + WAL checkpoint after writer-absence and free-space preflight.

Online passes (``compact=False``) run in small transactions (``BATCH_ROWS``),
hold no SQLite write lock during candidate scans, check ``cancel_event`` and
the ``state_meta`` lease between batches, and finish with a bounded
``PRAGMA incremental_vacuum`` when ``auto_vacuum`` is already ``INCREMENTAL``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Optional

from sqlalchemy import Engine, bindparam, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError

from core.agent_core.harness.cache_detail import BASELINE_FIELDS
from core.agent_core.harness.cache_metrics import valid_record
from storage import compatibility, session_cache, vault_snapshots
from storage.agent_session_rows import reserve_write_lock
from storage.models import (
    agent_events,
    agent_sessions,
    messages,
    skill_catalogs,
    state_meta,
    vault_audit,
)
from storage.skill_catalogs import CatalogReferenceError

BATCH_ROWS = 500
SCAN_ROWS = 2000
ROWID_WINDOW = 5000

DEFAULT_INACTIVE_BACKGROUND_DAYS = 30
MIN_INACTIVE_BACKGROUND_DAYS = 7
MAX_INACTIVE_BACKGROUND_DAYS = 365_000

LEASE_TTL_SECONDS = 3600
LEASE_HEARTBEAT_SECONDS = 60

MIN_RUN_INTERVAL_SECONDS = 24 * 3600
SCHEDULED_MAX_BATCHES = 10

SLIM_LEASE_KEY = "sqlite_slimming.lease"
SLIM_MARKER_KEY = "sqlite_slimming.last_run"

VACUUM_FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024
INCREMENTAL_VACUUM_PAGES = 2000

# Verified-orphan indexes left behind when ``background_runs`` was renamed to
# ``agent_runs``. Never add ``ix_messages_session_created`` here: it is pinned
# by ``INDEXED BY`` in ``storage/cache_window.py``.
ORPHAN_LEGACY_INDEXES: tuple[str, ...] = (
    "ix_background_runs_session_created",
    "ix_background_runs_task_created",
    "ix_background_runs_status",
)
_ORPHAN_LEGACY_INDEX_TABLE = "agent_runs"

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
    "SELECT id, session_id, content_json FROM messages NOT INDEXED "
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
_PASS_B3_VAULT_ROWID_SQL = (
    "SELECT id, delivery FROM vault_audit NOT INDEXED "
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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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
    placeholders = ", ".join(f":idx_{i}" for i in range(len(ORPHAN_LEGACY_INDEXES)))
    params = {f"idx_{i}": name for i, name in enumerate(ORPHAN_LEGACY_INDEXES)}
    params["tbl"] = _ORPHAN_LEGACY_INDEX_TABLE
    rows = conn.execute(
        text(
            "SELECT name FROM sqlite_master "
            f"WHERE type = 'index' AND tbl_name = :tbl AND name IN ({placeholders}) "
            "ORDER BY name"
        ),
        params,
    ).scalars().all()
    allow = set(ORPHAN_LEGACY_INDEXES)
    return [str(name) for name in rows if str(name) in allow]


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
    """Return True when the daily online slimming cadence is due."""
    last = get_last_run(conn)
    if not last:
        return True
    finished = _parse_iso(last.get("finished_at"))
    if finished is None:
        return True
    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc) - finished >= timedelta(seconds=min_interval_seconds)


def try_acquire_lease(conn: Connection, *, now: Optional[datetime] = None) -> Optional[str]:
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
                    {"token": token, "expires_at": _iso(moment + timedelta(seconds=LEASE_TTL_SECONDS))},
                    sort_keys=True,
                ),
                updated_at=_iso(moment),
            )
        )
    except IntegrityError:
        return None
    return token


def renew_lease(conn: Connection, token: str, *, now: Optional[datetime] = None) -> bool:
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
                {"token": token, "expires_at": _iso(moment + timedelta(seconds=LEASE_TTL_SECONDS))},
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
        if type(seq) is not int or seq <= 0:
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
                return int(first_kept)
        except (TranscriptError, ValueError, TypeError, KeyError):
            pass
        if seq <= 1:
            return None
        bound = seq - 1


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
) -> dict[str, int]:
    """Compute per-ancestor upper caps protecting live forked descendants.

    Fails closed: if ``_ancestry`` raises ``TranscriptError`` (malformed or
    cyclic fork metadata), the directly referenced ``fork_source_session_id``
    is capped at ``0`` so none of its rows are stripped.
    """
    from storage.agent_transcript import TranscriptError, _ancestry

    ancestor_caps: dict[str, int] = {}
    for child_id, meta_raw in live_fork_children:
        raw_source_id = _extract_raw_fork_source_id(meta_raw)
        try:
            chain = _ancestry(conn, child_id)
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
            child_floor = (
                _latest_clean_compaction_floor(conn, child_id, has_compaction_index=has_compaction_index)
                if has_events_table
                else None
            ) or 0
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
) -> tuple[list[_SessionThinkingRule], _ForkWatchState]:
    """Compute per-session stripping boundaries and a bounded fork-watch witness."""
    empty_watch = _ForkWatchState(
        snapshot_max_rowid=0,
        sentinel_id=None,
        sentinel_created_at=None,
        watched_children_by_ancestor={},
    )
    if "agent_sessions" not in tables or "messages" not in tables:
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

    whole_eligible: set[str] = set()
    compaction_floors: dict[str, Optional[int]] = {}
    open_turn_sessions: set[str] = set()
    live_fork_children: list[tuple[str, str]] = []
    all_fork_children: list[tuple[str, str]] = []

    for row in session_rows:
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
        if is_archived or is_stale_bg:
            whole_eligible.add(sid)
            continue

        floor = (
            _latest_clean_compaction_floor(conn, sid, has_compaction_index=has_compaction_index)
            if has_events_table
            else None
        )
        compaction_floors[sid] = floor
        if "fork_source_session_id" in meta_raw:
            live_fork_children.append((sid, meta_raw))

    # Index pre-existing fork children (dormant or live) by ancestor so
    # _flush_thinking_batch only checks batch-scoped PKs under the write lock.
    watched_children_by_ancestor: dict[str, set[str]] = {}
    if all_fork_children:
        from storage.agent_transcript import TranscriptError, _ancestry

        for child_id, meta_raw in all_fork_children:
            raw_source_id = _extract_raw_fork_source_id(meta_raw)
            try:
                chain = _ancestry(conn, child_id)
                for ancestor_id, _bound in chain[1:]:
                    watched_children_by_ancestor.setdefault(ancestor_id, set()).add(child_id)
            except (TranscriptError, ValueError, TypeError):
                if raw_source_id:
                    watched_children_by_ancestor.setdefault(raw_source_id, set()).add(child_id)

    ancestor_caps = (
        _protect_live_fork_ancestors(
            conn,
            live_fork_children=live_fork_children,
            compaction_floors=compaction_floors,
            has_compaction_index=has_compaction_index,
            has_events_table=has_events_table,
        )
        if live_fork_children
        else {}
    )

    rules: list[_SessionThinkingRule] = []
    for row in session_rows:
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
) -> dict[str, Any]:
    """Strictly read-only preview of reclaimable bytes, orphan indexes, and auto_vacuum."""
    days = validate_inactive_background_days(inactive_background_days)
    cutoff = _cutoff_moment(days, now=now)
    cutoff_text = _iso(cutoff)

    with engine.connect() as conn:
        tables = _existing_tables(conn)
        indexes = _existing_indexes(conn)
        stats = _pragma_storage_stats(conn)
        orphans = _orphan_legacy_indexes_present(conn)
        backfill = _compact_backfill_status(conn, tables, indexes)
        last_run = get_last_run(conn)

        # Pass A preview (bounded per eligible session via indexed keyset pagination).
        rules, _fork_watch = _compute_thinking_session_rules(conn, cutoff=cutoff, tables=tables, indexes=indexes)
        thinking_rows = 0
        thinking_bytes = 0
        thinking_sessions_with_hits = 0
        for rule in rules:
            session_hits = 0
            for _row_id, content_json in _iter_thinking_candidates_readonly(conn, rule):
                stripped = _strip_thinking_signatures_from_json(content_json)
                if stripped is not None:
                    session_hits += 1
                    thinking_rows += 1
                    thinking_bytes += stripped[1]
            if session_hits > 0:
                thinking_sessions_with_hits += 1

        # Pass B preview (read-only scans in bounded chunks).
        cache_rows = 0
        cache_bytes = 0
        skill_rows = 0
        skill_bytes = 0
        vault_rows = 0
        vault_bytes = 0

        if backfill["eligible"]:
            if "messages" in tables:
                for _row_id, _sid, content_json in _iter_cache_baseline_candidates(conn):
                    stripped = _strip_cache_baselines_from_json(content_json)
                    if stripped is not None:
                        cache_rows += 1
                        cache_bytes += stripped[2]
            if backfill["skill_catalog_ready"] and "agent_events" in tables:
                for _row_id, content_json in _iter_skill_catalog_candidates(conn):
                    prepared = _prepare_skill_catalog_compaction(content_json)
                    if prepared is not None:
                        skill_rows += 1
                        skill_bytes += prepared[3]
            if backfill["vault_snapshot_ready"] and "vault_audit" in tables:
                for _row_id, delivery_raw in _iter_vault_audit_candidates(conn):
                    extracted = _extract_inline_vault_snapshot(delivery_raw)
                    if extracted is not None:
                        vault_rows += 1
                        vault_bytes += extracted[2]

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


def _rowid_bounds(conn: Connection, table_name: str) -> tuple[int, int]:
    """O(1) B-tree boundary seeks for ``rowid`` window pagination."""
    assert table_name in {"messages", "vault_audit"}
    min_rid = int(conn.exec_driver_sql(f"SELECT COALESCE(MIN(rowid), 0) FROM {table_name}").scalar() or 0)
    max_rid = int(conn.exec_driver_sql(f"SELECT COALESCE(MAX(rowid), 0) FROM {table_name}").scalar() or 0)
    return min_rid, max_rid


def _iter_thinking_candidates_readonly(conn: Connection, rule: _SessionThinkingRule):
    """Yield ``(id, content_json)`` for one session via indexed keyset pagination."""
    last_created = ""
    last_id = ""
    last_seq = -1
    while True:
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


def _iter_cache_baseline_candidates(conn: Connection):
    """Yield ``(id, session_id, content_json)`` in bounded ``rowid`` windows."""
    min_rid, max_rid = _rowid_bounds(conn, "messages")
    if max_rid <= 0:
        return
    lo = max(min_rid - 1, 0)
    while lo < max_rid:
        hi = min(lo + ROWID_WINDOW, max_rid)
        rows = conn.execute(text(_PASS_B1_CACHE_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        for row_id, session_id, content_json in rows:
            yield str(row_id), (str(session_id) if session_id is not None else None), str(content_json)
        lo = hi


def _iter_skill_catalog_candidates(conn: Connection):
    """Yield ``(id, content_json)`` using ``ix_agent_events_skill_created_id``."""
    last_created = ""
    last_id = ""
    while True:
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


def _iter_vault_audit_candidates(conn: Connection):
    """Yield ``(id, delivery)`` for inline ``proxied`` audit rows in bounded ``rowid`` windows."""
    min_rid, max_rid = _rowid_bounds(conn, "vault_audit")
    if max_rid <= 0:
        return
    lo = max(min_rid - 1, 0)
    while lo < max_rid:
        hi = min(lo + ROWID_WINDOW, max_rid)
        rows = conn.execute(text(_PASS_B3_VAULT_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        for row_id, delivery_raw in rows:
            yield str(row_id), str(delivery_raw)
        lo = hi


# --- Write execution helpers --------------------------------------------------


@dataclass
class _RunState:
    batch_rows: int
    max_batches: Optional[int]
    token: str
    cancel_event: Optional[threading.Event]
    batches: int = 0
    cancelled: bool = False
    lease_lost: bool = False
    budget_reached: bool = False

    def stop_requested(self) -> bool:
        if self.lease_lost or self.cancelled or self.budget_reached:
            return True
        if self.cancel_event is not None and self.cancel_event.is_set():
            self.cancelled = True
            return True
        if self.max_batches is not None and self.batches >= self.max_batches:
            self.budget_reached = True
            return True
        return False


def _flush_thinking_batch(
    engine: Engine,
    batch: list[tuple[str, str, bool, Optional[int]]],
    state: _RunState,
    *,
    cutoff: datetime,
    tables: set[str],
    indexes: set[str],
    fork_watch: _ForkWatchState,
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
    with engine.begin() as conn:
        reserve_write_lock(conn)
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
            if not renew_lease(conn, state.token):
                ownership = False
        else:
            # 1. Re-check open turns strictly for batch sessions via partial indexes.
            open_sessions = _open_turn_session_ids(
                conn, tables, session_ids=batch_sids, indexes=indexes
            )
            running_sessions: set[str] = set()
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

            rows = conn.execute(
                select(messages.c.id, messages.c.session_id, messages.c.context_seq, messages.c.content_json).where(
                    messages.c.id.in_(ids)
                )
            ).all()
            for row_id, sid, ctx_seq, content_json in rows:
                expected_sid, strip_all, strip_before = rules_by_id[str(row_id)]
                if str(sid or "") != expected_sid or expected_sid in running_sessions:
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
                conn.execute(
                    messages.update().where(messages.c.id == row_id).values(content_json=new_json)
                )
                modified += 1
                saved_bytes += delta
            if not renew_lease(conn, state.token):
                ownership = False
    if not witness_invalidated:
        state.batches += 1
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
) -> tuple[list[tuple[str, str]], str, str, int, bool]:
    """Fetch one bounded chunk of thinking-signature candidates for ``rule``."""
    if rule.strip_all:
        rows = conn.execute(
            text(_PASS_A_STRIP_ALL_SQL),
            {
                "sid": rule.session_id,
                "last_created": last_created,
                "last_id": last_id,
                "limit": SCAN_ROWS,
            },
        ).all()
        if not rows:
            return [], last_created, last_id, last_seq, True
        next_id, next_created = str(rows[-1][0]), str(rows[-1][1])
        items = [(str(row_id), str(content_json)) for row_id, _created, content_json in rows]
        return items, next_created, next_id, last_seq, len(rows) < SCAN_ROWS

    assert rule.strip_before_seq is not None
    rows = conn.execute(
        text(_PASS_A_PRE_COMPACTION_SQL),
        {
            "sid": rule.session_id,
            "before_seq": rule.strip_before_seq,
            "last_seq": last_seq,
            "limit": SCAN_ROWS,
        },
    ).all()
    if not rows:
        return [], last_created, last_id, last_seq, True
    next_seq = int(rows[-1][1])
    items = [(str(row_id), str(content_json)) for row_id, _seq, content_json in rows]
    return items, last_created, last_id, next_seq, len(rows) < SCAN_ROWS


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
                read_conn, cutoff=cutoff, tables=tables, indexes=indexes
            )
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes}


def _flush_cache_baseline_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with engine.begin() as conn:
        reserve_write_lock(conn)
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(messages.c.id, messages.c.session_id, messages.c.content_json).where(messages.c.id.in_(ids))
            ).all()
            for row_id, session_id, content_json in rows:
                stripped = _strip_cache_baselines_from_json(str(content_json))
                if stripped is None:
                    continue
                cache_record, new_json, delta = stripped
                if session_id:
                    session_cache._upsert(conn, str(session_id), cache_record)
                conn.execute(
                    messages.update().where(messages.c.id == row_id).values(content_json=new_json)
                )
                modified += 1
                saved_bytes += delta
        if not renew_lease(conn, state.token):
            ownership = False
    state.batches += 1
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b1_cache_baselines(engine: Engine, state: _RunState) -> dict[str, int]:
    modified_rows = 0
    saved_bytes = 0
    with engine.connect() as read_conn:
        min_rid, max_rid = _rowid_bounds(read_conn, "messages")
    if max_rid <= 0:
        return {"modified_rows": 0, "saved_bytes": 0}
    lo = max(min_rid - 1, 0)
    pending: list[str] = []
    while lo < max_rid and not state.stop_requested():
        hi = min(lo + ROWID_WINDOW, max_rid)
        with engine.connect() as read_conn:
            rows = read_conn.execute(text(_PASS_B1_CACHE_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        lo = hi
        for row_id, _sid, content_json in rows:
            if state.stop_requested():
                break
            if _strip_cache_baselines_from_json(str(content_json)) is None:
                continue
            pending.append(str(row_id))
            if len(pending) >= state.batch_rows:
                m, s = _flush_cache_baseline_batch(engine, pending, state)
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.stop_requested():
                    break
    if pending and not state.stop_requested():
        m, s = _flush_cache_baseline_batch(engine, pending, state)
        modified_rows += m
        saved_bytes += s
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes}


def _flush_skill_catalog_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with engine.begin() as conn:
        reserve_write_lock(conn)
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(
                    agent_events.c.id,
                    agent_events.c.event_type,
                    agent_events.c.visibility,
                    agent_events.c.content_json,
                ).where(agent_events.c.id.in_(ids))
            ).all()
            for row_id, event_type, visibility, content_json in rows:
                if event_type != "skill.catalog_result" or visibility != "trace":
                    continue
                prepared = _prepare_skill_catalog_compaction(str(content_json))
                if prepared is None:
                    continue
                digest, entries_json, new_json, delta = prepared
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
        if not renew_lease(conn, state.token):
            ownership = False
    state.batches += 1
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b2_skill_catalogs(engine: Engine, state: _RunState) -> dict[str, int]:
    modified_rows = 0
    saved_bytes = 0
    last_created = ""
    last_id = ""
    pending: list[str] = []
    while not state.stop_requested():
        with engine.connect() as read_conn:
            rows = read_conn.execute(
                text(_PASS_B2_SKILL_CATALOG_SQL),
                {"last_created": last_created, "last_id": last_id, "limit": SCAN_ROWS},
            ).all()
        if not rows:
            break
        last_id, last_created = str(rows[-1][0]), str(rows[-1][1])
        for row_id, _created, content_json in rows:
            if state.stop_requested():
                break
            if _prepare_skill_catalog_compaction(str(content_json)) is None:
                continue
            pending.append(str(row_id))
            if len(pending) >= state.batch_rows:
                m, s = _flush_skill_catalog_batch(engine, pending, state)
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.stop_requested():
                    break
        if len(rows) < SCAN_ROWS:
            break
    if pending and not state.stop_requested():
        m, s = _flush_skill_catalog_batch(engine, pending, state)
        modified_rows += m
        saved_bytes += s
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes}


def _flush_vault_audit_batch(
    engine: Engine,
    ids: list[str],
    state: _RunState,
) -> tuple[int, int]:
    if not ids:
        return 0, 0
    modified = 0
    saved_bytes = 0
    ownership = True
    with engine.begin() as conn:
        reserve_write_lock(conn)
        if compatibility.permits_compact_writes(conn):
            rows = conn.execute(
                select(vault_audit.c.id, vault_audit.c.event, vault_audit.c.delivery).where(
                    vault_audit.c.id.in_(ids)
                )
            ).all()
            for row_id, event_name, delivery_raw in rows:
                if event_name != "proxied" or not delivery_raw:
                    continue
                extracted = _extract_inline_vault_snapshot(str(delivery_raw))
                if extracted is None:
                    continue
                delivery_dict, snapshot_dict, _ = extracted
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
        if not renew_lease(conn, state.token):
            ownership = False
    state.batches += 1
    if not ownership:
        state.lease_lost = True
    return modified, saved_bytes


def _run_pass_b3_vault_audit(engine: Engine, state: _RunState) -> dict[str, int]:
    modified_rows = 0
    saved_bytes = 0
    with engine.connect() as read_conn:
        min_rid, max_rid = _rowid_bounds(read_conn, "vault_audit")
    if max_rid <= 0:
        return {"modified_rows": 0, "saved_bytes": 0}
    lo = max(min_rid - 1, 0)
    pending: list[str] = []
    while lo < max_rid and not state.stop_requested():
        hi = min(lo + ROWID_WINDOW, max_rid)
        with engine.connect() as read_conn:
            rows = read_conn.execute(text(_PASS_B3_VAULT_ROWID_SQL), {"lo": lo, "hi": hi}).all()
        lo = hi
        for row_id, delivery_raw in rows:
            if state.stop_requested():
                break
            if _extract_inline_vault_snapshot(str(delivery_raw)) is None:
                continue
            pending.append(str(row_id))
            if len(pending) >= state.batch_rows:
                m, s = _flush_vault_audit_batch(engine, pending, state)
                modified_rows += m
                saved_bytes += s
                pending = []
                if state.stop_requested():
                    break
    if pending and not state.stop_requested():
        m, s = _flush_vault_audit_batch(engine, pending, state)
        modified_rows += m
        saved_bytes += s
    return {"modified_rows": modified_rows, "saved_bytes": saved_bytes}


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
        database_bytes = max(stats["database_bytes"], 1)
        _disk_usage = disk_usage or shutil.disk_usage
        try:
            free_bytes = _disk_usage(str(db_path.parent)).free
        except OSError:
            return {"status": "deferred", "reason": "free_space_unknown", "dropped_indexes": [], **stats}
        required = 2 * database_bytes + _wal_size(db_path) + free_space_margin_bytes
        if free_bytes < required:
            return {
                "status": "deferred",
                "reason": "insufficient_free_space",
                "dropped_indexes": [],
                "free_bytes": free_bytes,
                "required_bytes": required,
                **stats,
            }

    before = db_path.stat().st_size if db_path is not None and db_path.exists() else stats["database_bytes"]

    dropped_indexes: list[str] = []
    if orphans:
        allow = set(ORPHAN_LEGACY_INDEXES)
        with engine.begin() as conn:
            verified = _orphan_legacy_indexes_present(conn)
            for name in verified:
                if name in allow:
                    conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{name}"')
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

    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff = _cutoff_moment(days, now=moment)

    if min_run_interval_seconds is not None:
        with engine.connect() as conn:
            last_run = get_last_run(conn)
            if not should_run(conn, now=moment, min_interval_seconds=min_run_interval_seconds):
                return {"status": "throttled", "last_run": last_run}

    with engine.begin() as conn:
        token = try_acquire_lease(conn, now=moment)
    if token is None:
        with engine.connect() as conn:
            last_run = get_last_run(conn)
        return {"status": "busy", "last_run": last_run}

    started = time.monotonic()
    state = _RunState(
        batch_rows=batch_rows,
        max_batches=max_batches,
        token=token,
        cancel_event=cancel_event,
    )
    try:
        if min_run_interval_seconds is not None:
            with engine.connect() as read_conn:
                if not should_run(read_conn, now=moment, min_interval_seconds=min_run_interval_seconds):
                    return {"status": "throttled", "last_run": get_last_run(read_conn)}
        with engine.connect() as read_conn:
            tables = _existing_tables(read_conn)
            indexes = _existing_indexes(read_conn)
            backfill = _compact_backfill_status(read_conn, tables, indexes)
            thinking_rules, fork_watch = _compute_thinking_session_rules(
                read_conn, cutoff=cutoff, tables=tables, indexes=indexes
            )

        thinking_res = _run_pass_a_thinking(
            engine,
            thinking_rules,
            state,
            cutoff=cutoff,
            tables=tables,
            indexes=indexes,
            fork_watch=fork_watch,
        )

        cache_res = {"modified_rows": 0, "saved_bytes": 0}
        skill_res = {"modified_rows": 0, "saved_bytes": 0}
        vault_res = {"modified_rows": 0, "saved_bytes": 0}
        if backfill["eligible"] and not state.stop_requested():
            if "messages" in tables:
                cache_res = _run_pass_b1_cache_baselines(engine, state)
            if backfill["skill_catalog_ready"] and "agent_events" in tables and not state.stop_requested():
                skill_res = _run_pass_b2_skill_catalogs(engine, state)
            if backfill["vault_snapshot_ready"] and "vault_audit" in tables and not state.stop_requested():
                vault_res = _run_pass_b3_vault_audit(engine, state)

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
                "modified_rows": total_modified,
                "saved_bytes": total_saved,
                "categories": categories,
                "compact_backfill_eligible": backfill["eligible"],
                "compact_backfill_skip_reason": backfill["skip_reason"],
            }

        duration_seconds = round(time.monotonic() - started, 3)
        finished = moment + timedelta(seconds=duration_seconds)
        with engine.begin() as conn:
            _write_meta(
                conn,
                SLIM_MARKER_KEY,
                {
                    "finished_at": _iso(finished),
                    "inactive_background_days": days,
                    "modified_rows": total_modified,
                    "saved_bytes": total_saved,
                    "batches": state.batches,
                    "truncated": state.budget_reached,
                    "duration_seconds": duration_seconds,
                },
                now=finished,
            )
            result_marker = get_last_run(conn)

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
        else:
            inc = run_incremental_vacuum(engine, max_pages=INCREMENTAL_VACUUM_PAGES)
            incremental_reclaimed_pages = int(inc.get("reclaimed_pages") or 0)

        return {
            "status": "ok",
            "inactive_background_days": days,
            "cutoff": _iso(cutoff),
            "batches": state.batches,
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
    finally:
        with engine.begin() as conn:
            release_lease(conn, token)


def run_scheduled_online_slim(
    engine: Engine,
    *,
    policy: Any,
    now: Optional[datetime] = None,
    cancel_event: Optional[threading.Event] = None,
    max_batches: int = SCHEDULED_MAX_BATCHES,
) -> dict[str, Any]:
    """Run one bounded, daily-throttled online slimming pass for background maintenance.

    Fails closed when ``policy`` is missing, recovered, disabled, or carries an
    invalid retention window. Never runs offline ``VACUUM`` (``compact=False``).
    """
    validate_max_batches(max_batches)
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
    return run_slim(
        engine,
        inactive_background_days=max(DEFAULT_INACTIVE_BACKGROUND_DAYS, days),
        max_batches=max_batches,
        compact=False,
        now=now,
        cancel_event=cancel_event,
        min_run_interval_seconds=MIN_RUN_INTERVAL_SECONDS,
    )
