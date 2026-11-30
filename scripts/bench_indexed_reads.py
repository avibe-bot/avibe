#!/usr/bin/env python3
"""Reproducible SQLite backend read benchmark & semantic parity harness.

Compares actual captured application SQL (with bound params), EXPLAIN QUERY PLAN,
warm p50/p95 latency, and deterministic semantic parity across a ``--base`` and
``--candidate`` Avibe checkout on byte-for-byte identical synthetic fixtures.

Two separate benchmark modes are supported:

1. ``compare`` (same-row-count benchmark):
   Seeds one canonical synthetic SQLite database at the base schema, copies it
   to isolated base and candidate databases, runs each target's real migrations
   and index bootstrap, and compares all audit target reads/writes:
   - assigned/default/paginated/unread-only/single-session Inbox (``list_inbox_sessions``)
   - ``mark_session_read`` (full, ``until_message_id``, and mark-read tx flow)
   - unread counts with 1 type and 2 types (``unread_counts_by_session``, ``unread_counts``)
   - Harness ``SQLiteBackgroundTaskStore.list_runs_page``
   - Vault audit global, per-secret, and remote-viewer tombstone (``vault_service.list_audit``)
   - Show session events (``ShowSessionEventStore.list`` initial & ``after_id``)
   - ``workbench_sessions_service.derive_session_harness_activities``

   The ``--preset audit`` row counts match ``_tmp/perf-audit-1130/report.md``:
   4,592 sessions, 728,595 messages, 129,992 agent_runs, 69,509 session_turns,
   18,126 run_definitions, 203 show_pages, 889,479 vault_audit, 20,000 show_session_events.

2. ``growth`` (separate scaling series for Inbox and scheduled-owner queries):
   Measures realistic small / medium / large scaling curves independently:
   - ``inbox`` series: 10k / 100k / 1M messages (with realistic proportional sessions & turns)
   - ``scheduled_owner`` series: 10k / 100k / 1M ``run_definitions``

Safety:
- Never reads or copies any real user database; every worker runs with an
  isolated ``AVIBE_HOME`` inside a temporary directory.
- Refuses heavy presets (``audit``, ``medium``, or CI growth scales) on macOS
  unless ``--allow-heavy-local`` is explicitly passed; use ``--preset tiny``
  locally and run full scale on hosted CI.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import random
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants & Presets
# ---------------------------------------------------------------------------

FIXED_EPOCH_TS = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())

WORKSPACE_NOTICE_SESSION_ID = "ses-workspace-notices"
WORKSPACE_NOTICE_SESSION_ANCHOR = "avibe_workspace_notices"
WORKSPACE_NOTICE_UNREAD_METADATA_KEY = "workspace_unread"

BENCH_SCOPES = tuple(f"avibe::project::proj_bench_{i:02d}" for i in range(8))
ASSIGNED_SCOPES = BENCH_SCOPES[:3]
BOT_HANDLES = ("bench_main", "bench_product")
BOT_SESSION_IDS = tuple(f"ses_{h}" for h in BOT_HANDLES)
REMOVED_BOT_HANDLE = "bench_removed"
REMOVED_BOT_SESSION_ID = f"ses_{REMOVED_BOT_HANDLE}"

HOT_INBOX_SESSION_ID = "ses_bench_hot_inbox"
MARK_READ_SESSION_ID = "ses_bench_mark_read"
HARNESS_SESSION_ID = "ses_bench_harness"
ARCHIVED_OWNER_SESSION_ID = "ses_bench_archived_owner"
OTHER_OWNER_SESSION_ID = "ses_bench_other_owner"
HOT_SHOW_SESSION_ID = "ses_bench_hot_show"

TARGET_VAULT_SECRET = "SYNTH_SECRET_03"
DELETED_VAULT_SECRET = "SYNTH_DELETED_00"


@dataclasses.dataclass(frozen=True)
class SeedSpec:
    sessions: int
    messages: int
    turns: int
    runs: int
    definitions: int
    vault_audit: int
    show_pages: int
    show_events: int
    hot_show_events: int
    long_conv_messages: int
    seed: int = 20261130
    seed_extra_tables: bool = False
    agent_events: int = 0
    search_documents: int = 0

    def is_heavy(self) -> bool:
        return (
            self.messages > 5_000
            or self.vault_audit > 5_000
            or self.runs > 5_000
            or self.definitions > 5_000
            or self.show_events > 5_000
        )


COMPARE_PRESETS: dict[str, SeedSpec] = {
    "tiny": SeedSpec(
        sessions=70,
        messages=640,
        turns=60,
        runs=220,
        definitions=160,
        vault_audit=600,
        show_pages=12,
        show_events=120,
        hot_show_events=40,
        long_conv_messages=40,
    ),
    "medium": SeedSpec(
        sessions=500,
        messages=50_000,
        turns=5_000,
        runs=20_000,
        definitions=5_000,
        vault_audit=50_000,
        show_pages=50,
        show_events=2_000,
        hot_show_events=600,
        long_conv_messages=300,
    ),
    # Exact owner-scale counts from _tmp/perf-audit-1130/report.md
    "audit": SeedSpec(
        sessions=4_592,
        messages=728_595,
        turns=69_509,
        runs=129_992,
        definitions=18_126,
        vault_audit=889_479,
        show_pages=203,
        show_events=20_000,
        hot_show_events=4_000,
        long_conv_messages=500,
    ),
}

GROWTH_PRESETS: dict[str, list[tuple[str, int]]] = {
    "tiny": [("small", 240), ("medium", 480), ("large", 960)],
    "ci": [("small", 10_000), ("medium", 100_000), ("large", 1_000_000)],
}


# ---------------------------------------------------------------------------
# Fast deterministic ISO timestamp formatting (no per-row strftime overhead)
# ---------------------------------------------------------------------------

_DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_DAY_STR_CACHE: dict[int, str] = {}


def _iso_from_epoch_us(epoch_seconds: int, micros: int = 0) -> str:
    day_index, rem = divmod(epoch_seconds, 86400)
    day_prefix = _DAY_STR_CACHE.get(day_index)
    if day_prefix is None:
        dt = datetime.fromtimestamp(day_index * 86400, tz=timezone.utc)
        day_prefix = f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T"
        _DAY_STR_CACHE[day_index] = day_prefix
    hour, rem = divmod(rem, 3600)
    minute, second = divmod(rem, 60)
    return f"{day_prefix}{hour:02d}:{minute:02d}:{second:02d}.{micros:06d}Z"


# ---------------------------------------------------------------------------
# Stats & Plan Analysis Helpers
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile (q in [0, 100])."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def summarize_timings(samples_ms: Sequence[float]) -> dict[str, float | int]:
    if not samples_ms:
        return {"n": 0, "min_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "mean_ms": 0.0, "max_ms": 0.0}
    return {
        "n": len(samples_ms),
        "min_ms": round(min(samples_ms), 4),
        "p50_ms": round(percentile(samples_ms, 50.0), 4),
        "p95_ms": round(percentile(samples_ms, 95.0), 4),
        "mean_ms": round(statistics.fmean(samples_ms), 4),
        "max_ms": round(max(samples_ms), 4),
    }


def analyze_explain_lines(lines: Sequence[str]) -> dict[str, Any]:
    flags: list[str] = []
    table_scans: list[str] = []
    index_scans: list[str] = []
    temp_btrees: list[str] = []
    multi_index_or = False
    correlated_subqueries = 0

    for line in lines:
        upper = line.upper()
        if "SCAN " in upper and "SEARCH " not in upper:
            if "USING INDEX" in upper or "USING COVERING INDEX" in upper:
                index_scans.append(line.strip())
            else:
                table_scans.append(line.strip())
        if "USE TEMP B-TREE" in upper:
            temp_btrees.append(line.strip())
        if "MULTI-INDEX OR" in upper:
            multi_index_or = True
        if "CORRELATED SCALAR SUBQUERY" in upper or "CORRELATED LIST SUBQUERY" in upper:
            correlated_subqueries += 1

    if table_scans:
        flags.append(f"TABLE_SCAN({len(table_scans)})")
    if index_scans:
        flags.append(f"INDEX_SCAN({len(index_scans)})")
    if temp_btrees:
        flags.append(f"TEMP_BTREE({len(temp_btrees)})")
    if multi_index_or:
        flags.append("MULTI_INDEX_OR")
    if correlated_subqueries:
        flags.append(f"CORRELATED_SUBQUERY({correlated_subqueries})")

    return {
        "flags": flags,
        "table_scan_count": len(table_scans),
        "index_scan_count": len(index_scans),
        "scan_count": len(table_scans) + len(index_scans),
        "temp_btree_count": len(temp_btrees),
        "multi_index_or": multi_index_or,
        "correlated_subqueries": correlated_subqueries,
    }


def normalize_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [normalize_json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): normalize_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return repr(value)


def normalize_sql_whitespace(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def compute_parity_diff(base_val: Any, cand_val: Any, path: str = "$", max_diffs: int = 10) -> list[str]:
    diffs: list[str] = []

    def _walk(a: Any, b: Any, p: str) -> None:
        if len(diffs) >= max_diffs:
            return
        if type(a) is not type(b):
            diffs.append(f"{p}: type {type(a).__name__} != {type(b).__name__} ({a!r} vs {b!r})")
            return
        if isinstance(a, dict):
            ak, bk = set(a.keys()), set(b.keys())
            if ak != bk:
                only_a = sorted(ak - bk)
                only_b = sorted(bk - ak)
                diffs.append(f"{p}: keys differ base_only={only_a[:5]} cand_only={only_b[:5]}")
            for k in sorted(ak & bk):
                _walk(a[k], b[k], f"{p}.{k}")
        elif isinstance(a, list):
            if len(a) != len(b):
                diffs.append(f"{p}: len {len(a)} != {len(b)}")
            for idx in range(min(len(a), len(b))):
                _walk(a[idx], b[idx], f"{p}[{idx}]")
                if len(diffs) >= max_diffs:
                    return
        else:
            if a != b:
                diffs.append(f"{p}: {a!r} != {b!r}")

    _walk(base_val, cand_val, path)
    return diffs


# ---------------------------------------------------------------------------
# Deterministic Synthetic Database Seeder
# ---------------------------------------------------------------------------


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _insert_rows(conn: sqlite3.Connection, table: str, keys: Sequence[str], rows: Iterable[tuple[Any, ...]], batch_size: int = 10_000) -> int:
    col_sql = ",".join(keys)
    ph_sql = ",".join("?" for _ in keys)
    sql = f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES ({ph_sql})"
    total = 0
    buf: list[tuple[Any, ...]] = []
    for row in rows:
        buf.append(row)
        if len(buf) >= batch_size:
            conn.executemany(sql, buf)
            total += len(buf)
            buf.clear()
    if buf:
        conn.executemany(sql, buf)
        total += len(buf)
    return total


def seed_synthetic_db(db_path: Path, spec: SeedSpec) -> dict[str, Any]:
    """Populate an already-migrated SQLite DB with deterministic realistic data.

    Deliberately does NOT run ``ANALYZE`` so the base DB reproduces the audit's
    real-world ``no sqlite_stat1`` planner baseline; if the candidate's migration
    runs ``ANALYZE`` or adds indexes, that happens inside the candidate worker.
    """
    t0 = time.monotonic()
    rng = random.Random(spec.seed)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")

    base_ts = FIXED_EPOCH_TS

    # 1. scopes
    scope_cols = _table_columns(conn, "scopes")
    scope_keys = [
        k for k in (
            "id", "platform", "scope_type", "native_id", "display_name",
            "is_private", "supports_threads", "metadata_json",
            "first_seen_at", "last_seen_at", "updated_at",
        )
        if k in scope_cols
    ]
    scope_rows = []
    for idx, sc_id in enumerate(BENCH_SCOPES):
        native_id = f"proj_bench_{idx:02d}"
        row_map = {
            "id": sc_id,
            "platform": "avibe",
            "scope_type": "project",
            "native_id": native_id,
            "display_name": f"Benchmark Project {idx:02d}",
            "is_private": 0,
            "supports_threads": 1,
            "metadata_json": "{}",
            "first_seen_at": _iso_from_epoch_us(base_ts - 90 * 86400),
            "last_seen_at": _iso_from_epoch_us(base_ts),
            "updated_at": _iso_from_epoch_us(base_ts),
        }
        scope_rows.append(tuple(row_map[k] for k in scope_keys))
    _insert_rows(conn, "scopes", scope_keys, scope_rows)

    # 2. agents (2 active Bots, 1 removed Bot, 1 default Agent)
    agent_cols = _table_columns(conn, "agents")
    if agent_cols:
        agent_keys = [
            k for k in (
                "id", "name", "display_name", "backend", "variant", "enabled",
                "metadata_json", "created_at", "updated_at", "archived_at",
            )
            if k in agent_cols
        ]
        ts_90d = _iso_from_epoch_us(base_ts - 90 * 86400)
        ts_now = _iso_from_epoch_us(base_ts)
        agent_defs = [
            ("agt_vibey", "vibey", "Vibey", "vibey", "default", 1, "{}", None),
            (
                "agt_bot_main", "bot_main", "Main Bot", "vibey", "default", 1,
                json.dumps({"bot": {"handle": BOT_HANDLES[0], "removed_at": None}}), None,
            ),
            (
                "agt_bot_product", "bot_product", "Product Bot", "vibey", "default", 1,
                json.dumps({"bot": {"handle": BOT_HANDLES[1], "removed_at": None}}), None,
            ),
            (
                "agt_bot_removed", "bot_removed", "Removed Bot", "vibey", "default", 1,
                json.dumps({"bot": {"handle": REMOVED_BOT_HANDLE, "removed_at": ts_now}}), None,
            ),
        ]
        agent_rows = []
        for aid, name, dname, backend, variant, enabled, meta, archived_at in agent_defs:
            rmap = {
                "id": aid,
                "name": name,
                "display_name": dname,
                "backend": backend,
                "variant": variant,
                "enabled": enabled,
                "metadata_json": meta,
                "created_at": ts_90d,
                "updated_at": ts_now,
                "archived_at": archived_at,
            }
            agent_rows.append(tuple(rmap[k] for k in agent_keys))
        _insert_rows(conn, "agents", agent_keys, agent_rows)

    # 3. agent_sessions
    sess_cols = _table_columns(conn, "agent_sessions")
    sess_keys = [
        k for k in (
            "id", "scope_id", "agent_id", "agent_name", "agent_backend", "agent_variant",
            "session_anchor", "workdir", "native_session_id", "title", "status",
            "visibility", "pinned", "agent_status", "metadata_json",
            "created_at", "updated_at", "last_active_at",
        )
        if k in sess_cols
    ]

    total_sessions = max(12, spec.sessions)
    reserved_sessions: list[tuple[str, str | None, str, str, str, str, str]] = [
        # (id, scope_id, anchor, title, status, visibility, metadata_json)
        (
            WORKSPACE_NOTICE_SESSION_ID, None, WORKSPACE_NOTICE_SESSION_ANCHOR,
            "Workspace Notices", "active", "system",
            json.dumps({"workspace_notice_session": True}),
        ),
        (BOT_SESSION_IDS[0], None, "anchor_bot_main", "Main Bot", "active", "foreground", "{}"),
        (BOT_SESSION_IDS[1], None, "anchor_bot_product", "Product Bot", "active", "foreground", "{}"),
        (REMOVED_BOT_SESSION_ID, None, "anchor_bot_removed", "Removed Bot", "active", "foreground", "{}"),
        (HOT_INBOX_SESSION_ID, BENCH_SCOPES[0], "anchor_hot_inbox", "Hot Inbox Conversation", "active", "foreground", "{}"),
        (MARK_READ_SESSION_ID, BENCH_SCOPES[0], "anchor_mark_read", "Mark Read Target Session", "active", "foreground", "{}"),
        (HARNESS_SESSION_ID, BENCH_SCOPES[1], "anchor_harness", "Harness Activities Session", "active", "foreground", "{}"),
        (ARCHIVED_OWNER_SESSION_ID, BENCH_SCOPES[1], "anchor_archived_owner", "Archived Task Owner", "archived", "foreground", "{}"),
        (OTHER_OWNER_SESSION_ID, BENCH_SCOPES[2], "anchor_other_owner", "Other Active Task Owner", "active", "foreground", "{}"),
        (HOT_SHOW_SESSION_ID, BENCH_SCOPES[0], "anchor_hot_show", "Hot Show Page Session", "active", "foreground", "{}"),
    ]

    all_session_ids: list[str] = []
    active_fg_session_ids: list[str] = []
    archived_session_ids: list[str] = []
    background_session_ids: list[str] = []
    session_scope_map: dict[str, str | None] = {}

    def _gen_session_rows() -> Iterable[tuple[Any, ...]]:
        for idx, (sid, sc_id, anchor, title, status, vis, meta) in enumerate(reserved_sessions):
            all_session_ids.append(sid)
            session_scope_map[sid] = sc_id
            if status == "archived":
                archived_session_ids.append(sid)
            elif vis == "foreground":
                active_fg_session_ids.append(sid)
            created = _iso_from_epoch_us(base_ts - 80 * 86400 + idx * 600)
            active = _iso_from_epoch_us(base_ts - idx * 120)
            rmap = {
                "id": sid,
                "scope_id": sc_id,
                "agent_id": "agt_vibey",
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "agent_variant": "default",
                "session_anchor": anchor,
                "workdir": "/tmp/bench",
                "native_session_id": f"nat_{sid}",
                "title": title,
                "status": status,
                "visibility": vis,
                "pinned": 1 if idx == 4 else 0,
                "agent_status": "idle",
                "metadata_json": meta,
                "created_at": created,
                "updated_at": active,
                "last_active_at": active,
            }
            yield tuple(rmap[k] for k in sess_keys)

        generic_count = max(0, total_sessions - len(reserved_sessions))
        for i in range(generic_count):
            sid = f"ses_bench_{i:06d}"
            # ~20% archived; among non-archived ~30% background, ~70% foreground
            is_archived = (i % 5 == 4)
            status = "archived" if is_archived else "active"
            vis = "background" if (not is_archived and i % 10 in (2, 5, 8)) else "foreground"
            # ~5% unplaced (scope_id=None), rest distributed across BENCH_SCOPES
            sc_id = None if (i % 20 == 19) else BENCH_SCOPES[i % len(BENCH_SCOPES)]
            all_session_ids.append(sid)
            session_scope_map[sid] = sc_id
            if is_archived:
                archived_session_ids.append(sid)
            elif vis == "background":
                background_session_ids.append(sid)
            else:
                active_fg_session_ids.append(sid)
            created = _iso_from_epoch_us(base_ts - 90 * 86400 + (i * 1500) % (85 * 86400))
            active = _iso_from_epoch_us(base_ts - (i * 173) % (60 * 86400))
            rmap = {
                "id": sid,
                "scope_id": sc_id,
                "agent_id": "agt_vibey",
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "agent_variant": "default",
                "session_anchor": f"anc_bench_{i:06d}",
                "workdir": "/tmp/bench",
                "native_session_id": f"nat_bench_{i:06d}",
                "title": f"Bench Session {i:05d} topic_{i % 37}",
                "status": status,
                "visibility": vis,
                "pinned": 0,
                "agent_status": "idle",
                "metadata_json": "{}",
                "created_at": created,
                "updated_at": active,
                "last_active_at": active,
            }
            yield tuple(rmap[k] for k in sess_keys)

    seeded_sessions = _insert_rows(conn, "agent_sessions", sess_keys, _gen_session_rows())

    # 4. messages
    msg_cols = _table_columns(conn, "messages")
    msg_keys = [
        k for k in (
            "id", "scope_id", "session_id", "platform", "author", "type", "source",
            "content_text", "content_json", "metadata_json",
            "created_at", "updated_at", "delivered_at", "read_at",
        )
        if k in msg_cols
    ]

    msg_counter = 0
    mark_read_unread_ids: list[str] = []
    # Track a few user/harness message IDs per recent session to wire into session_turns/deliveries
    turn_candidate_msgs: list[tuple[str, str, str]] = []  # (msg_id, sid, created_iso)

    def _make_msg_tuple(
        sid: str | None,
        platform: str,
        author: str,
        mtype: str,
        source: str,
        created_iso: str,
        delivered_iso: str | None,
        read_iso: str | None,
        text: str,
        meta_json: str = "{}",
    ) -> tuple[Any, ...]:
        nonlocal msg_counter
        msg_counter += 1
        mid = f"msg_b_{msg_counter:09d}"
        sc_id = session_scope_map.get(sid) if sid is not None else None
        rmap = {
            "id": mid,
            "scope_id": sc_id,
            "session_id": sid,
            "platform": platform,
            "author": author,
            "type": mtype,
            "source": source,
            "content_text": text,
            "content_json": '{"text":"' + text.replace('"', "'") + '"}',
            "metadata_json": meta_json,
            "created_at": created_iso,
            "updated_at": created_iso,
            "delivered_at": delivered_iso,
            "read_at": read_iso,
        }
        return tuple(rmap[k] for k in msg_keys)

    def _gen_message_rows() -> Iterable[tuple[Any, ...]]:
        # (a) Workspace notice messages (3 unread with workspace_unread=1, 2 without, 2 read)
        notice_unread_meta = json.dumps({WORKSPACE_NOTICE_UNREAD_METADATA_KEY: 1})
        for j in range(7):
            ts = _iso_from_epoch_us(base_ts - (100 - j * 10))
            if j < 3:
                yield _make_msg_tuple(
                    WORKSPACE_NOTICE_SESSION_ID, "avibe", "agent", "notify", "agent",
                    ts, ts, None, f"Workspace notice unread #{j}", notice_unread_meta,
                )
            elif j < 5:
                yield _make_msg_tuple(
                    WORKSPACE_NOTICE_SESSION_ID, "avibe", "agent", "notify", "agent",
                    ts, ts, None, f"Workspace notice silent #{j}", "{}",
                )
            else:
                yield _make_msg_tuple(
                    WORKSPACE_NOTICE_SESSION_ID, "avibe", "agent", "notify", "agent",
                    ts, ts, ts, f"Workspace notice read #{j}", notice_unread_meta,
                )

        # (b) Dedicated MARK_READ_SESSION_ID: 10 read history + 10 unread result + 2 unread error
        for j in range(22):
            # Include a deliberate timestamp tie on j in (14, 15) to test anchor tie-break
            sec_offset = 600 - (14 if j == 15 else j) * 15
            ts = _iso_from_epoch_us(base_ts - sec_offset, micros=0)
            is_user = (j < 10 and j % 2 == 0)
            if j < 10:
                mtype = "user" if is_user else "result"
                author = "user" if is_user else "agent"
                read_at = ts
            elif j < 20:
                mtype, author, read_at = "result", "agent", None
            else:
                mtype, author, read_at = "error", "agent", None
            row = _make_msg_tuple(
                MARK_READ_SESSION_ID, "avibe", author, mtype,
                "web" if author == "user" else "agent",
                ts, ts, read_at, f"Mark-read bench msg {j}",
            )
            if read_at is None:
                mark_read_unread_ids.append(row[0])
            yield row

        # (c) Dedicated HOT_INBOX_SESSION_ID long conversation
        long_n = min(spec.long_conv_messages, max(20, spec.messages // 4))
        for j in range(long_n):
            ts = _iso_from_epoch_us(base_ts - (long_n - j) * 45)
            is_user = (j % 2 == 0)
            author = "user" if is_user else "agent"
            mtype = "user" if is_user else "result"
            read_at = None if (not is_user and j >= long_n - 4) else ts
            row = _make_msg_tuple(
                HOT_INBOX_SESSION_ID, "avibe", author, mtype,
                "web" if is_user else "agent",
                ts, ts, read_at, f"Hot inbox conversation message #{j}",
            )
            if is_user and len(turn_candidate_msgs) < spec.turns:
                turn_candidate_msgs.append((row[0], HOT_INBOX_SESSION_ID, ts))
            yield row

        # (d) Bot sessions (active + removed) so inbox category & hidden_session_ids are exercised
        for b_idx, bsid in enumerate((*BOT_SESSION_IDS, REMOVED_BOT_SESSION_ID)):
            for j in range(6):
                ts = _iso_from_epoch_us(base_ts - 500 - b_idx * 60 + j * 10)
                is_user = (j % 2 == 0)
                read_at = None if (not is_user and j == 5) else ts
                yield _make_msg_tuple(
                    bsid, "avibe", "user" if is_user else "agent",
                    "user" if is_user else "result",
                    "web" if is_user else "agent",
                    ts, ts, read_at, f"Bot {bsid} msg #{j}",
                )

        # (e) Ensure archived & background sessions have unread rows (must be excluded by unread_counts!)
        for sid in archived_session_ids[:4]:
            ts = _iso_from_epoch_us(base_ts - 300)
            yield _make_msg_tuple(sid, "avibe", "agent", "result", "agent", ts, ts, None, "Archived unread")
        for sid in background_session_ids[:4]:
            ts = _iso_from_epoch_us(base_ts - 280)
            yield _make_msg_tuple(sid, "avibe", "agent", "result", "agent", ts, ts, None, "Background unread")

        # (f) Guarantee every active foreground session (except ~5% user-only) has at least 1 user + 1 result
        #     so Inbox pagination covers realistic cardinality across sessions.
        generic_fg = [s for s in active_fg_session_ids if s.startswith("ses_bench_0")]
        # Unread active sessions: up to 35 sessions get 1-3 unread results + a few unread errors
        unread_active_set = set(generic_fg[:35])
        # Leave ~5% user-only (no agent reply -> excluded from inbox)
        user_only_cutoff = max(1, len(generic_fg) // 20)
        user_only_set = set(generic_fg[-user_only_cutoff:]) if len(generic_fg) > 20 else set()

        for s_idx, sid in enumerate(generic_fg):
            # Base timestamps spread monotonically descending so top-30 ordering is well-defined,
            # with intentional timestamp ties every 15th session to verify session_id tie-break.
            t_slot = (s_idx // 15) * 15 if (s_idx % 15 == 1) else s_idx
            t_user = _iso_from_epoch_us(base_ts - 1000 - t_slot * 30 - 5)
            t_res = _iso_from_epoch_us(base_ts - 1000 - t_slot * 30)
            row_u = _make_msg_tuple(sid, "avibe", "user", "user", "web", t_user, t_user, t_user, f"Prompt for {sid}")
            if len(turn_candidate_msgs) < spec.turns:
                turn_candidate_msgs.append((row_u[0], sid, t_user))
            yield row_u
            if sid not in user_only_set:
                is_unread = sid in unread_active_set
                yield _make_msg_tuple(
                    sid, "avibe", "agent", "result", "agent",
                    t_res, t_res, None if is_unread else t_res, f"Reply for {sid}",
                )
                if is_unread and (s_idx % 4 == 0):
                    # Also add an unread 'error' message so unread_2_types != unread_1_type!
                    t_err = _iso_from_epoch_us(base_ts - 990 - t_slot * 30)
                    yield _make_msg_tuple(
                        sid, "avibe", "agent", "error", "agent",
                        t_err, t_err, None, f"Unread error for {sid}",
                    )
                elif (not is_unread) and (s_idx in (36, 37)):
                    # Error-only unread sessions so len(unread_2_types) > len(unread_1_type)!
                    t_err = _iso_from_epoch_us(base_ts - 985 - t_slot * 30)
                    yield _make_msg_tuple(
                        sid, "avibe", "agent", "error", "agent",
                        t_err, t_err, None, f"Error-only unread for {sid}",
                    )
                # For a few recent sessions, add a newer user input after the result to test replied=True
                if s_idx < 12 and s_idx % 3 == 0:
                    t_follow = _iso_from_epoch_us(base_ts - 900 - t_slot * 30)
                    row_f = _make_msg_tuple(
                        sid, "avibe", "user", "user", "web",
                        t_follow, t_follow, t_follow, f"Follow-up awaiting agent {sid}",
                    )
                    if len(turn_candidate_msgs) < spec.turns:
                        turn_candidate_msgs.append((row_f[0], sid, t_follow))
                    yield row_f

        # (g) Bulk remaining messages up to exact spec.messages count
        remaining = max(0, spec.messages - msg_counter)
        # Pool of sessions excluding user-only sessions so user-only stays user-only
        pool = [s for s in all_session_ids if s not in user_only_set and s != WORKSPACE_NOTICE_SESSION_ID]
        pool_len = len(pool)
        # Pre-built realistic type cycle (length 50):
        # 21 user (42%), 19 result (38%), 5 assistant (10%), 2 notify (4%), 2 error (4%), 1 harness (2%)
        type_cycle = (
            [("user", "user", "web")] * 21
            + [("agent", "result", "agent")] * 19
            + [("agent", "assistant", "agent")] * 5
            + [("agent", "notify", "agent")] * 2
            + [("agent", "error", "agent")] * 2
            + [("harness", "harness", "harness")] * 1
        )
        cycle_len = len(type_cycle)
        span_seconds = 80 * 86400
        start_epoch = base_ts - 85 * 86400

        for k in range(remaining):
            sid = pool[k % pool_len]
            author, mtype, source = type_cycle[k % cycle_len]
            # ~2% non-avibe platform rows
            platform = "slack" if (k % 50 == 49) else "avibe"
            ts_sec = start_epoch + (k * span_seconds) // max(1, remaining)
            ts = _iso_from_epoch_us(ts_sec, micros=(k % 1000) * 1000)
            # ~5% rows have delivered_at slightly after created_at
            delivered = _iso_from_epoch_us(ts_sec + 2, micros=0) if (k % 20 == 7) else ts
            # Historical messages are read (read_at set); keep unread sparse & realistic
            row = _make_msg_tuple(
                sid, platform, author, mtype, source, ts, delivered, ts,
                f"History {mtype} #{k}",
            )
            if author in ("user", "harness") and len(turn_candidate_msgs) < spec.turns:
                turn_candidate_msgs.append((row[0], sid, ts))
            yield row

    seeded_messages = _insert_rows(conn, "messages", msg_keys, _gen_message_rows())

    # 5. session_turns & message_deliveries
    turn_cols = _table_columns(conn, "session_turns")
    deliv_cols = _table_columns(conn, "message_deliveries")
    seeded_turns = 0
    seeded_deliveries = 0
    if turn_cols and deliv_cols and spec.turns > 0:
        turn_keys = [
            k for k in (
                "id", "session_id", "initial_delivery_id", "state", "backend",
                "start_attempt_id", "start_receipt_outcome", "dispatch_text", "dispatch_sha256",
                "terminal_outcome", "created_at", "updated_at", "started_at", "terminal_at",
            )
            if k in turn_cols
        ]
        deliv_keys = [
            k for k in (
                "id", "session_id", "message_id", "priority", "state",
                "snapshot_sha256", "dispatch_sha256", "turn_id", "turn_role",
                "turn_position", "submitted_at", "updated_at", "materialized_at",
            )
            if k in deliv_cols
        ]

        # Build exactly spec.turns turns + deliveries; link available candidate messages first
        actual_turns = spec.turns
        dummy_sha = "0" * 64

        def _gen_deliveries() -> Iterable[tuple[Any, ...]]:
            for i in range(actual_turns):
                did = f"dlv_bench_{i:07d}"
                tid = f"trn_bench_{i:07d}"
                if i < len(turn_candidate_msgs):
                    mid, sid, ts = turn_candidate_msgs[i]
                else:
                    mid = None
                    sid = all_session_ids[i % len(all_session_ids)]
                    ts = _iso_from_epoch_us(base_ts - 60 * 86400 + i * 30)
                rmap = {
                    "id": did,
                    "session_id": sid,
                    "message_id": mid,
                    "priority": "p1",
                    "state": "accepted",
                    "snapshot_sha256": dummy_sha,
                    "dispatch_sha256": dummy_sha,
                    "turn_id": tid,
                    "turn_role": "initial",
                    "turn_position": 1,
                    "submitted_at": ts,
                    "updated_at": ts,
                    "materialized_at": ts,
                }
                yield tuple(rmap[k] for k in deliv_keys)

        def _gen_turns() -> Iterable[tuple[Any, ...]]:
            active_turn_sessions: set[str] = set()
            for i in range(actual_turns):
                did = f"dlv_bench_{i:07d}"
                tid = f"trn_bench_{i:07d}"
                if i < len(turn_candidate_msgs):
                    _mid, sid, ts = turn_candidate_msgs[i]
                else:
                    sid = all_session_ids[i % len(all_session_ids)]
                    ts = _iso_from_epoch_us(base_ts - 60 * 86400 + i * 30)
                # Keep at most 1 active turn per session (uq_session_turns_live_session)
                is_active = (len(active_turn_sessions) < 4 and sid not in active_turn_sessions and i % 3 == 0)
                if is_active:
                    active_turn_sessions.add(sid)
                state = "active" if is_active else "terminal"
                outcome = None if is_active else "completed"
                term_at = None if is_active else ts
                rmap = {
                    "id": tid,
                    "session_id": sid,
                    "initial_delivery_id": did,
                    "state": state,
                    "backend": "vibey",
                    "start_attempt_id": f"att_bench_{i:07d}",
                    "start_receipt_outcome": "accepted",
                    "dispatch_text": f"Dispatch {i}",
                    "dispatch_sha256": dummy_sha,
                    "terminal_outcome": outcome,
                    "created_at": ts,
                    "updated_at": ts,
                    "started_at": ts,
                    "terminal_at": term_at,
                }
                yield tuple(rmap[k] for k in turn_keys)

        seeded_deliveries = _insert_rows(conn, "message_deliveries", deliv_keys, _gen_deliveries())
        seeded_turns = _insert_rows(conn, "session_turns", turn_keys, _gen_turns())

    # 6. agent_runs (seeded before run_definitions so delegated watches can point at parent run IDs)
    run_cols = _table_columns(conn, "agent_runs")
    run_keys = [
        k for k in (
            "id", "definition_id", "run_type", "status", "source_kind", "source_actor",
            "agent_name", "agent_backend", "session_id", "prompt", "message",
            "callback_session_id", "callback_status", "cancel_requested",
            "created_at", "started_at", "completed_at", "updated_at", "metadata_json",
        )
        if k in run_cols
    ]

    delegated_parent_run_ids = ("run_bench_del_parent_0", "run_bench_del_parent_1")

    def _gen_run_rows() -> Iterable[tuple[Any, ...]]:
        # 2 completed parent runs dispatched by HARNESS_SESSION_ID (for delegated watches)
        for idx, rid in enumerate(delegated_parent_run_ids):
            ts = _iso_from_epoch_us(base_ts - 3600 + idx * 10)
            rmap = {
                "id": rid,
                "definition_id": None,
                "run_type": "agent_run",
                "status": "succeeded",
                "source_kind": "agent",
                "source_actor": HARNESS_SESSION_ID,
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "session_id": HOT_INBOX_SESSION_ID,
                "prompt": f"Delegated parent run {idx}",
                "message": f"Delegated parent message {idx}",
                "callback_session_id": HARNESS_SESSION_ID,
                "callback_status": "sent",
                "cancel_requested": 0,
                "created_at": ts,
                "started_at": ts,
                "completed_at": ts,
                "updated_at": ts,
                "metadata_json": "{}",
            }
            yield tuple(rmap[k] for k in run_keys)

        # 3 active delegated runs for HARNESS_SESSION_ID (pending callback)
        for idx in range(3):
            ts = _iso_from_epoch_us(base_ts - 120 + idx * 5)
            rmap = {
                "id": f"run_bench_active_del_{idx}",
                "definition_id": None,
                "run_type": "agent_run",
                "status": "running" if idx < 2 else "queued",
                "source_kind": "agent",
                "source_actor": HARNESS_SESSION_ID,
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "session_id": OTHER_OWNER_SESSION_ID,
                "prompt": f"Active delegated task {idx}",
                "message": f"Active delegated msg {idx}",
                "callback_session_id": HARNESS_SESSION_ID,
                "callback_status": "pending",
                "cancel_requested": 0,
                "created_at": ts,
                "started_at": ts if idx < 2 else None,
                "completed_at": None,
                "updated_at": ts,
                "metadata_json": json.dumps({"callback_mode": "result" if idx != 2 else "failure"}),
            }
            yield tuple(rmap[k] for k in run_keys)

        bulk_runs = max(0, spec.runs - 5)
        run_type_cycle = (
            ["agent_run"] * 13 + ["scheduled"] * 4 + ["watch"] * 2 + ["watch_runtime"] * 1
        )
        sess_pool = all_session_ids[: min(500, len(all_session_ids))]
        sess_pool_len = len(sess_pool)
        span_sec = 75 * 86400
        start_sec = base_ts - 75 * 86400

        for i in range(bulk_runs):
            rtype = run_type_cycle[i % 20]
            # Intentional timestamp ties in top-200 newest rows to test (created_at DESC, id DESC) parity
            if i >= bulk_runs - 200 and (i % 5 == 1):
                t_idx = i - 1
            else:
                t_idx = i
            ts_sec = start_sec + (t_idx * span_sec) // max(1, bulk_runs)
            ts = _iso_from_epoch_us(ts_sec)
            if i % 50 == 49:
                status = "canceled"
            elif i % 16 == 15:
                status = "failed"
            else:
                status = "succeeded"
            sid = sess_pool[i % sess_pool_len]
            rmap = {
                "id": f"run_bench_{i:07d}",
                "definition_id": f"def_bench_{(i % max(1, spec.definitions)):07d}" if rtype in ("scheduled", "watch") else None,
                "run_type": rtype,
                "status": status,
                "source_kind": "scheduler" if rtype == "scheduled" else ("watch" if rtype == "watch" else "agent"),
                "source_actor": sess_pool[(i + 1) % sess_pool_len] if rtype == "agent_run" else None,
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "session_id": sid,
                "prompt": f"Run prompt {i}",
                "message": f"Run message {i}",
                "callback_session_id": None,
                "callback_status": None,
                "cancel_requested": 0,
                "created_at": ts,
                "started_at": ts,
                "completed_at": ts,
                "updated_at": ts,
                "metadata_json": "{}",
            }
            yield tuple(rmap[k] for k in run_keys)

    seeded_runs = _insert_rows(conn, "agent_runs", run_keys, _gen_run_rows())

    # 7. run_definitions
    def_cols = _table_columns(conn, "run_definitions")
    def_keys = [
        k for k in (
            "id", "definition_type", "name", "agent_name", "session_id",
            "prompt", "message", "schedule_type", "cron", "enabled",
            "deleted_at", "created_at", "updated_at", "retired_at",
            "retirement_reason", "metadata_json",
        )
        if k in def_cols
    ]

    def _gen_def_rows() -> Iterable[tuple[Any, ...]]:
        # Targeted definitions for HARNESS_SESSION_ID covering EVERY semantic branch:
        special_defs = [
            # 3 live watches directly on HARNESS_SESSION_ID
            (
                "def_spec_w_0", "watch", "CI watch 0", HARNESS_SESSION_ID, None, None, None, 1, None, None, None, "{}",
            ),
            (
                "def_spec_w_1", "watch", "PR review watch 1", HARNESS_SESSION_ID, None, None, None, 1, None, None, None, "{}",
            ),
            (
                "def_spec_w_2", "watch", "Release watch 2", HARNESS_SESSION_ID, None, None, None, 1, None, None, None, "{}",
            ),
            # 3 live scheduled tasks owned via provenance (bound to a DIFFERENT session_id!)
            (
                "def_spec_s_prov_0", "scheduled", "Prov task 0", OTHER_OWNER_SESSION_ID, "Check build", None, "cron", 1, None, None, None,
                json.dumps({"created_by": {"caller": {"session_id": HARNESS_SESSION_ID}}}),
            ),
            (
                "def_spec_s_prov_1", "scheduled", "Prov task 1", None, "Check metrics", None, "once", 1, None, None, None,
                json.dumps({"created_by": {"caller": {"session_id": HARNESS_SESSION_ID}}}),
            ),
            (
                "def_spec_s_prov_2", "scheduled", "Prov task 2", HOT_INBOX_SESSION_ID, "Daily digest", None, "cron", 1, None, None, None,
                json.dumps({"created_by": {"caller": {"session_id": HARNESS_SESSION_ID}}}),
            ),
            # 2 live legacy scheduled tasks (no provenance -> fallback to session_id == HARNESS_SESSION_ID)
            (
                "def_spec_s_leg_0", "scheduled", "Legacy task 0", HARNESS_SESSION_ID, "Legacy prompt 0", None, "cron", 1, None, None, None, "{}",
            ),
            (
                "def_spec_s_leg_1", "scheduled", "Legacy task 1", HARNESS_SESSION_ID, "Legacy prompt 1", None, "once", 1, None, None, None, "{}",
            ),
            # 1 live scheduled task whose provenance owner is ARCHIVED -> must fall back to session_id == HARNESS_SESSION_ID!
            (
                "def_spec_s_arch_fb", "scheduled", "Archived owner fallback", HARNESS_SESSION_ID, "Fallback prompt", None, "cron", 1, None, None, None,
                json.dumps({"created_by": {"caller": {"session_id": ARCHIVED_OWNER_SESSION_ID}}}),
            ),
            # 1 live scheduled task whose provenance owner is OTHER_OWNER_SESSION_ID (active) & bound to HARNESS_SESSION_ID -> MUST BE EXCLUDED!
            (
                "def_spec_s_other_own", "scheduled", "Owned by other active", HARNESS_SESSION_ID, "Other owner prompt", None, "cron", 1, None, None, None,
                json.dumps({"created_by": {"caller": {"session_id": OTHER_OWNER_SESSION_ID}}}),
            ),
            # 2 live delegated watches on OTHER sessions created by HARNESS_SESSION_ID's parent runs
            (
                "def_spec_del_w_0", "watch", "Delegated watch 0", HOT_INBOX_SESSION_ID, None, None, None, 1, None, None, None,
                json.dumps({"created_by": {"caller": {"run_id": delegated_parent_run_ids[0]}}}),
            ),
            (
                "def_spec_del_w_1", "watch", "Delegated watch 1", OTHER_OWNER_SESSION_ID, None, None, None, 1, None, None, None,
                json.dumps({"created_by": {"caller": {"run_id": delegated_parent_run_ids[1]}}}),
            ),
            # 1 malformed metadata_json row (tests json_valid guard!)
            (
                "def_spec_bad_json", "scheduled", "Malformed meta", HARNESS_SESSION_ID, "Legacy malformed", None, "cron", 1, None, None, None,
                "{bad-json",
            ),
        ]
        for idx, (did, dtype, name, sid, prompt, msg, stype, en, del_at, ret_at, ret_reason, meta) in enumerate(special_defs):
            ts = _iso_from_epoch_us(base_ts - 7200 + idx * 30)
            rmap = {
                "id": did,
                "definition_type": dtype,
                "name": name,
                "agent_name": "vibey",
                "session_id": sid,
                "prompt": prompt,
                "message": msg,
                "schedule_type": stype,
                "cron": "0 * * * *" if stype == "cron" else None,
                "enabled": en,
                "deleted_at": del_at,
                "created_at": ts,
                "updated_at": ts,
                "retired_at": ret_at,
                "retirement_reason": ret_reason,
                "metadata_json": meta,
            }
            yield tuple(rmap[k] for k in def_keys)

        bulk_defs = max(0, spec.definitions - len(special_defs))
        # Use generic sessions (excluding HARNESS_SESSION_ID so target result stays clean & bounded)
        other_sids = [s for s in all_session_ids if s not in (HARNESS_SESSION_ID, WORKSPACE_NOTICE_SESSION_ID)]
        other_len = len(other_sids)
        # Pre-render metadata strings for fast 1M-row seeding!
        owner_meta_cache = [
            f'{{"created_by":{{"caller":{{"session_id":"{s}"}}}}}}'
            for s in other_sids[: min(256, other_len)]
        ]
        owner_meta_len = len(owner_meta_cache)
        span_sec = 80 * 86400
        start_sec = base_ts - 80 * 86400

        for i in range(bulk_defs):
            dtype = "watch" if (i % 2 == 0) else "scheduled"
            # Realistic lifecycle mix:
            # 5% enabled live (mod 20 == 0)
            # 10% paused resident (mod 20 in 1, 2)
            # 10% soft-deleted with enabled=1 (mod 20 in 3, 4)
            # 75% retired (rest)
            bucket = i % 20
            ts_sec = start_sec + (i * span_sec) // max(1, bulk_defs)
            ts = _iso_from_epoch_us(ts_sec)
            if bucket == 0:
                enabled, deleted_at, retired_at, ret_reason = 1, None, None, None
            elif bucket in (1, 2):
                enabled, deleted_at, retired_at, ret_reason = 0, None, None, None
            elif bucket in (3, 4):
                enabled, deleted_at, retired_at, ret_reason = 1, ts, None, None
            else:
                enabled, deleted_at, retired_at, ret_reason = 0, None, ts, "schedule_consumed"

            sid = other_sids[i % other_len]
            if dtype == "scheduled":
                # 70% have provenance owner, 30% legacy without provenance
                meta = owner_meta_cache[i % owner_meta_len] if (i % 10 < 7) else "{}"
                stype = "cron" if (i % 3 == 0) else "once"
                cron_expr = "*/15 * * * *" if stype == "cron" else None
            else:
                meta = "{}"
                stype = None
                cron_expr = None

            rmap = {
                "id": f"def_bench_{i:07d}",
                "definition_type": dtype,
                "name": f"bench-{dtype}-{i}",
                "agent_name": "vibey",
                "session_id": sid,
                "prompt": f"Prompt {i}" if dtype == "scheduled" else None,
                "message": None,
                "schedule_type": stype,
                "cron": cron_expr,
                "enabled": enabled,
                "deleted_at": deleted_at,
                "created_at": ts,
                "updated_at": ts,
                "retired_at": retired_at,
                "retirement_reason": ret_reason,
                "metadata_json": meta,
            }
            yield tuple(rmap[k] for k in def_keys)

    seeded_defs = _insert_rows(conn, "run_definitions", def_keys, _gen_def_rows())

    # 8. show_pages & show_session_events
    sp_cols = _table_columns(conn, "show_pages")
    sse_cols = _table_columns(conn, "show_session_events")
    seeded_show_pages = 0
    seeded_show_events = 0
    hot_show_mid_event_id: str | None = None

    if sp_cols and spec.show_pages > 0:
        sp_keys = [
            k for k in ("session_id", "access_mode", "access_revision", "share_id", "created_at", "updated_at")
            if k in sp_cols
        ]
        show_sids = [HOT_SHOW_SESSION_ID] + [
            s for s in active_fg_session_ids if s != HOT_SHOW_SESSION_ID
        ][: max(0, spec.show_pages - 1)]
        ts_now = _iso_from_epoch_us(base_ts)
        sp_rows = []
        for idx, sid in enumerate(show_sids):
            rmap = {
                "session_id": sid,
                "access_mode": "private",
                "access_revision": 0,
                "share_id": None,
                "created_at": _iso_from_epoch_us(base_ts - 30 * 86400 + idx * 60),
                "updated_at": ts_now,
            }
            sp_rows.append(tuple(rmap[k] for k in sp_keys))
        seeded_show_pages = _insert_rows(conn, "show_pages", sp_keys, sp_rows)

        if sse_cols and spec.show_events > 0:
            sse_keys = [
                k for k in (
                    "id", "session_id", "event_type", "actor", "scope",
                    "anchor_json", "payload_json", "transcript_text",
                    "message_id", "delivery_id", "created_at",
                )
                if k in sse_cols
            ]
            hot_n = min(spec.hot_show_events, spec.show_events)
            other_show_sids = show_sids[1:] if len(show_sids) > 1 else show_sids
            other_show_len = len(other_show_sids)
            mid_idx = hot_n // 2
            hot_show_mid_event_id = f"ev_hot_{mid_idx:07d}"

            def _gen_sse_rows() -> Iterable[tuple[Any, ...]]:
                # Hot show session events (with intentional timestamp ties every 7th event!)
                for j in range(hot_n):
                    t_j = (j - 1) if (j > 0 and j % 7 == 0) else j
                    ts = _iso_from_epoch_us(base_ts - (hot_n - t_j) * 10)
                    rmap = {
                        "id": f"ev_hot_{j:07d}",
                        "session_id": HOT_SHOW_SESSION_ID,
                        "event_type": "assistant.mark.created" if (j % 3 != 0) else "human.annotation.created",
                        "actor": "assistant" if (j % 3 != 0) else "human",
                        "scope": "default",
                        "anchor_json": "{}",
                        "payload_json": f'{{"body":"Show event {j}"}}',
                        "transcript_text": f"Show event {j}",
                        "message_id": None,
                        "delivery_id": None,
                        "created_at": ts,
                    }
                    yield tuple(rmap[k] for k in sse_keys)

                # Distributed show session events across remaining show pages
                rem = max(0, spec.show_events - hot_n)
                for k in range(rem):
                    sid = other_show_sids[k % other_show_len]
                    ts = _iso_from_epoch_us(base_ts - 20 * 86400 + k * 25)
                    rmap = {
                        "id": f"ev_oth_{k:07d}",
                        "session_id": sid,
                        "event_type": "assistant.page.updated",
                        "actor": "assistant",
                        "scope": "default",
                        "anchor_json": "{}",
                        "payload_json": f'{{"seq":{k}}}',
                        "transcript_text": None,
                        "message_id": None,
                        "delivery_id": None,
                        "created_at": ts,
                    }
                    yield tuple(rmap[k] for k in sse_keys)

            seeded_show_events = _insert_rows(conn, "show_session_events", sse_keys, _gen_sse_rows())

    # 9. vault_secrets & vault_audit
    vs_cols = _table_columns(conn, "vault_secrets")
    va_cols = _table_columns(conn, "vault_audit")
    seeded_vault_audit = 0
    secret_names = [f"SYNTH_SECRET_{i:02d}" for i in range(25)]
    deleted_secret_names = [DELETED_VAULT_SECRET, "SYNTH_DELETED_01"]

    if vs_cols:
        vs_keys = [
            k for k in ("id", "name", "kind", "protection", "source", "created_at", "updated_at")
            if k in vs_cols
        ]
        ts_now = _iso_from_epoch_us(base_ts)
        vs_rows = []
        for idx, sname in enumerate(secret_names):
            rmap = {
                "id": f"vsec_bench_{idx:03d}",
                "name": sname,
                "kind": "static",
                "protection": "standard",
                "source": "manual",
                "created_at": ts_now,
                "updated_at": ts_now,
            }
            vs_rows.append(tuple(rmap[k] for k in vs_keys))
        _insert_rows(conn, "vault_secrets", vs_keys, vs_rows)

    if va_cols and spec.vault_audit > 0:
        va_keys = [
            k for k in ("id", "ts", "event", "secret_name", "requester", "delivery", "request_id", "grant_id")
            if k in va_cols
        ]
        # Tombstone policy snapshot granting usr_bench_editor access on DELETED_VAULT_SECRET
        tombstone_delivery = json.dumps({
            "mode": "delete",
            "__avibe_audit_access_snapshot": {
                "version": 1,
                "resources": [
                    {
                        "name": DELETED_VAULT_SECRET,
                        "resource_id": "vsec_deleted_00",
                        "policy": {
                            "resource_kind": "vault_secret",
                            "resource_id": "vsec_deleted_00",
                            "access_level": "private",
                            "owner_user_id": "usr_bench_editor",
                            "organization_id": None,
                            "group_ids": [],
                        },
                    }
                ],
            },
        })
        all_va_secrets = secret_names + deleted_secret_names
        va_sec_len = len(all_va_secrets)

        def _gen_vault_audit_rows() -> Iterable[tuple[Any, ...]]:
            # Reserve 10 rows at the tail for explicit deleted tombstones + recent ties
            tombstone_count = min(10, spec.vault_audit)
            bulk_n = max(0, spec.vault_audit - tombstone_count)
            span_sec = 90 * 86400
            start_sec = base_ts - 90 * 86400
            for i in range(bulk_n):
                # Intentional timestamp bursts (3 rows share the same ts) to exercise ORDER BY ts DESC, id DESC!
                t_i = (i // 3) * 3
                ts = _iso_from_epoch_us(start_sec + (t_i * span_sec) // max(1, bulk_n))
                sname = all_va_secrets[i % va_sec_len]
                rmap = {
                    "id": f"vau_bench_{i:08d}",
                    "ts": ts,
                    "event": "delivered" if (i % 10 != 0) else "granted",
                    "secret_name": sname,
                    "requester": "agent:vibey",
                    "delivery": '{"mode":"env"}',
                    "request_id": None,
                    "grant_id": None,
                }
                yield tuple(rmap[k] for k in va_keys)

            # Final burst of recent rows with explicit timestamp ties + deleted tombstone
            tie_ts = _iso_from_epoch_us(base_ts - 5)
            for j in range(tombstone_count):
                if j == tombstone_count - 1:
                    sname = DELETED_VAULT_SECRET
                    ev = "deleted"
                    dlv = tombstone_delivery
                    ts = _iso_from_epoch_us(base_ts - 2)
                elif j < 4:
                    sname = TARGET_VAULT_SECRET
                    ev = "delivered"
                    dlv = '{"mode":"env"}'
                    ts = tie_ts  # 4-way tie on TARGET_VAULT_SECRET at top!
                else:
                    sname = DELETED_VAULT_SECRET
                    ev = "delivered"
                    dlv = '{"mode":"env"}'
                    ts = _iso_from_epoch_us(base_ts - 10 + j)
                rmap = {
                    "id": f"vau_tail_{j:04d}",
                    "ts": ts,
                    "event": ev,
                    "secret_name": sname,
                    "requester": "agent:vibey",
                    "delivery": dlv,
                    "request_id": None,
                    "grant_id": None,
                }
                yield tuple(rmap[k] for k in va_keys)

        seeded_vault_audit = _insert_rows(conn, "vault_audit", va_keys, _gen_vault_audit_rows())

    # Drain message_search_dirty populated by the insert trigger (matches steady-state indexed DB)
    if _table_columns(conn, "message_search_dirty"):
        conn.execute("DELETE FROM message_search_dirty")

    conn.commit()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # Quick FK check on tiny fixtures only (free on tiny, catches schema drift immediately)
    fk_violations = []
    if not spec.is_heavy():
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()

    conn.close()
    elapsed_s = round(time.monotonic() - t0, 3)

    anchor_mid = mark_read_unread_ids[len(mark_read_unread_ids) // 2] if mark_read_unread_ids else None
    return {
        "db_path": str(db_path),
        "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
        "seed_elapsed_s": elapsed_s,
        "counts": {
            "agent_sessions": seeded_sessions,
            "messages": seeded_messages,
            "session_turns": seeded_turns,
            "message_deliveries": seeded_deliveries,
            "agent_runs": seeded_runs,
            "run_definitions": seeded_defs,
            "show_pages": seeded_show_pages,
            "show_session_events": seeded_show_events,
            "vault_audit": seeded_vault_audit,
        },
        "anchors": {
            "hot_inbox_session_id": HOT_INBOX_SESSION_ID,
            "mark_read_session_id": MARK_READ_SESSION_ID,
            "mark_read_until_message_id": anchor_mid,
            "harness_session_id": HARNESS_SESSION_ID,
            "hot_show_session_id": HOT_SHOW_SESSION_ID,
            "hot_show_mid_event_id": hot_show_mid_event_id,
            "target_vault_secret": TARGET_VAULT_SECRET,
            "deleted_vault_secret": DELETED_VAULT_SECRET,
            "assigned_scope_ids": list(ASSIGNED_SCOPES),
            "hidden_bot_session_ids": [REMOVED_BOT_SESSION_ID],
        },
        "fk_violations": len(fk_violations),
    }


# ---------------------------------------------------------------------------
# Worker Subprocess Logic (runs inside target repo's PYTHONPATH + AVIBE_HOME)
# ---------------------------------------------------------------------------


def _worker_init_db(db_path: Path) -> None:
    """Initialize empty DB at the current PYTHONPATH repo's schema head."""
    from storage.migrations import ensure_background_indexes, run_migrations

    run_migrations(db_path)
    ensure_background_indexes(db_path)


def _worker_collect_schema_info(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    try:
        indexes = sorted(
            [
                {"name": name, "table": tbl, "sql": sql}
                for name, tbl, sql in conn.execute(
                    "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
                ).fetchall()
            ],
            key=lambda x: (x["table"], x["name"]),
        )
        has_stat1 = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
            ).fetchone()
        )
        stat1_rows = 0
        if has_stat1:
            stat1_rows = int(conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0])
        alembic_revs = [
            row[0] for row in conn.execute("SELECT version_num FROM alembic_version").fetchall()
        ]
        sqlite_version = conn.execute("SELECT sqlite_version()").fetchone()[0]
    finally:
        conn.close()
    return {
        "sqlite_version": sqlite_version,
        "alembic_revisions": alembic_revs,
        "has_sqlite_stat1": has_stat1,
        "sqlite_stat1_rows": stat1_rows,
        "index_count": len(indexes),
        "indexes": indexes,
    }


def _explain_captured_statements(
    db_path: Path,
    captured: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Run EXPLAIN QUERY PLAN with exact bound parameters for every captured SQL statement."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA query_only = ON")
    explained: list[dict[str, Any]] = []
    try:
        for item in captured:
            stmt = item["sql"]
            params = item["params"]
            trimmed = stmt.lstrip().upper()
            if trimmed.startswith(("PRAGMA ", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")):
                continue
            plan_lines: list[str] = []
            explain_error: str | None = None
            try:
                cur = conn.cursor()
                if params is None:
                    rows = cur.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()
                else:
                    rows = cur.execute(f"EXPLAIN QUERY PLAN {stmt}", params).fetchall()
                plan_lines = [str(r[3]) for r in rows]
                cur.close()
            except Exception as exc:  # pragma: no cover - defensive
                explain_error = f"{type(exc).__name__}: {exc}"

            analysis = analyze_explain_lines(plan_lines)
            explained.append(
                {
                    "sql": normalize_sql_whitespace(stmt),
                    "params": normalize_json_value(params),
                    "explain_query_plan": plan_lines,
                    "explain_error": explain_error,
                    "analysis": analysis,
                }
            )
    finally:
        conn.close()
    return explained


def _run_case_probe_and_bench(
    *,
    case_name: str,
    db_path: Path,
    engines: Sequence[Any],
    run_once: Callable[[], Any],
    warmup: int,
    iterations: int,
    capture_parity_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    from sqlalchemy import event

    captured: list[dict[str, Any]] = []

    def _before_cursor_execute(_conn, _cursor, statement, parameters, _context, executemany):
        captured.append(
            {
                "sql": statement,
                "params": parameters if not executemany else (parameters[0] if parameters else None),
            }
        )

    # 1. Probe pass: capture exact application SQL + params + semantic output
    for eng in engines:
        event.listen(eng, "before_cursor_execute", _before_cursor_execute)
    try:
        probe_raw = run_once()
    finally:
        for eng in engines:
            event.remove(eng, "before_cursor_execute", _before_cursor_execute)

    parity_payload = (
        capture_parity_fn(probe_raw) if capture_parity_fn is not None else normalize_json_value(probe_raw)
    )
    explained = _explain_captured_statements(db_path, captured)

    # Aggregate planner flags across all captured statements for this case
    all_plan_lines = [line for entry in explained for line in entry["explain_query_plan"]]
    aggregate_analysis = analyze_explain_lines(all_plan_lines)

    # 2. Warmup pass (no SQLAlchemy listeners attached -> zero instrumentation overhead)
    for _ in range(warmup):
        run_once()

    # 3. Timed warm iterations
    samples_ms: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        run_once()
        samples_ms.append((time.perf_counter() - t0) * 1000.0)

    return {
        "case": case_name,
        "sql_count": len(explained),
        "timings": summarize_timings(samples_ms),
        "samples_ms": [round(x, 4) for x in samples_ms],
        "plan_summary": aggregate_analysis,
        "statements": explained,
        "parity_result": parity_payload,
    }


def _checkpoint_and_size_bytes(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    total = db_path.stat().st_size
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            total += sidecar.stat().st_size
    return total


def _worker_run_suite(config_path: Path, output_path: Path) -> None:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    db_path = Path(cfg["db_path"])
    suite = cfg["suite"]
    anchors = cfg["anchors"]
    warmup = int(cfg["warmup"])
    iterations = int(cfg["iterations"])
    selected_cases = set(cfg["cases"]) if cfg.get("cases") else None

    pre_migration_db_bytes = _checkpoint_and_size_bytes(db_path)

    # Apply this target repo's real migrations & index setup to its copy of the seeded DB
    t_mig = time.perf_counter()
    from storage.migrations import ensure_background_indexes, run_migrations

    run_migrations(db_path)
    ensure_background_indexes(db_path)
    migration_elapsed_ms = round((time.perf_counter() - t_mig) * 1000.0, 2)

    post_migration_db_bytes = _checkpoint_and_size_bytes(db_path)
    db_size_delta_bytes = post_migration_db_bytes - pre_migration_db_bytes
    db_size_delta_mb = round(db_size_delta_bytes / (1024 * 1024), 3)
    db_size_delta_pct = round(
        (db_size_delta_bytes / pre_migration_db_bytes) * 100.0, 2
    ) if pre_migration_db_bytes > 0 else 0.0

    schema_info = _worker_collect_schema_info(db_path)

    # Import real application modules from the target checkout
    from sqlalchemy import and_, select
    from core.show_session_events import ShowSessionEventStore
    from storage import messages_service, vault_service, workbench_sessions_service
    from storage.background import (
        SQLiteBackgroundTaskStore,
        scheduled_definition_owned_by_session_expression,
    )
    from storage.db import create_sqlite_engine
    from storage.models import messages, run_definitions
    from storage.pagination import PageRequest
    from vibe.authorization import AuthorizationContext

    engine = create_sqlite_engine(db_path)
    bg_store = SQLiteBackgroundTaskStore(db_path, read_only=True)
    show_store = ShowSessionEventStore(db_path=db_path, read_only=True)

    owner_ctx = AuthorizationContext(instance_role="owner")
    non_owner_editor_ctx = AuthorizationContext(
        instance_role="editor",
        subject="usr_bench_editor",
        email="editor@example.test",
        is_remote=False,
    )

    hot_inbox_sid = anchors["hot_inbox_session_id"]
    mark_read_sid = anchors["mark_read_session_id"]
    mark_read_until_mid = anchors["mark_read_until_message_id"]
    harness_sid = anchors["harness_session_id"]
    hot_show_sid = anchors["hot_show_session_id"]
    hot_show_mid_ev = anchors["hot_show_mid_event_id"]
    target_secret = anchors["target_vault_secret"]
    deleted_secret = anchors["deleted_vault_secret"]
    assigned_scopes = anchors["assigned_scope_ids"]
    hidden_bots = anchors["hidden_bot_session_ids"]

    # Determine page 1 cursor for paginated inbox case
    with engine.connect() as conn:
        first_page = messages_service.list_inbox_sessions(conn, platform="avibe", limit=30)
        page1_cursor = first_page.get("next_cursor")

    results: dict[str, Any] = {}

    def _want(name: str) -> bool:
        return selected_cases is None or name in selected_cases

    def _run_direct(name: str, fn: Callable[[Any], Any], parity_fn: Callable[[Any], Any] | None = None) -> None:
        if not _want(name):
            return
        with engine.connect() as conn:
            results[name] = _run_case_probe_and_bench(
                case_name=name,
                db_path=db_path,
                engines=[engine],
                run_once=lambda: fn(conn),
                warmup=warmup,
                iterations=iterations,
                capture_parity_fn=parity_fn,
            )

    def _run_rolled_back_write(
        name: str,
        fn: Callable[[Any], Any],
        *,
        post_check: Callable[[Any, Any], Any],
    ) -> None:
        """Benchmark a mutating SQLite transaction while rolling back outside the timed window."""
        if not _want(name):
            return
        from sqlalchemy import event

        captured: list[dict[str, Any]] = []

        def _before_cursor_execute(_conn, _cursor, statement, parameters, _context, executemany):
            captured.append(
                {
                    "sql": statement,
                    "params": parameters if not executemany else (parameters[0] if parameters else None),
                }
            )

        with engine.connect() as conn:
            # 1. Probe pass (capture exact SQL + post-write semantic parity before rollback)
            tx = conn.begin()
            event.listen(engine, "before_cursor_execute", _before_cursor_execute)
            try:
                raw_out = fn(conn)
            finally:
                event.remove(engine, "before_cursor_execute", _before_cursor_execute)
            parity_payload = normalize_json_value(post_check(conn, raw_out))
            tx.rollback()

            explained = _explain_captured_statements(db_path, captured)
            all_plan_lines = [line for entry in explained for line in entry["explain_query_plan"]]
            aggregate_analysis = analyze_explain_lines(all_plan_lines)

            # 2. Warmup pass (rolled back after each iteration)
            for _ in range(warmup):
                tx = conn.begin()
                try:
                    fn(conn)
                finally:
                    tx.rollback()

            # 3. Timed warm iterations (only fn(conn) inside timer; begin/rollback outside)
            samples_ms: list[float] = []
            for _ in range(iterations):
                tx = conn.begin()
                try:
                    t0 = time.perf_counter()
                    fn(conn)
                    samples_ms.append((time.perf_counter() - t0) * 1000.0)
                finally:
                    tx.rollback()

        results[name] = {
            "case": name,
            "sql_count": len(explained),
            "timings": summarize_timings(samples_ms),
            "samples_ms": [round(x, 4) for x in samples_ms],
            "plan_summary": aggregate_analysis,
            "statements": explained,
            "parity_result": parity_payload,
        }

    def _run_store(name: str, store_engine: Any, fn: Callable[[], Any], parity_fn: Callable[[Any], Any] | None = None) -> None:
        if not _want(name):
            return
        results[name] = _run_case_probe_and_bench(
            case_name=name,
            db_path=db_path,
            engines=[store_engine],
            run_once=fn,
            warmup=warmup,
            iterations=iterations,
            capture_parity_fn=parity_fn,
        )

    def _page_result_parity(pr: Any) -> dict[str, Any]:
        return normalize_json_value(
            {
                "page": pr.page,
                "limit": pr.limit,
                "has_more": pr.has_more,
                "item_ids": [item.get("id") for item in pr.items],
                "items": pr.items,
            }
        )

    def _run_with_unread_types(types_tuple: tuple[str, ...], name: str, fn: Callable[[Any], Any]) -> None:
        if not _want(name):
            return
        orig = getattr(messages_service, "_UNREAD_TYPES", None)
        if orig is not None:
            messages_service._UNREAD_TYPES = types_tuple
        try:
            _run_direct(name, fn)
        finally:
            if orig is not None:
                messages_service._UNREAD_TYPES = orig

    try:
        if suite in ("compare", "growth_inbox"):
            # --- Inbox reads ---
            _run_direct(
                "inbox_page_default",
                lambda c: messages_service.list_inbox_sessions(c, platform="avibe", limit=30),
            )
            if page1_cursor:
                _run_direct(
                    "inbox_page_cursor",
                    lambda c: messages_service.list_inbox_sessions(
                        c, platform="avibe", limit=30, before=page1_cursor
                    ),
                )
            _run_direct(
                "inbox_unread_only",
                lambda c: messages_service.list_inbox_sessions(
                    c, platform="avibe", unread_only=True, limit=30
                ),
            )
            _run_direct(
                "inbox_scoped_assigned",
                lambda c: messages_service.list_inbox_sessions(
                    c,
                    platform="avibe",
                    scope_ids=assigned_scopes,
                    hidden_session_ids=hidden_bots,
                    limit=30,
                ),
            )

        if suite == "compare":
            _run_direct(
                "inbox_single_session",
                lambda c: messages_service.list_inbox_sessions(
                    c, platform="avibe", only_session=hot_inbox_sid, limit=1
                ),
            )

            # --- Mark-read ---
            def _marked_state(c: Any, updated: int) -> dict[str, Any]:
                read_ids = [
                    r[0]
                    for r in c.execute(
                        select(messages.c.id)
                        .where(
                            messages.c.session_id == mark_read_sid,
                            messages.c.author == "agent",
                            messages.c.read_at.is_not(None),
                        )
                        .order_by(messages.c.id)
                    ).all()
                ]
                unread_ids = [
                    r[0]
                    for r in c.execute(
                        select(messages.c.id)
                        .where(
                            messages.c.session_id == mark_read_sid,
                            messages.c.author == "agent",
                            messages.c.read_at.is_(None),
                        )
                        .order_by(messages.c.id)
                    ).all()
                ]
                return {"updated": int(updated), "read_ids": read_ids, "unread_ids": unread_ids}

            _run_rolled_back_write(
                "mark_read_all",
                lambda c: messages_service.mark_session_read(c, mark_read_sid),
                post_check=_marked_state,
            )
            if mark_read_until_mid:
                _run_rolled_back_write(
                    "mark_read_until_message",
                    lambda c: messages_service.mark_session_read(
                        c, mark_read_sid, until_message_id=mark_read_until_mid
                    ),
                    post_check=_marked_state,
                )

            def _mark_read_tx_flow(c: Any) -> dict[str, Any]:
                prev_by_sess = messages_service.unread_counts_by_session(
                    c, platform="avibe", scope_ids=assigned_scopes, hidden_session_ids=hidden_bots
                )
                updated = messages_service.mark_session_read(c, mark_read_sid)
                after_by_scope = messages_service.unread_counts(
                    c, platform="avibe", scope_ids=assigned_scopes, hidden_session_ids=hidden_bots
                )
                after_by_sess = messages_service.unread_counts_by_session(
                    c, platform="avibe", scope_ids=assigned_scopes, hidden_session_ids=hidden_bots
                )
                return {
                    "prev_by_sess": prev_by_sess,
                    "updated": int(updated),
                    "after_by_scope": after_by_scope,
                    "after_by_sess": after_by_sess,
                }

            _run_rolled_back_write(
                "mark_read_tx_flow",
                _mark_read_tx_flow,
                post_check=lambda _c, out: out,
            )

            # --- Unread (1 type and 2 types) ---
            _run_direct(
                "unread_by_session_1type",
                lambda c: messages_service.unread_counts_by_session(c, platform="avibe"),
            )
            _run_direct(
                "unread_by_scope_1type",
                lambda c: messages_service.unread_counts(c, platform="avibe"),
            )
            _run_direct(
                "unread_by_session_1type_scoped",
                lambda c: messages_service.unread_counts_by_session(
                    c, platform="avibe", scope_ids=assigned_scopes, hidden_session_ids=hidden_bots
                ),
            )
            _run_with_unread_types(
                ("result", "error"),
                "unread_by_session_2types",
                lambda c: messages_service.unread_counts_by_session(c, platform="avibe"),
            )
            _run_with_unread_types(
                ("result", "error"),
                "unread_by_scope_2types",
                lambda c: messages_service.unread_counts(c, platform="avibe"),
            )
            _run_direct(
                "unread_by_session_all_platforms_1type",
                lambda c: messages_service.unread_counts_by_session(c, platform=None),
            )
            _run_with_unread_types(
                ("result", "error"),
                "unread_by_session_all_platforms_2types",
                lambda c: messages_service.unread_counts_by_session(c, platform=None),
            )
            _run_with_unread_types(
                ("result", "error"),
                "unread_by_scope_all_platforms_2types",
                lambda c: messages_service.unread_counts(c, platform=None),
            )
            # Memo path regression check (test_only_what_a_person_typed_is_offered_to_the_memo)
            from modules.agents.vibey.context import VibeyContextHost

            memo_host = VibeyContextHost(engine, environment=lambda _: {})
            with engine.connect() as _mc:
                memo_ids = [
                    r[0]
                    for r in _mc.execute(
                        select(messages.c.id).where(messages.c.type == "user").limit(3)
                    ).all()
                ] + ["msg_missing"]
            _run_store(
                "memo_user_messages",
                engine,
                lambda: memo_host.user_messages(memo_ids),
            )

            # --- Harness list_runs_page ---
            _run_store(
                "harness_list_runs_page_default",
                bg_store.engine,
                lambda: bg_store.list_runs_page(
                    exclude_run_type=("watch_runtime",),
                    page_request=PageRequest(page=1, limit=50),
                    newest_first=True,
                ),
                parity_fn=_page_result_parity,
            )
            _run_store(
                "harness_list_runs_page_unfiltered",
                bg_store.engine,
                lambda: bg_store.list_runs_page(
                    page_request=PageRequest(page=1, limit=50),
                    newest_first=True,
                ),
                parity_fn=_page_result_parity,
            )
            _run_store(
                "harness_list_runs_page_page3",
                bg_store.engine,
                lambda: bg_store.list_runs_page(
                    exclude_run_type=("watch_runtime",),
                    page_request=PageRequest(page=3, limit=50),
                    newest_first=True,
                ),
                parity_fn=_page_result_parity,
            )

            # --- Vault audit global & per-secret (+ remote viewer tombstone) ---
            _run_direct(
                "vault_audit_global",
                lambda c: vault_service.list_audit(c, limit=100, user_context=owner_ctx),
            )
            _run_direct(
                "vault_audit_per_secret",
                lambda c: vault_service.list_audit(
                    c, secret_name=target_secret, limit=100, user_context=owner_ctx
                ),
            )
            _run_direct(
                "vault_audit_non_owner_tombstone",
                lambda c: vault_service.list_audit(
                    c, secret_name=deleted_secret, limit=25, user_context=non_owner_editor_ctx
                ),
            )

            # --- show_session_events ---
            _run_store(
                "show_events_list_initial",
                show_store.engine,
                lambda: show_store.list(hot_show_sid, after_id=None, limit=500),
            )
            if hot_show_mid_ev:
                _run_store(
                    "show_events_list_after_id",
                    show_store.engine,
                    lambda: show_store.list(hot_show_sid, after_id=hot_show_mid_ev, limit=500),
                )

        if suite in ("compare", "growth_scheduled_owner"):
            # --- derive_session_harness_activities & scheduled owner query ---
            _run_direct(
                "derive_session_harness_activities",
                lambda c: workbench_sessions_service.derive_session_harness_activities(c, harness_sid),
            )

        if suite == "growth_scheduled_owner":
            def _scheduled_owner_direct(c: Any) -> list[dict[str, Any]]:
                stmt = (
                    select(
                        run_definitions.c.id,
                        run_definitions.c.name,
                        run_definitions.c.session_id,
                        run_definitions.c.created_at,
                    )
                    .where(
                        and_(
                            run_definitions.c.definition_type == "scheduled",
                            scheduled_definition_owned_by_session_expression(harness_sid),
                        )
                    )
                    .where(run_definitions.c.deleted_at.is_(None))
                    .where(run_definitions.c.enabled == 1)
                    .order_by(run_definitions.c.created_at, run_definitions.c.id)
                )
                return [dict(r) for r in c.execute(stmt).mappings().all()]

            _run_direct("scheduled_owner_query_direct", _scheduled_owner_direct)
            _run_store(
                "scheduled_tasks_page_by_session",
                bg_store.engine,
                lambda: bg_store.list_scheduled_tasks_page(
                    session_id=harness_sid,
                    page_request=PageRequest(page=1, limit=50),
                    newest_first=True,
                ),
                parity_fn=_page_result_parity,
            )
    finally:
        show_store.close()
        bg_store.close()
        engine.dispose()

    payload = {
        "suite": suite,
        "db_path": str(db_path),
        "pre_migration_db_bytes": pre_migration_db_bytes,
        "post_migration_db_bytes": post_migration_db_bytes,
        "db_size_delta_bytes": db_size_delta_bytes,
        "db_size_delta_mb": db_size_delta_mb,
        "db_size_delta_pct": db_size_delta_pct,
        "db_size_mb": round(post_migration_db_bytes / (1024 * 1024), 2),
        "migration_elapsed_ms": migration_elapsed_ms,
        "schema": schema_info,
        "cases": results,
    }
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Orchestrator Helpers
# ---------------------------------------------------------------------------


def _git_short_rev(repo_path: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "-C", str(repo_path), "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return f"{out}-dirty" if dirty else out
    except Exception:
        return "unknown"


def _resolve_worker_python(explicit_python: str | None, candidate: Path | None, base: Path) -> str:
    candidates: list[Path] = []
    if explicit_python:
        return str(Path(explicit_python).expanduser())
    # Check current interpreter first
    try:
        subprocess.run(
            [sys.executable, "-c", "import sqlalchemy, alembic"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return sys.executable
    except Exception:
        pass
    for root in filter(None, (candidate, base, base.parent / "avibe", Path.cwd() / "avibe")):
        py = Path(root) / ".venv" / "bin" / "python"
        if py.exists():
            candidates.append(py)
    for py in candidates:
        try:
            subprocess.run(
                [str(py), "-c", "import sqlalchemy, alembic"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return str(py)
        except Exception:
            continue
    raise RuntimeError(
        "Could not locate a Python interpreter with sqlalchemy and alembic installed. "
        "Pass --python /path/to/.venv/bin/python or run via `uv run python`."
    )


def _spawn_worker(
    *,
    worker_python: str,
    repo_path: Path,
    avibe_home: Path,
    worker_args: Sequence[str],
) -> None:
    avibe_home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["AVIBE_HOME"] = str(avibe_home)
    env["PYTHONPATH"] = str(repo_path.resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [worker_python, str(Path(__file__).resolve()), "_worker", *worker_args]
    proc = subprocess.run(cmd, env=env, text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Worker failed for repo {repo_path} (exit {proc.returncode}):\n"
            f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}"
        )


def _guard_local_mac(is_heavy: bool, allow_heavy_local: bool, label: str) -> None:
    if is_heavy and sys.platform == "darwin" and not allow_heavy_local:
        raise SystemExit(
            f"Refusing to run heavy benchmark ({label}) on macOS live desktop. "
            "Use `--preset tiny` locally, or run full scale on hosted CI "
            "(or pass `--allow-heavy-local` only on an isolated non-desktop host)."
        )


def _format_speedup(base_ms: float, cand_ms: float) -> str:
    if cand_ms <= 0:
        return "n/a"
    ratio = base_ms / cand_ms
    return f"{ratio:.2f}x"


def _render_compare_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    meta = report["meta"]
    lines.append("# Indexed Backend Reads — SQLite Benchmark & Parity Report")
    lines.append("")
    lines.append(f"- **Preset:** `{meta['preset']}` (seed `{meta['seed']}`, warmup `{meta['warmup']}`, iterations `{meta['iterations']}`)")
    lines.append(f"- **Base:** `{meta['base_path']}` (`{meta['base_rev']}`)")
    lines.append(f"- **Candidate:** `{meta['candidate_path']}` (`{meta['candidate_rev']}`)")
    lines.append(f"- **SQLite:** `{report['base']['schema']['sqlite_version']}`")
    lines.append(
        f"- **Seeded DB:** `{report['seed']['size_mb']} MiB` in `{report['seed']['seed_elapsed_s']}s` "
        f"({', '.join(f'{k}={v:,}' for k, v in report['seed']['counts'].items())})"
    )
    cand_pre_mb = round(report["candidate"]["pre_migration_db_bytes"] / (1024 * 1024), 2)
    cand_post_mb = round(report["candidate"]["post_migration_db_bytes"] / (1024 * 1024), 2)
    delta_mb = report["candidate"]["db_size_delta_mb"]
    delta_pct = report["candidate"]["db_size_delta_pct"]
    sign = "+" if delta_mb >= 0 else ""
    lines.append(
        f"- **Candidate Migration & Index Build:** `{report['candidate']['migration_elapsed_ms']} ms` "
        f"| **DB Size Delta:** `{sign}{delta_mb} MiB` (`{sign}{delta_pct}%`, `{cand_pre_mb} MiB` → `{cand_post_mb} MiB`) "
        f"(base indexes={report['base']['schema']['index_count']}, "
        f"candidate indexes={report['candidate']['schema']['index_count']}, "
        f"base stat1={report['base']['schema']['has_sqlite_stat1']}, "
        f"candidate stat1={report['candidate']['schema']['has_sqlite_stat1']})"
    )
    added_ix = report["schema_diff"]["added_indexes"]
    removed_ix = report["schema_diff"]["removed_indexes"]
    if added_ix:
        lines.append(f"- **Added Indexes ({len(added_ix)}):** " + ", ".join(f"`{x}`" for x in added_ix))
    if removed_ix:
        lines.append(f"- **Removed Indexes ({len(removed_ix)}):** " + ", ".join(f"`{x}`" for x in removed_ix))
    lines.append(
        f"- **Semantic Parity:** {'PASS' if report['parity_all_passed'] else 'FAIL'} "
        f"({report['parity_passed_count']}/{report['parity_total_count']} cases)"
    )
    lines.append("")
    lines.append("## Summary Table (Warm Latency & Query Plans)")
    lines.append("")
    lines.append(
        "| Case | Base p50 (ms) | Cand p50 (ms) | p50 Speedup | Base p95 (ms) | Cand p95 (ms) | "
        "SQL Stmts (B→C) | Base Plan Flags | Cand Plan Flags | Parity |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---|---|---|---|")

    for row in report["comparison"]:
        b_flags = ", ".join(row["base_plan_flags"]) or "clean"
        c_flags = ", ".join(row["candidate_plan_flags"]) or "clean"
        parity = "PASS" if row["parity_ok"] else "FAIL"
        lines.append(
            f"| `{row['case']}` | {row['base_p50_ms']:.3f} | {row['candidate_p50_ms']:.3f} | "
            f"{_format_speedup(row['base_p50_ms'], row['candidate_p50_ms'])} | "
            f"{row['base_p95_ms']:.3f} | {row['candidate_p95_ms']:.3f} | "
            f"{row['base_sql_count']}→{row['candidate_sql_count']} | {b_flags} | {c_flags} | **{parity}** |"
        )

    lines.append("")
    lines.append("## Captured Application SQL, Params & EXPLAIN QUERY PLAN")
    lines.append("")
    for row in report["comparison"]:
        case = row["case"]
        lines.append(f"### `{case}`")
        if not row["parity_ok"]:
            lines.append(f"> **PARITY MISMATCH:** `{' ; '.join(row['parity_diffs'])}`")
            lines.append("")
        for side_label, side_key in (("Base", "base"), ("Candidate", "candidate")):
            case_data = report[side_key]["cases"].get(case)
            if not case_data:
                continue
            lines.append(
                f"**{side_label}** (`p50={case_data['timings']['p50_ms']:.3f}ms`, "
                f"`p95={case_data['timings']['p95_ms']:.3f}ms`, `{case_data['sql_count']}` SQL stmts):"
            )
            for idx, st in enumerate(case_data["statements"], start=1):
                lines.append(f"- SQL #{idx}: `{st['sql']}`")
                lines.append(f"  - Params: `{json.dumps(st['params'], ensure_ascii=False)}`")
                if st["explain_error"]:
                    lines.append(f"  - EXPLAIN error: `{st['explain_error']}`")
                else:
                    for pl in st["explain_query_plan"]:
                        lines.append(f"  - Plan: `{pl}`")
            lines.append("")
    return "\n".join(lines)


def _render_growth_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    meta = report["meta"]
    lines.append("# SQLite Growth Series — Inbox & Scheduled-Owner Scaling Report")
    lines.append("")
    lines.append(f"- **Preset:** `{meta['preset']}` (series `{meta['series']}`, warmup `{meta['warmup']}`, iterations `{meta['iterations']}`)")
    lines.append(f"- **Base:** `{meta['base_path']}` (`{meta['base_rev']}`)")
    if meta.get("candidate_path"):
        lines.append(f"- **Candidate:** `{meta['candidate_path']}` (`{meta['candidate_rev']}`)")
    lines.append("")

    for series_name, points in report["series"].items():
        lines.append(f"## Series: `{series_name}`")
        lines.append("")
        has_cand = bool(meta.get("candidate_path"))
        if has_cand:
            lines.append(
                "| Scale | Primary Rows | Sessions | Case | Base p50 (ms) | Cand p50 (ms) | "
                "Speedup | Base p95 (ms) | Cand p95 (ms) | Base Plan Flags | Cand Plan Flags | Parity |"
            )
            lines.append("|---|---:|---:|---|---:|---:|---:|---:|---:|---|---|---|")
        else:
            lines.append(
                "| Scale | Primary Rows | Sessions | DB (MiB) | Case | p50 (ms) | p95 (ms) | "
                "Scale vs Small (p50) | SQL Stmts | Plan Flags |"
            )
            lines.append("|---|---:|---:|---:|---|---:|---:|---:|---:|---|")

        baseline_p50_by_case: dict[str, float] = {}
        for pt in points:
            label = pt["scale_label"]
            n_rows = pt["primary_rows"]
            n_sess = pt["seed"]["counts"]["agent_sessions"]
            db_mb = pt["seed"]["size_mb"]
            base_cases = pt["base"]["cases"]
            cand_cases = pt["candidate"]["cases"] if has_cand and pt.get("candidate") else {}
            for case_name, bdata in base_cases.items():
                bp50 = bdata["timings"]["p50_ms"]
                bp95 = bdata["timings"]["p95_ms"]
                bflags = ", ".join(bdata["plan_summary"]["flags"]) or "clean"
                if case_name not in baseline_p50_by_case:
                    baseline_p50_by_case[case_name] = bp50
                scale_ratio = (
                    f"{bp50 / baseline_p50_by_case[case_name]:.2f}x"
                    if baseline_p50_by_case[case_name] > 0
                    else "1.00x"
                )
                if has_cand and case_name in cand_cases:
                    cdata = cand_cases[case_name]
                    cp50 = cdata["timings"]["p50_ms"]
                    cp95 = cdata["timings"]["p95_ms"]
                    cflags = ", ".join(cdata["plan_summary"]["flags"]) or "clean"
                    parity = "PASS" if pt["parity"][case_name]["ok"] else "FAIL"
                    lines.append(
                        f"| `{label}` | {n_rows:,} | {n_sess:,} | `{case_name}` | "
                        f"{bp50:.3f} | {cp50:.3f} | {_format_speedup(bp50, cp50)} | "
                        f"{bp95:.3f} | {cp95:.3f} | {bflags} | {cflags} | **{parity}** |"
                    )
                else:
                    lines.append(
                        f"| `{label}` | {n_rows:,} | {n_sess:,} | {db_mb:.1f} | `{case_name}` | "
                        f"{bp50:.3f} | {bp95:.3f} | {scale_ratio} | {bdata['sql_count']} | {bflags} |"
                    )
        lines.append("")
        if points:
            last_pt = points[-1]
            lines.append(
                f"### Captured SQL & EXPLAIN (`{series_name}` @ `{last_pt['scale_label']}` = {last_pt['primary_rows']:,} rows)"
            )
            lines.append("")
            for case_name, bdata in last_pt["base"]["cases"].items():
                lines.append(
                    f"**`{case_name}`** (`p50={bdata['timings']['p50_ms']:.3f}ms`, `p95={bdata['timings']['p95_ms']:.3f}ms`):"
                )
                for idx, st in enumerate(bdata["statements"], start=1):
                    lines.append(f"- SQL #{idx}: `{st['sql']}`")
                    lines.append(f"  - Params: `{json.dumps(st['params'], ensure_ascii=False)}`")
                    for pl in st["explain_query_plan"]:
                        lines.append(f"  - Plan: `{pl}`")
                lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Subcommand Entrypoints
# ---------------------------------------------------------------------------


def cmd_compare(args: argparse.Namespace) -> int:
    base_path = Path(args.base).expanduser().resolve()
    cand_path = Path(args.candidate).expanduser().resolve()
    if not base_path.is_dir():
        raise SystemExit(f"--base directory not found: {base_path}")
    if not cand_path.is_dir():
        raise SystemExit(f"--candidate directory not found: {cand_path}")

    preset_spec = COMPARE_PRESETS[args.preset]
    spec = dataclasses.replace(
        preset_spec,
        sessions=args.sessions if args.sessions is not None else preset_spec.sessions,
        messages=args.messages if args.messages is not None else preset_spec.messages,
        turns=args.turns if args.turns is not None else preset_spec.turns,
        runs=args.runs if args.runs is not None else preset_spec.runs,
        definitions=args.definitions if args.definitions is not None else preset_spec.definitions,
        vault_audit=args.vault_audit if args.vault_audit is not None else preset_spec.vault_audit,
        show_pages=args.show_pages if args.show_pages is not None else preset_spec.show_pages,
        show_events=args.show_events if args.show_events is not None else preset_spec.show_events,
        seed=args.seed,
    )
    _guard_local_mac(spec.is_heavy(), args.allow_heavy_local, f"compare --preset {args.preset}")

    worker_python = _resolve_worker_python(args.python, cand_path, base_path)
    cases_filter = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else None

    created_tmp = args.work_dir is None
    work_dir = Path(args.work_dir).expanduser().resolve() if args.work_dir else Path(
        tempfile.mkdtemp(prefix="avibe-indexed-reads-bench-")
    )
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        canonical_db = work_dir / "canonical.sqlite"
        base_db = work_dir / "base.sqlite"
        cand_db = work_dir / "candidate.sqlite"

        # 1. Initialize canonical DB schema using --base checkout
        _spawn_worker(
            worker_python=worker_python,
            repo_path=base_path,
            avibe_home=work_dir / "home_init",
            worker_args=["init-db", "--db", str(canonical_db)],
        )

        # 2. Seed deterministic synthetic distribution once
        seed_info = seed_synthetic_db(canonical_db, spec)

        # 3. Copy byte-for-byte identical DB for base and candidate
        shutil.copy2(canonical_db, base_db)
        shutil.copy2(canonical_db, cand_db)

        # 4. Run base worker
        base_cfg = work_dir / "base_cfg.json"
        base_out = work_dir / "base_out.json"
        base_cfg.write_text(
            json.dumps(
                {
                    "db_path": str(base_db),
                    "suite": "compare",
                    "anchors": seed_info["anchors"],
                    "warmup": args.warmup,
                    "iterations": args.iterations,
                    "cases": cases_filter,
                }
            ),
            encoding="utf-8",
        )
        _spawn_worker(
            worker_python=worker_python,
            repo_path=base_path,
            avibe_home=work_dir / "home_base",
            worker_args=["run-suite", "--config", str(base_cfg), "--out", str(base_out)],
        )
        base_result = json.loads(base_out.read_text(encoding="utf-8"))

        # 5. Run candidate worker (applies candidate migrations/indexes in place on identical seeded DB)
        cand_cfg = work_dir / "cand_cfg.json"
        cand_out = work_dir / "cand_out.json"
        cand_cfg.write_text(
            json.dumps(
                {
                    "db_path": str(cand_db),
                    "suite": "compare",
                    "anchors": seed_info["anchors"],
                    "warmup": args.warmup,
                    "iterations": args.iterations,
                    "cases": cases_filter,
                }
            ),
            encoding="utf-8",
        )
        _spawn_worker(
            worker_python=worker_python,
            repo_path=cand_path,
            avibe_home=work_dir / "home_candidate",
            worker_args=["run-suite", "--config", str(cand_cfg), "--out", str(cand_out)],
        )
        cand_result = json.loads(cand_out.read_text(encoding="utf-8"))

        # 6. Compare timings, plans, schema, and semantic parity
        base_ix_names = {ix["name"] for ix in base_result["schema"]["indexes"]}
        cand_ix_names = {ix["name"] for ix in cand_result["schema"]["indexes"]}
        all_case_names = list(dict.fromkeys([*base_result["cases"].keys(), *cand_result["cases"].keys()]))

        comparison_rows: list[dict[str, Any]] = []
        parity_passed = 0
        for case_name in all_case_names:
            b = base_result["cases"].get(case_name)
            c = cand_result["cases"].get(case_name)
            if b is None or c is None:
                diffs = [f"case missing on {'base' if b is None else 'candidate'}"]
                parity_ok = False
            else:
                diffs = compute_parity_diff(b["parity_result"], c["parity_result"])
                parity_ok = len(diffs) == 0
            if parity_ok:
                parity_passed += 1
            comparison_rows.append(
                {
                    "case": case_name,
                    "base_p50_ms": b["timings"]["p50_ms"] if b else 0.0,
                    "candidate_p50_ms": c["timings"]["p50_ms"] if c else 0.0,
                    "base_p95_ms": b["timings"]["p95_ms"] if b else 0.0,
                    "candidate_p95_ms": c["timings"]["p95_ms"] if c else 0.0,
                    "base_sql_count": b["sql_count"] if b else 0,
                    "candidate_sql_count": c["sql_count"] if c else 0,
                    "base_plan_flags": b["plan_summary"]["flags"] if b else [],
                    "candidate_plan_flags": c["plan_summary"]["flags"] if c else [],
                    "parity_ok": parity_ok,
                    "parity_diffs": diffs,
                }
            )

        report = {
            "meta": {
                "mode": "compare",
                "preset": args.preset,
                "seed": spec.seed,
                "warmup": args.warmup,
                "iterations": args.iterations,
                "base_path": str(base_path),
                "base_rev": _git_short_rev(base_path),
                "candidate_path": str(cand_path),
                "candidate_rev": _git_short_rev(cand_path),
            },
            "seed": seed_info,
            "schema_diff": {
                "added_indexes": sorted(cand_ix_names - base_ix_names),
                "removed_indexes": sorted(base_ix_names - cand_ix_names),
            },
            "parity_all_passed": parity_passed == len(all_case_names),
            "parity_passed_count": parity_passed,
            "parity_total_count": len(all_case_names),
            "comparison": comparison_rows,
            "base": base_result,
            "candidate": cand_result,
        }

        md_text = _render_compare_markdown(report)
        if args.json_out:
            out_p = Path(args.json_out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.md_out:
            out_p = Path(args.md_out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md_text, encoding="utf-8")

        if not args.quiet:
            print(md_text)

        if args.fail_on_parity_mismatch and not report["parity_all_passed"]:
            return 2
        return 0
    finally:
        if created_tmp and not args.keep_db:
            shutil.rmtree(work_dir, ignore_errors=True)


def _parse_scale_points(raw: str | None, preset: str) -> list[tuple[str, int]]:
    if not raw:
        return GROWTH_PRESETS[preset]
    pts: list[tuple[str, int]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            label, num = item.split(":", 1)
            pts.append((label.strip(), int(num.strip())))
        else:
            n = int(item)
            pts.append((f"{n}", n))
    return pts


def _growth_spec_for_point(series_name: str, primary_rows: int, seed: int) -> SeedSpec:
    if series_name == "inbox":
        # Match audit's realistic ~158 messages/session and ~10.5 messages/turn ratios
        sessions = max(24, round(primary_rows / 156.25))
        turns = max(30, round(primary_rows / 10.5))
        return SeedSpec(
            sessions=sessions,
            messages=primary_rows,
            turns=turns,
            runs=40,
            definitions=40,
            vault_audit=0,
            show_pages=0,
            show_events=0,
            hot_show_events=0,
            long_conv_messages=min(500, max(20, primary_rows // 20)),
            seed=seed,
        )
    if series_name == "scheduled_owner":
        # Scale run_definitions across 10k / 100k / 1M with realistic proportional session pool
        sessions = max(40, min(4_592, round(primary_rows / 4.0)))
        return SeedSpec(
            sessions=sessions,
            messages=200,
            turns=20,
            runs=200,
            definitions=primary_rows,
            vault_audit=0,
            show_pages=0,
            show_events=0,
            hot_show_events=0,
            long_conv_messages=20,
            seed=seed,
        )
    raise ValueError(f"Unsupported growth series: {series_name}")


def cmd_growth(args: argparse.Namespace) -> int:
    base_path = Path(args.base).expanduser().resolve()
    cand_path = Path(args.candidate).expanduser().resolve() if args.candidate else None
    if not base_path.is_dir():
        raise SystemExit(f"--base directory not found: {base_path}")
    if cand_path is not None and not cand_path.is_dir():
        raise SystemExit(f"--candidate directory not found: {cand_path}")

    scale_points = _parse_scale_points(args.scale_points, args.preset)
    max_rows = max((n for _, n in scale_points), default=0)
    _guard_local_mac(max_rows > 5_000, args.allow_heavy_local, f"growth --preset {args.preset} (max {max_rows:,} rows)")

    worker_python = _resolve_worker_python(args.python, cand_path, base_path)
    series_list = ["inbox", "scheduled_owner"] if args.series == "both" else [args.series]

    created_tmp = args.work_dir is None
    work_dir = Path(args.work_dir).expanduser().resolve() if args.work_dir else Path(
        tempfile.mkdtemp(prefix="avibe-growth-series-bench-")
    )
    work_dir.mkdir(parents=True, exist_ok=True)

    series_results: dict[str, list[dict[str, Any]]] = {}
    all_parity_ok = True

    try:
        for series_name in series_list:
            suite_key = "growth_inbox" if series_name == "inbox" else "growth_scheduled_owner"
            points_out: list[dict[str, Any]] = []
            for label, n_rows in scale_points:
                pt_dir = work_dir / f"{series_name}_{label}_{n_rows}"
                pt_dir.mkdir(parents=True, exist_ok=True)
                spec = _growth_spec_for_point(series_name, n_rows, args.seed)

                canonical_db = pt_dir / "canonical.sqlite"
                base_db = pt_dir / "base.sqlite"
                _spawn_worker(
                    worker_python=worker_python,
                    repo_path=base_path,
                    avibe_home=pt_dir / "home_init",
                    worker_args=["init-db", "--db", str(canonical_db)],
                )
                seed_info = seed_synthetic_db(canonical_db, spec)
                shutil.copy2(canonical_db, base_db)

                base_cfg = pt_dir / "base_cfg.json"
                base_out = pt_dir / "base_out.json"
                base_cfg.write_text(
                    json.dumps(
                        {
                            "db_path": str(base_db),
                            "suite": suite_key,
                            "anchors": seed_info["anchors"],
                            "warmup": args.warmup,
                            "iterations": args.iterations,
                        }
                    ),
                    encoding="utf-8",
                )
                _spawn_worker(
                    worker_python=worker_python,
                    repo_path=base_path,
                    avibe_home=pt_dir / "home_base",
                    worker_args=["run-suite", "--config", str(base_cfg), "--out", str(base_out)],
                )
                base_res = json.loads(base_out.read_text(encoding="utf-8"))

                cand_res = None
                parity_map: dict[str, dict[str, Any]] = {}
                if cand_path is not None:
                    cand_db = pt_dir / "candidate.sqlite"
                    shutil.copy2(canonical_db, cand_db)
                    cand_cfg = pt_dir / "cand_cfg.json"
                    cand_out = pt_dir / "cand_out.json"
                    cand_cfg.write_text(
                        json.dumps(
                            {
                                "db_path": str(cand_db),
                                "suite": suite_key,
                                "anchors": seed_info["anchors"],
                                "warmup": args.warmup,
                                "iterations": args.iterations,
                            }
                        ),
                        encoding="utf-8",
                    )
                    _spawn_worker(
                        worker_python=worker_python,
                        repo_path=cand_path,
                        avibe_home=pt_dir / "home_candidate",
                        worker_args=["run-suite", "--config", str(cand_cfg), "--out", str(cand_out)],
                    )
                    cand_res = json.loads(cand_out.read_text(encoding="utf-8"))
                    for cname in base_res["cases"]:
                        diffs = compute_parity_diff(
                            base_res["cases"][cname]["parity_result"],
                            cand_res["cases"][cname]["parity_result"],
                        )
                        ok = len(diffs) == 0
                        if not ok:
                            all_parity_ok = False
                        parity_map[cname] = {"ok": ok, "diffs": diffs}

                points_out.append(
                    {
                        "scale_label": label,
                        "primary_rows": n_rows,
                        "seed": seed_info,
                        "base": base_res,
                        "candidate": cand_res,
                        "parity": parity_map,
                    }
                )
                # Free large point DBs promptly between points unless --keep-db
                if not args.keep_db:
                    shutil.rmtree(pt_dir, ignore_errors=True)

            series_results[series_name] = points_out

        report = {
            "meta": {
                "mode": "growth",
                "preset": args.preset,
                "series": args.series,
                "scale_points": scale_points,
                "seed": args.seed,
                "warmup": args.warmup,
                "iterations": args.iterations,
                "base_path": str(base_path),
                "base_rev": _git_short_rev(base_path),
                "candidate_path": str(cand_path) if cand_path else None,
                "candidate_rev": _git_short_rev(cand_path) if cand_path else None,
            },
            "parity_all_passed": all_parity_ok,
            "series": series_results,
        }
        md_text = _render_growth_markdown(report)
        if args.json_out:
            out_p = Path(args.json_out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.md_out:
            out_p = Path(args.md_out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(md_text, encoding="utf-8")
        if not args.quiet:
            print(md_text)
        if cand_path is not None and args.fail_on_parity_mismatch and not all_parity_ok:
            return 2
        return 0
    finally:
        if created_tmp and not args.keep_db:
            shutil.rmtree(work_dir, ignore_errors=True)


def cmd_worker(args: argparse.Namespace) -> int:
    if args.worker_action == "init-db":
        _worker_init_db(Path(args.db))
        return 0
    if args.worker_action == "run-suite":
        _worker_run_suite(Path(args.config), Path(args.out))
        return 0
    raise SystemExit(f"Unknown worker action: {args.worker_action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reproducible Avibe SQLite backend read benchmark & semantic parity harness."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # compare subcommand
    p_cmp = sub.add_parser("compare", help="Compare --base vs --candidate on identical synthetic DB.")
    p_cmp.add_argument("--base", required=True, help="Path to base Avibe checkout (e.g. 28852fd47).")
    p_cmp.add_argument("--candidate", required=True, help="Path to candidate Avibe checkout/worktree.")
    p_cmp.add_argument("--preset", choices=sorted(COMPARE_PRESETS.keys()), default="tiny")
    p_cmp.add_argument("--sessions", type=int, default=None)
    p_cmp.add_argument("--messages", type=int, default=None)
    p_cmp.add_argument("--turns", type=int, default=None)
    p_cmp.add_argument("--runs", type=int, default=None)
    p_cmp.add_argument("--definitions", type=int, default=None)
    p_cmp.add_argument("--vault-audit", type=int, default=None)
    p_cmp.add_argument("--show-pages", type=int, default=None)
    p_cmp.add_argument("--show-events", type=int, default=None)
    p_cmp.add_argument("--cases", default=None, help="Optional comma-separated subset of case names.")
    p_cmp.add_argument("--warmup", type=int, default=3)
    p_cmp.add_argument("--iterations", type=int, default=15)
    p_cmp.add_argument("--seed", type=int, default=20261130)
    p_cmp.add_argument("--python", default=None, help="Explicit Python interpreter with avibe deps.")
    p_cmp.add_argument("--work-dir", default=None, help="Optional explicit working dir for temp DBs.")
    p_cmp.add_argument("--keep-db", action="store_true", help="Keep generated temp SQLite DBs.")
    p_cmp.add_argument("--json-out", default=None, help="Write full JSON artifact to this path.")
    p_cmp.add_argument("--md-out", default=None, help="Write Markdown report to this path.")
    p_cmp.add_argument("--quiet", action="store_true", help="Do not print Markdown summary to stdout.")
    p_cmp.add_argument("--allow-heavy-local", action="store_true", help="Override macOS heavy-run guard.")
    p_cmp.add_argument(
        "--no-fail-on-parity-mismatch",
        dest="fail_on_parity_mismatch",
        action="store_false",
        default=True,
    )
    p_cmp.set_defaults(func=cmd_compare)

    # growth subcommand
    p_grw = sub.add_parser(
        "growth",
        help="Separate scaling series on Inbox (10k/100k/1M msgs) and scheduled owner (10k/100k/1M defs).",
    )
    p_grw.add_argument("--base", required=True, help="Path to base Avibe checkout.")
    p_grw.add_argument("--candidate", default=None, help="Optional candidate checkout for A/B growth comparison.")
    p_grw.add_argument("--series", choices=("inbox", "scheduled_owner", "both"), default="both")
    p_grw.add_argument("--preset", choices=sorted(GROWTH_PRESETS.keys()), default="tiny")
    p_grw.add_argument(
        "--scale-points",
        default=None,
        help="Override scale points, e.g. 'small:10000,medium:100000,large:1000000'.",
    )
    p_grw.add_argument("--warmup", type=int, default=2)
    p_grw.add_argument("--iterations", type=int, default=9)
    p_grw.add_argument("--seed", type=int, default=20261130)
    p_grw.add_argument("--python", default=None)
    p_grw.add_argument("--work-dir", default=None)
    p_grw.add_argument("--keep-db", action="store_true")
    p_grw.add_argument("--json-out", default=None)
    p_grw.add_argument("--md-out", default=None)
    p_grw.add_argument("--quiet", action="store_true")
    p_grw.add_argument("--allow-heavy-local", action="store_true")
    p_grw.add_argument(
        "--no-fail-on-parity-mismatch",
        dest="fail_on_parity_mismatch",
        action="store_false",
        default=True,
    )
    p_grw.set_defaults(func=cmd_growth)

    # internal _worker subcommand
    p_wrk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wrk.add_argument("worker_action", choices=("init-db", "run-suite"))
    p_wrk.add_argument("--db", default=None)
    p_wrk.add_argument("--config", default=None)
    p_wrk.add_argument("--out", default=None)
    p_wrk.set_defaults(func=cmd_worker)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
