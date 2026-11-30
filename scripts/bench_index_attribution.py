#!/usr/bin/env python3
"""Per-index SQLite attribution benchmark for PR #4605 candidate 65571b4ba.

Measures each of the 6 candidate indexes (plus alternative column orders / partial
index / query-only distinct-platform prefix seek) in isolation across realistic
10k / 100k / 1M relevant-table-row synthetic fixtures:

- Storage bytes (checkpointed DB delta + sqlite dbstat B-tree bytes if compiled)
- Individual CREATE INDEX build latency (ms)
- Amortized insert cost (paired interleaved A/B rounds against no-index baseline,
  reporting median/mean/stdev/IQR noise and signal-to-noise ratio)
- Actual unchanged application query p50/p95 + EXPLAIN QUERY PLAN before vs after:
  1. agent_runs: ix_agent_runs_created_id
  2. show_session_events: ix_show_session_events_replay (incl. base OR vs tuple-alone vs +index)
  3. messages: ix_messages_unread_all_platforms (type-first) vs (read_at-first) vs
     partial (WHERE read_at IS NULL) vs none + distinct-platform loose-index prefix seek,
     including all-platform 2-type session unread AND VibeyContextHost.user_messages memo EQP
  4. vault_audit: ix_vault_audit_ts_id, ix_vault_audit_secret_ts_id, ix_vault_audit_tombstone
     individually + full 7-config matrix (base OR, tuple-alone, only_tombstone,
     only_secret_ts_id, only_ts_id, secret_ts_id+tombstone, all_three) across owner
     global/per-secret and full non-owner ACL/tombstone pagination paths.

Safety:
- Never reads or copies any real user DB; isolated temporary AVIBE_HOME per worker.
- Refuses heavy presets (>5k rows) on macOS unless --allow-heavy-local is passed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

FIXED_EPOCH_TS = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())

BENCH_SCOPES = tuple(f"avibe::project::proj_attr_{i:02d}" for i in range(6))
HOT_SHOW_SESSION_ID = "ses_attr_hot_show"
TYP_SHOW_SESSION_ID = "ses_attr_typ_show"
TARGET_VAULT_SECRET = "SYNTH_SECRET_03"
DELETED_VAULT_SECRET = "SYNTH_DELETED_00"
OLD_DELETED_VAULT_SECRET = "SYNTH_DELETED_OLD"

PRESET_SCALES: dict[str, list[tuple[str, int]]] = {
    "tiny": [("small", 300), ("medium", 600)],
    "ci": [("small", 10_000), ("medium", 100_000), ("large", 1_000_000)],
}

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


def percentile(values: Sequence[float], q: float) -> float:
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
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def summarize_ms(samples: Sequence[float]) -> dict[str, float | int]:
    if not samples:
        return {"n": 0, "min_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "mean_ms": 0.0, "stdev_ms": 0.0, "max_ms": 0.0}
    return {
        "n": len(samples),
        "min_ms": round(min(samples), 4),
        "p50_ms": round(percentile(samples, 50.0), 4),
        "p95_ms": round(percentile(samples, 95.0), 4),
        "mean_ms": round(statistics.fmean(samples), 4),
        "stdev_ms": round(statistics.stdev(samples), 4) if len(samples) > 1 else 0.0,
        "max_ms": round(max(samples), 4),
    }


def normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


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


def checkpoint_size_bytes(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    total = db_path.stat().st_size
    for suffix in ("-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            total += p.stat().st_size
    return total


def dbstat_object_bytes(db_path: Path, object_name: str) -> int | None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT SUM(pgsize) FROM dbstat WHERE name = ?", (object_name,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _insert_rows(
    conn: sqlite3.Connection,
    table: str,
    keys: Sequence[str],
    rows: Iterable[tuple[Any, ...]],
    batch_size: int = 10_000,
) -> int:
    sql = f"INSERT OR IGNORE INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})"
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


def _seed_parent_scopes_and_sessions(conn: sqlite3.Connection, n_sessions: int) -> list[str]:
    base_ts = FIXED_EPOCH_TS
    scope_cols = _table_columns(conn, "scopes")
    scope_keys = [
        k for k in (
            "id", "platform", "scope_type", "native_id", "display_name",
            "is_private", "supports_threads", "metadata_json",
            "first_seen_at", "last_seen_at", "updated_at",
        )
        if k in scope_cols
    ]
    ts_90d = _iso_from_epoch_us(base_ts - 90 * 86400)
    ts_now = _iso_from_epoch_us(base_ts)
    _insert_rows(
        conn,
        "scopes",
        scope_keys,
        [
            tuple(
                {
                    "id": sc,
                    "platform": "avibe",
                    "scope_type": "project",
                    "native_id": f"proj_attr_{i:02d}",
                    "display_name": f"Attr Project {i:02d}",
                    "is_private": 0,
                    "supports_threads": 1,
                    "metadata_json": "{}",
                    "first_seen_at": ts_90d,
                    "last_seen_at": ts_now,
                    "updated_at": ts_now,
                }[k]
                for k in scope_keys
            )
            for i, sc in enumerate(BENCH_SCOPES)
        ],
    )

    sess_cols = _table_columns(conn, "agent_sessions")
    sess_keys = [
        k for k in (
            "id", "scope_id", "agent_name", "agent_backend", "agent_variant",
            "session_anchor", "workdir", "native_session_id", "title", "status",
            "visibility", "pinned", "agent_status", "metadata_json",
            "created_at", "updated_at", "last_active_at",
        )
        if k in sess_cols
    ]

    sids: list[str] = [HOT_SHOW_SESSION_ID, TYP_SHOW_SESSION_ID]

    def _gen() -> Iterable[tuple[Any, ...]]:
        for idx, sid in enumerate((HOT_SHOW_SESSION_ID, TYP_SHOW_SESSION_ID)):
            rmap = {
                "id": sid,
                "scope_id": BENCH_SCOPES[0],
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "agent_variant": "default",
                "session_anchor": f"anc_{sid}",
                "workdir": "/tmp/bench",
                "native_session_id": f"nat_{sid}",
                "title": f"Show {idx}",
                "status": "active",
                "visibility": "foreground",
                "pinned": 0,
                "agent_status": "idle",
                "metadata_json": "{}",
                "created_at": ts_90d,
                "updated_at": ts_now,
                "last_active_at": ts_now,
            }
            yield tuple(rmap[k] for k in sess_keys)
        for i in range(max(10, n_sessions - 2)):
            sid = f"ses_attr_{i:05d}"
            sids.append(sid)
            status = "archived" if (i % 5 == 4) else "active"
            vis = "background" if (status == "active" and i % 4 == 3) else "foreground"
            rmap = {
                "id": sid,
                "scope_id": BENCH_SCOPES[i % len(BENCH_SCOPES)],
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "agent_variant": "default",
                "session_anchor": f"anc_attr_{i:05d}",
                "workdir": "/tmp/bench",
                "native_session_id": f"nat_attr_{i:05d}",
                "title": f"Attr Session {i}",
                "status": status,
                "visibility": vis,
                "pinned": 0,
                "agent_status": "idle",
                "metadata_json": "{}",
                "created_at": ts_90d,
                "updated_at": ts_now,
                "last_active_at": ts_now,
            }
            yield tuple(rmap[k] for k in sess_keys)

    _insert_rows(conn, "agent_sessions", sess_keys, _gen())
    return sids


# ---------------------------------------------------------------------------
# Group-specific Seeders + Insert Workloads
# ---------------------------------------------------------------------------


def seed_agent_runs_db(db_path: Path, n_rows: int) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")

    sids = _seed_parent_scopes_and_sessions(conn, 200)
    s_len = len(sids)
    base_ts = FIXED_EPOCH_TS
    start_sec = base_ts - 75 * 86400
    span_sec = 75 * 86400

    run_cols = _table_columns(conn, "agent_runs")
    run_keys = [
        k for k in (
            "id", "definition_id", "run_type", "status", "source_kind", "source_actor",
            "agent_name", "agent_backend", "session_id", "prompt", "message",
            "cancel_requested", "created_at", "started_at", "completed_at",
            "updated_at", "metadata_json",
        )
        if k in run_cols
    ]
    run_types = ["agent_run"] * 13 + ["scheduled"] * 4 + ["watch"] * 2 + ["watch_runtime"] * 1

    def _gen() -> Iterable[tuple[Any, ...]]:
        for i in range(n_rows):
            rtype = run_types[i % 20]
            t_i = (i - 1) if (i >= n_rows - 200 and i % 5 == 1) else i
            ts = _iso_from_epoch_us(start_sec + (t_i * span_sec) // max(1, n_rows))
            sid = sids[i % s_len]
            rmap = {
                "id": f"run_attr_{i:08d}",
                "definition_id": None,
                "run_type": rtype,
                "status": "succeeded" if (i % 16 != 15) else "failed",
                "source_kind": "agent",
                "source_actor": sids[(i + 1) % s_len],
                "agent_name": "vibey",
                "agent_backend": "vibey",
                "session_id": sid,
                "prompt": f"Prompt {i}",
                "message": f"Message {i}",
                "cancel_requested": 0,
                "created_at": ts,
                "started_at": ts,
                "completed_at": ts,
                "updated_at": ts,
                "metadata_json": "{}",
            }
            yield tuple(rmap[k] for k in run_keys)

    _insert_rows(conn, "agent_runs", run_keys, _gen())
    conn.commit()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return {"table": "agent_runs", "rows": n_rows, "insert_keys": run_keys}


def build_agent_runs_insert_batch(keys: Sequence[str], batch_size: int) -> list[tuple[Any, ...]]:
    base_ts = FIXED_EPOCH_TS + 100
    rows = []
    for i in range(batch_size):
        ts = _iso_from_epoch_us(base_ts + i)
        rmap = {
            "id": f"run_ins_{i:06d}",
            "definition_id": None,
            "run_type": "agent_run" if (i % 10 != 0) else "watch_runtime",
            "status": "succeeded",
            "source_kind": "agent",
            "source_actor": "ses_attr_00001",
            "agent_name": "vibey",
            "agent_backend": "vibey",
            "session_id": "ses_attr_00000",
            "prompt": f"Insert prompt {i}",
            "message": f"Insert msg {i}",
            "cancel_requested": 0,
            "created_at": ts,
            "started_at": ts,
            "completed_at": ts,
            "updated_at": ts,
            "metadata_json": "{}",
        }
        rows.append(tuple(rmap[k] for k in keys))
    return rows


def seed_show_events_db(db_path: Path, n_rows: int) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")

    sids = _seed_parent_scopes_and_sessions(conn, 80)
    show_sids = sids[:60]
    other_sids = show_sids[2:]
    other_len = len(other_sids)
    base_ts = FIXED_EPOCH_TS

    # Hot session gets 20% of rows (2k / 20k / 200k), typical session gets 1% (100 / 1k / 10k)
    hot_n = max(40, n_rows // 5)
    typ_n = max(20, n_rows // 100)
    rem_n = max(0, n_rows - hot_n - typ_n)

    sse_cols = _table_columns(conn, "show_session_events")
    sse_keys = [
        k for k in (
            "id", "session_id", "event_type", "actor", "scope",
            "anchor_json", "payload_json", "transcript_text",
            "message_id", "delivery_id", "created_at",
        )
        if k in sse_cols
    ]

    def _gen() -> Iterable[tuple[Any, ...]]:
        # Hot show session (intentional timestamp ties every 7th row)
        for j in range(hot_n):
            t_j = (j - 1) if (j > 0 and j % 7 == 0) else j
            ts = _iso_from_epoch_us(base_ts - (hot_n - t_j) * 5)
            rmap = {
                "id": f"ev_hot_{j:08d}",
                "session_id": HOT_SHOW_SESSION_ID,
                "event_type": "assistant.mark.created" if (j % 3 != 0) else "human.annotation.created",
                "actor": "assistant" if (j % 3 != 0) else "human",
                "scope": "default",
                "anchor_json": "{}",
                "payload_json": f'{{"body":"Hot event {j}"}}',
                "transcript_text": f"Hot event {j}",
                "message_id": None,
                "delivery_id": None,
                "created_at": ts,
            }
            yield tuple(rmap[k] for k in sse_keys)
        # Typical show session
        for j in range(typ_n):
            t_j = (j - 1) if (j > 0 and j % 7 == 0) else j
            ts = _iso_from_epoch_us(base_ts - (typ_n - t_j) * 5)
            rmap = {
                "id": f"ev_typ_{j:08d}",
                "session_id": TYP_SHOW_SESSION_ID,
                "event_type": "assistant.mark.created",
                "actor": "assistant",
                "scope": "default",
                "anchor_json": "{}",
                "payload_json": f'{{"body":"Typ event {j}"}}',
                "transcript_text": f"Typ event {j}",
                "message_id": None,
                "delivery_id": None,
                "created_at": ts,
            }
            yield tuple(rmap[k] for k in sse_keys)
        # Remaining events across other show sessions
        for k in range(rem_n):
            sid = other_sids[k % other_len]
            ts = _iso_from_epoch_us(base_ts - 30 * 86400 + k * 2)
            rmap = {
                "id": f"ev_oth_{k:08d}",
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

    _insert_rows(conn, "show_session_events", sse_keys, _gen())
    conn.commit()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return {
        "table": "show_session_events",
        "rows": n_rows,
        "hot_rows": hot_n,
        "typ_rows": typ_n,
        "hot_mid_id": f"ev_hot_{hot_n // 2:08d}",
        "typ_mid_id": f"ev_typ_{typ_n // 2:08d}",
        "insert_keys": sse_keys,
    }


def build_show_events_insert_batch(keys: Sequence[str], batch_size: int) -> list[tuple[Any, ...]]:
    base_ts = FIXED_EPOCH_TS + 100
    rows = []
    for i in range(batch_size):
        ts = _iso_from_epoch_us(base_ts + i)
        rmap = {
            "id": f"ev_ins_{i:06d}",
            "session_id": HOT_SHOW_SESSION_ID,
            "event_type": "assistant.mark.created",
            "actor": "assistant",
            "scope": "default",
            "anchor_json": "{}",
            "payload_json": f'{{"seq":{i}}}',
            "transcript_text": f"Ins {i}",
            "message_id": None,
            "delivery_id": None,
            "created_at": ts,
        }
        rows.append(tuple(rmap[k] for k in keys))
    return rows


def seed_messages_db(db_path: Path, n_rows: int) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")

    n_sessions = max(60, min(4_592, n_rows // 150))
    sids = _seed_parent_scopes_and_sessions(conn, n_sessions)
    active_fg = [
        s for s in sids
        if not (
            s.startswith("ses_attr_")
            and s.split("_")[-1].isdigit()
            and (int(s.split("_")[-1]) % 5 == 4 or int(s.split("_")[-1]) % 4 == 3)
        )
    ]
    s_len = len(sids)
    base_ts = FIXED_EPOCH_TS
    start_sec = base_ts - 80 * 86400
    span_sec = 80 * 86400

    msg_cols = _table_columns(conn, "messages")
    msg_keys = [
        k for k in (
            "id", "scope_id", "session_id", "platform", "author", "type", "source",
            "content_text", "content_json", "metadata_json",
            "created_at", "updated_at", "delivered_at", "read_at",
        )
        if k in msg_cols
    ]

    type_cycle = (
        [("user", "user", "web")] * 21
        + [("agent", "result", "agent")] * 19
        + [("agent", "assistant", "agent")] * 5
        + [("agent", "notify", "agent")] * 2
        + [("agent", "error", "agent")] * 2
        + [("harness", "harness", "harness")] * 1
    )
    memo_ids: list[str] = []

    def _gen() -> Iterable[tuple[Any, ...]]:
        # 3 special memo candidate rows (user, harness, agent_initiated) for memo EQP test
        for idx, (mtype, author, body) in enumerate(
            (
                ("user", "user", "keep public API stable"),
                ("harness", "harness", "watch trigger text"),
                ("agent_initiated", "harness", "delegated trigger text"),
            )
        ):
            mid = f"msg_memo_{idx:03d}"
            memo_ids.append(mid)
            ts = _iso_from_epoch_us(base_ts - 60 + idx)
            rmap = {
                "id": mid,
                "scope_id": BENCH_SCOPES[0],
                "session_id": active_fg[0],
                "platform": "avibe",
                "author": author,
                "type": mtype,
                "source": "web" if author == "user" else "harness",
                "content_text": body,
                "content_json": '{"text":"' + body + '"}',
                "metadata_json": "{}",
                "created_at": ts,
                "updated_at": ts,
                "delivered_at": ts,
                "read_at": ts,
            }
            yield tuple(rmap[k] for k in msg_keys)

        # 30 unread rows across avibe, slack, discord (mix of 'result' and 'error')
        unread_n = min(30, max(10, n_rows // 20))
        platforms_cycle = ("avibe", "avibe", "avibe", "slack", "discord")
        for j in range(unread_n):
            sid = active_fg[j % len(active_fg)]
            plat = platforms_cycle[j % len(platforms_cycle)]
            mtype = "result" if (j % 3 != 0) else "error"
            ts = _iso_from_epoch_us(base_ts - 300 + j)
            rmap = {
                "id": f"msg_unr_{j:06d}",
                "scope_id": BENCH_SCOPES[j % len(BENCH_SCOPES)],
                "session_id": sid,
                "platform": plat,
                "author": "agent",
                "type": mtype,
                "source": "agent",
                "content_text": f"Unread {mtype} on {plat} #{j}",
                "content_json": f'{{"text":"Unread {j}"}}',
                "metadata_json": "{}",
                "created_at": ts,
                "updated_at": ts,
                "delivered_at": ts,
                "read_at": None,
            }
            yield tuple(rmap[k] for k in msg_keys)

        rem = max(0, n_rows - 3 - unread_n)
        for k in range(rem):
            sid = sids[k % s_len]
            author, mtype, source = type_cycle[k % 50]
            # 95% avibe, 3% slack, 2% discord
            m = k % 100
            plat = "avibe" if m < 95 else ("slack" if m < 98 else "discord")
            ts = _iso_from_epoch_us(start_sec + (k * span_sec) // max(1, rem))
            rmap = {
                "id": f"msg_attr_{k:08d}",
                "scope_id": BENCH_SCOPES[k % len(BENCH_SCOPES)],
                "session_id": sid,
                "platform": plat,
                "author": author,
                "type": mtype,
                "source": source,
                "content_text": f"Msg {k}",
                "content_json": f'{{"text":"Msg {k}"}}',
                "metadata_json": "{}",
                "created_at": ts,
                "updated_at": ts,
                "delivered_at": ts,
                "read_at": ts,
            }
            yield tuple(rmap[k] for k in msg_keys)

    _insert_rows(conn, "messages", msg_keys, _gen())
    if _table_columns(conn, "message_search_dirty"):
        conn.execute("DELETE FROM message_search_dirty")
    conn.commit()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return {"table": "messages", "rows": n_rows, "memo_ids": memo_ids, "insert_keys": msg_keys}


def build_messages_insert_batch(keys: Sequence[str], batch_size: int) -> list[tuple[Any, ...]]:
    base_ts = FIXED_EPOCH_TS + 100
    rows = []
    for i in range(batch_size):
        ts = _iso_from_epoch_us(base_ts + i)
        is_user = (i % 2 == 0)
        # 5% unread agent results (realistic mix of read & unread writes)
        read_at = None if ((not is_user) and (i % 20 == 1)) else ts
        rmap = {
            "id": f"msg_ins_{i:06d}",
            "scope_id": BENCH_SCOPES[i % len(BENCH_SCOPES)],
            "session_id": "ses_attr_00000",
            "platform": "avibe" if (i % 20 != 0) else "slack",
            "author": "user" if is_user else "agent",
            "type": "user" if is_user else "result",
            "source": "web" if is_user else "agent",
            "content_text": f"Ins msg {i}",
            "content_json": f'{{"text":"Ins msg {i}"}}',
            "metadata_json": "{}",
            "created_at": ts,
            "updated_at": ts,
            "delivered_at": ts,
            "read_at": read_at,
        }
        rows.append(tuple(rmap[k] for k in keys))
    return rows


def seed_vault_audit_db(db_path: Path, n_rows: int) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")

    base_ts = FIXED_EPOCH_TS
    ts_now = _iso_from_epoch_us(base_ts)
    active_secrets = [f"SYNTH_SECRET_{i:02d}" for i in range(25)]
    # 8 deleted secrets (with tombstones) + 1 old/un-tombstoned secret name (no recent deleted event)
    deleted_secrets = [DELETED_VAULT_SECRET] + [f"SYNTH_DELETED_{i:02d}" for i in range(1, 8)]

    vs_cols = _table_columns(conn, "vault_secrets")
    if vs_cols:
        vs_keys = [
            k for k in ("id", "name", "kind", "protection", "source", "created_at", "updated_at")
            if k in vs_cols
        ]
        _insert_rows(
            conn,
            "vault_secrets",
            vs_keys,
            [
                tuple(
                    {
                        "id": f"vsec_attr_{i:03d}",
                        "name": sname,
                        "kind": "static",
                        "protection": "standard",
                        "source": "manual",
                        "created_at": ts_now,
                        "updated_at": ts_now,
                    }[k]
                    for k in vs_keys
                )
                for i, sname in enumerate(active_secrets)
            ],
        )

    va_cols = _table_columns(conn, "vault_audit")
    va_keys = [
        k for k in ("id", "ts", "event", "secret_name", "requester", "delivery", "request_id", "grant_id")
        if k in va_cols
    ]

    def _allowed_snapshot(secret_name: str, res_id: str) -> str:
        return json.dumps({
            "mode": "env",
            "_resource_access_snapshot": {
                "version": 1,
                "resources": [
                    {
                        "name": secret_name,
                        "resource_id": res_id,
                        "policy": {
                            "resource_kind": "vault_secret",
                            "resource_id": res_id,
                            "access_level": "private",
                            "owner_user_id": "usr_bench_editor",
                            "organization_id": None,
                            "group_ids": [],
                        },
                    }
                ],
            },
        })

    def _denied_snapshot(secret_name: str, res_id: str) -> str:
        return json.dumps({
            "mode": "env",
            "_resource_access_snapshot": {
                "version": 1,
                "resources": [
                    {
                        "name": secret_name,
                        "resource_id": res_id,
                        "policy": {
                            "resource_kind": "vault_secret",
                            "resource_id": res_id,
                            "access_level": "private",
                            "owner_user_id": "usr_someone_else",
                            "organization_id": None,
                            "group_ids": [],
                        },
                    }
                ],
            },
        })

    allowed_deleted_tombstone = _allowed_snapshot(DELETED_VAULT_SECRET, "vsec_del_00")
    denied_other_tombstones = {
        s: _denied_snapshot(s, f"vsec_del_{idx:02d}") for idx, s in enumerate(deleted_secrets[1:], start=1)
    }
    all_secrets = active_secrets + deleted_secrets + [OLD_DELETED_VAULT_SECRET]
    sec_len = len(all_secrets)

    def _gen() -> Iterable[tuple[Any, ...]]:
        # Put an OLD deleted tombstone for OLD_DELETED_VAULT_SECRET near the very beginning of history!
        yield tuple(
            {
                "id": "vau_old_tombstone_0",
                "ts": _iso_from_epoch_us(base_ts - 90 * 86400),
                "event": "deleted",
                "secret_name": OLD_DELETED_VAULT_SECRET,
                "requester": "agent:vibey",
                "delivery": _denied_snapshot(OLD_DELETED_VAULT_SECRET, "vsec_del_old"),
                "request_id": None,
                "grant_id": None,
            }[k]
            for k in va_keys
        )

        # Tail window: 600 recent rows where non-owner ACL pagination walks ~12 batches,
        # evaluates tombstones for deleted_secrets + OLD_DELETED_VAULT_SECRET, and finds 25
        # accessible rows (both globally and for DELETED_VAULT_SECRET) so pagination terminates
        # deterministically with len == 25 even at 1,000,000 rows!
        tail_n = min(600, max(60, n_rows // 4))
        bulk_n = max(0, n_rows - 1 - tail_n)
        start_sec = base_ts - 89 * 86400
        span_sec = 88 * 86400

        for i in range(bulk_n):
            t_i = (i // 3) * 3  # 3-way timestamp ties
            ts = _iso_from_epoch_us(start_sec + (t_i * span_sec) // max(1, bulk_n))
            sname = all_secrets[i % sec_len]
            rmap = {
                "id": f"vau_attr_{i:08d}",
                "ts": ts,
                "event": "delivered" if (i % 10 != 0) else "granted",
                "secret_name": sname,
                "requester": "agent:vibey",
                "delivery": '{"mode":"env"}',
                "request_id": None,
                "grant_id": None,
            }
            yield tuple(rmap[k] for k in va_keys)

        # Place deleted tombstones for deleted_secrets[1:] near top of bulk
        for idx, ds in enumerate(deleted_secrets[1:], start=1):
            ts = _iso_from_epoch_us(base_ts - 700 - idx)
            rmap = {
                "id": f"vau_tomb_{idx:03d}",
                "ts": ts,
                "event": "deleted",
                "secret_name": ds,
                "requester": "agent:vibey",
                "delivery": denied_other_tombstones[ds],
                "request_id": None,
                "grant_id": None,
            }
            yield tuple(rmap[k] for k in va_keys)

        # Tail rows (newest 600 rows, ascending timestamps so higher j = newer):
        # - For j in [0..tail_n-1]:
        #   - Every 15th row (and 25 rows of DELETED_VAULT_SECRET scattered in the bottom half of tail)
        #     has NO inline snapshot so _require_audit_row_access hits _deleted_audit_policy_snapshot!
        #   - Specifically: DELETED_VAULT_SECRET's tombstone grants usr_bench_editor access!
        #   - Put DELETED_VAULT_SECRET's deleted tombstone at j = tail_n - 50 (with 50 rows above it,
        #     and 400 denied rows of other secrets/deleted secrets interleaved so global non-owner
        #     paginates ~10 batches & hits tombstones of all deleted_secrets + OLD_DELETED_VAULT_SECRET!)
        #   - And for per-secret DELETED_VAULT_SECRET non-owner: put 350 denied-snapshot rows of
        #     DELETED_VAULT_SECRET above 30 no-snapshot rows of DELETED_VAULT_SECRET so per-secret
        #     non-owner paginates ~8 batches via (ts, id) < cursor AND resolves tombstone!
        denied_del00 = _denied_snapshot(DELETED_VAULT_SECRET, "vsec_del_00")
        for j in range(tail_n):
            # Intentional 4-way timestamp ties near the top
            t_j = (j // 4) * 4 if (j >= tail_n - 40) else j
            ts = _iso_from_epoch_us(base_ts - tail_n + t_j)
            if j == tail_n - 2:
                sname, ev, dlv = DELETED_VAULT_SECRET, "deleted", allowed_deleted_tombstone
            elif j < 35:
                # 35 accessible rows for DELETED_VAULT_SECRET (resolved via tombstone!)
                sname, ev, dlv = DELETED_VAULT_SECRET, "delivered", '{"mode":"env"}'
            elif j < 360 and (j % 2 == 0):
                # ~162 denied rows for DELETED_VAULT_SECRET (forces ~4-5 batches on per-secret non-owner)
                sname, ev, dlv = DELETED_VAULT_SECRET, "delivered", denied_del00
            elif j % 7 == 0:
                sname, ev, dlv = OLD_DELETED_VAULT_SECRET, "delivered", '{"mode":"env"}'
            elif j % 5 == 0:
                ds = deleted_secrets[1 + (j % len(deleted_secrets[1:]))]
                sname, ev, dlv = ds, "delivered", '{"mode":"env"}'
            elif j % 3 == 0:
                sname, ev, dlv = TARGET_VAULT_SECRET, "delivered", '{"mode":"env"}'
            else:
                sname, ev, dlv = active_secrets[j % len(active_secrets)], "delivered", '{"mode":"env"}'
            rmap = {
                "id": f"vau_tail_{j:06d}",
                "ts": ts,
                "event": ev,
                "secret_name": sname,
                "requester": "agent:vibey",
                "delivery": dlv,
                "request_id": None,
                "grant_id": None,
            }
            yield tuple(rmap[k] for k in va_keys)

    _insert_rows(conn, "vault_audit", va_keys, _gen())
    conn.commit()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return {"table": "vault_audit", "rows": n_rows, "insert_keys": va_keys}


def build_vault_audit_insert_batch(keys: Sequence[str], batch_size: int) -> list[tuple[Any, ...]]:
    base_ts = FIXED_EPOCH_TS + 100
    rows = []
    for i in range(batch_size):
        ts = _iso_from_epoch_us(base_ts + i)
        rmap = {
            "id": f"vau_ins_{i:06d}",
            "ts": ts,
            "event": "delivered" if (i % 50 != 0) else "deleted",
            "secret_name": f"SYNTH_SECRET_{i % 25:02d}",
            "requester": "agent:vibey",
            "delivery": '{"mode":"env"}',
            "request_id": None,
            "grant_id": None,
        }
        rows.append(tuple(rmap[k] for k in keys))
    return rows


# ---------------------------------------------------------------------------
# Worker: Measure Index Build, Storage, Paired A/B Insert Cost, and Query p50/EQP
# ---------------------------------------------------------------------------


def _measure_paired_insert_ab(
    *,
    db_off: Path,
    db_on: Path,
    table: str,
    keys: Sequence[str],
    batch: Sequence[tuple[Any, ...]],
    rounds: int,
) -> dict[str, Any]:
    """Interleaved paired A/B insert benchmark (timed inside BEGIN..before ROLLBACK)."""
    sql = f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})"
    conn_off = sqlite3.connect(str(db_off))
    conn_on = sqlite3.connect(str(db_on))
    for c in (conn_off, conn_on):
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA busy_timeout = 5000")

    def _run_one(conn: sqlite3.Connection) -> float:
        conn.execute("BEGIN")
        try:
            t0 = time.perf_counter()
            conn.executemany(sql, batch)
            dt_ms = (time.perf_counter() - t0) * 1000.0
        finally:
            conn.execute("ROLLBACK")
        return dt_ms

    try:
        # 1 warmup round on each side
        _run_one(conn_off)
        _run_one(conn_on)

        off_ms: list[float] = []
        on_ms: list[float] = []
        deltas_ms: list[float] = []
        for r in range(rounds):
            # Alternate order (AB, BA, AB, BA...) to cancel order effects
            if r % 2 == 0:
                a = _run_one(conn_off)
                b = _run_one(conn_on)
            else:
                b = _run_one(conn_on)
                a = _run_one(conn_off)
            off_ms.append(a)
            on_ms.append(b)
            deltas_ms.append(b - a)
    finally:
        conn_off.close()
        conn_on.close()

    n_ins = max(1, len(batch))
    off_us = [x * 1000.0 / n_ins for x in off_ms]
    on_us = [x * 1000.0 / n_ins for x in on_ms]
    delta_us = [x * 1000.0 / n_ins for x in deltas_ms]

    med_off = percentile(off_us, 50.0)
    med_on = percentile(on_us, 50.0)
    med_delta = percentile(delta_us, 50.0)
    mean_delta = statistics.fmean(delta_us)
    stdev_delta = statistics.stdev(delta_us) if len(delta_us) > 1 else 0.0
    iqr_delta = percentile(delta_us, 75.0) - percentile(delta_us, 25.0)
    pct_delta = (med_delta / med_off * 100.0) if med_off > 0 else 0.0
    snr = abs(mean_delta) / stdev_delta if stdev_delta > 0 else float("inf")

    return {
        "batch_size": n_ins,
        "rounds": rounds,
        "off_p50_us_per_row": round(med_off, 3),
        "off_stdev_us_per_row": round(statistics.stdev(off_us), 3) if len(off_us) > 1 else 0.0,
        "on_p50_us_per_row": round(med_on, 3),
        "on_stdev_us_per_row": round(statistics.stdev(on_us), 3) if len(on_us) > 1 else 0.0,
        "delta_p50_us_per_row": round(med_delta, 3),
        "delta_mean_us_per_row": round(mean_delta, 3),
        "delta_stdev_us_per_row": round(stdev_delta, 3),
        "delta_iqr_us_per_row": round(iqr_delta, 3),
        "delta_pct": round(pct_delta, 2),
        "signal_to_noise": round(snr, 2) if math.isfinite(snr) else 999.0,
    }


def _build_index_and_measure(db_path: Path, index_name: str, create_sql: str) -> dict[str, Any]:
    pre_bytes = checkpoint_size_bytes(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        t0 = time.perf_counter()
        conn.execute(create_sql)
        conn.commit()
        build_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    finally:
        conn.close()
    post_bytes = checkpoint_size_bytes(db_path)
    dbstat_b = dbstat_object_bytes(db_path, index_name)
    delta_b = post_bytes - pre_bytes
    return {
        "index_name": index_name,
        "ddl": create_sql,
        "build_ms": build_ms,
        "pre_db_bytes": pre_bytes,
        "post_db_bytes": post_bytes,
        "storage_delta_bytes": delta_b,
        "storage_delta_mb": round(delta_b / (1024 * 1024), 3),
        "dbstat_bytes": dbstat_b,
        "dbstat_mb": round(dbstat_b / (1024 * 1024), 3) if dbstat_b is not None else None,
    }


def _explain_statements(db_path: Path, captured: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA query_only = ON")
    out: list[dict[str, Any]] = []
    try:
        for stmt, params in captured:
            trimmed = stmt.lstrip().upper()
            if trimmed.startswith(("PRAGMA ", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")):
                continue
            cur = conn.cursor()
            rows = cur.execute(f"EXPLAIN QUERY PLAN {stmt}", params or ()).fetchall()
            cur.close()
            out.append(
                {
                    "sql": normalize_sql(stmt),
                    "params": normalize_json_value(params),
                    "plan": [str(r[3]) for r in rows],
                }
            )
    finally:
        conn.close()
    return out


def _bench_query(
    *,
    db_path: Path,
    engines: Sequence[Any],
    fn: Callable[[], Any],
    warmup: int,
    iterations: int,
    summarize_result: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    from sqlalchemy import event

    captured: list[tuple[str, Any]] = []

    def _cap(_conn, _cursor, statement, parameters, _context, executemany):
        captured.append((statement, parameters if not executemany else (parameters[0] if parameters else None)))

    for eng in engines:
        event.listen(eng, "before_cursor_execute", _cap)
    try:
        probe = fn()
    finally:
        for eng in engines:
            event.remove(eng, "before_cursor_execute", _cap)

    explained = _explain_statements(db_path, captured)

    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)

    return {
        "timings": summarize_ms(samples),
        "sql_count": len(explained),
        "statements": explained,
        "result_summary": summarize_result(probe) if summarize_result else normalize_json_value(probe),
    }


def _worker_init_base_schema(db_path: Path) -> None:
    from storage.migrations import ensure_background_indexes, run_migrations

    run_migrations(db_path)
    ensure_background_indexes(db_path)


def _worker_run_queries(cfg_path: Path, out_path: Path) -> None:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    group = cfg["group"]
    db_path = Path(cfg["db_path"])
    meta = cfg["meta"]
    warmup = int(cfg["warmup"])
    iterations = int(cfg["iterations"])
    include_distinct_prefix = bool(cfg.get("include_distinct_prefix", False))

    from storage.db import create_sqlite_engine

    engine = create_sqlite_engine(db_path)
    out: dict[str, Any] = {}

    try:
        if group == "agent_runs":
            from storage.background import SQLiteBackgroundTaskStore
            from storage.pagination import PageRequest

            store = SQLiteBackgroundTaskStore(db_path, read_only=True)
            try:
                out["list_runs_page_default"] = _bench_query(
                    db_path=db_path,
                    engines=[store.engine],
                    fn=lambda: store.list_runs_page(
                        exclude_run_type=("watch_runtime",),
                        page_request=PageRequest(page=1, limit=50),
                        newest_first=True,
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda pr: {"count": len(pr.items), "first_id": pr.items[0]["id"] if pr.items else None, "has_more": pr.has_more},
                )
                out["list_runs_page_unfiltered"] = _bench_query(
                    db_path=db_path,
                    engines=[store.engine],
                    fn=lambda: store.list_runs_page(
                        page_request=PageRequest(page=1, limit=50),
                        newest_first=True,
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda pr: {"count": len(pr.items), "first_id": pr.items[0]["id"] if pr.items else None, "has_more": pr.has_more},
                )
            finally:
                store.close()

        elif group == "show_session_events":
            from core.show_session_events import ShowSessionEventStore

            store = ShowSessionEventStore(db_path=db_path, read_only=True)
            try:
                out["show_events_hot_initial"] = _bench_query(
                    db_path=db_path,
                    engines=[store.engine],
                    fn=lambda: store.list(HOT_SHOW_SESSION_ID, after_id=None, limit=500),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r["events"]), "next_after_id": r["next_after_id"]},
                )
                out["show_events_hot_after_id"] = _bench_query(
                    db_path=db_path,
                    engines=[store.engine],
                    fn=lambda: store.list(HOT_SHOW_SESSION_ID, after_id=meta["hot_mid_id"], limit=500),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r["events"]), "next_after_id": r["next_after_id"]},
                )
                out["show_events_typ_after_id"] = _bench_query(
                    db_path=db_path,
                    engines=[store.engine],
                    fn=lambda: store.list(TYP_SHOW_SESSION_ID, after_id=meta["typ_mid_id"], limit=500),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r["events"]), "next_after_id": r["next_after_id"]},
                )
            finally:
                store.close()

        elif group == "messages":
            from sqlalchemy import text
            from storage import messages_service
            from modules.agents.vibey.context import VibeyContextHost

            with engine.connect() as conn:
                out["unread_all_platforms_1type"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: messages_service.unread_counts_by_session(conn, platform=None),
                    warmup=warmup,
                    iterations=iterations,
                )

                orig = messages_service._UNREAD_TYPES
                messages_service._UNREAD_TYPES = ("result", "error")
                try:
                    out["unread_all_platforms_2types"] = _bench_query(
                        db_path=db_path,
                        engines=[engine],
                        fn=lambda: messages_service.unread_counts_by_session(conn, platform=None),
                        warmup=warmup,
                        iterations=iterations,
                    )
                    out["unread_all_platforms_scope_2types"] = _bench_query(
                        db_path=db_path,
                        engines=[engine],
                        fn=lambda: messages_service.unread_counts(conn, platform=None),
                        warmup=warmup,
                        iterations=iterations,
                    )
                    out["unread_avibe_2types"] = _bench_query(
                        db_path=db_path,
                        engines=[engine],
                        fn=lambda: messages_service.unread_counts_by_session(conn, platform="avibe"),
                        warmup=warmup,
                        iterations=iterations,
                    )

                    if include_distinct_prefix:
                        # Query-only alternative with ZERO new index:
                        # loose-index-scan distinct platforms via ix_messages_unread_session,
                        # then per-platform unread_counts_by_session(conn, platform=plat).
                        distinct_sql = text(
                            "WITH RECURSIVE plats(p) AS ("
                            "  SELECT min(platform) FROM messages "
                            "  UNION ALL "
                            "  SELECT (SELECT min(platform) FROM messages WHERE platform > plats.p) "
                            "  FROM plats WHERE plats.p IS NOT NULL"
                            ") SELECT p FROM plats WHERE p IS NOT NULL"
                        )

                        def _distinct_prefix_2types() -> dict[str, int]:
                            plats = [r[0] for r in conn.execute(distinct_sql).all()]
                            merged: dict[str, int] = {}
                            for plat in plats:
                                for sid, cnt in messages_service.unread_counts_by_session(
                                    conn, platform=plat
                                ).items():
                                    merged[sid] = merged.get(sid, 0) + cnt
                            return merged

                        out["unread_all_platforms_2types_distinct_prefix"] = _bench_query(
                            db_path=db_path,
                            engines=[engine],
                            fn=_distinct_prefix_2types,
                            warmup=warmup,
                            iterations=iterations,
                        )
                finally:
                    messages_service._UNREAD_TYPES = orig

            # Memo path regression check (test_only_what_a_person_typed_is_offered_to_the_memo)
            host = VibeyContextHost(engine, environment=lambda _: {})
            memo_probe_ids = [*meta["memo_ids"], "msg_missing"]
            memo_res = _bench_query(
                db_path=db_path,
                engines=[engine],
                fn=lambda: host.user_messages(memo_probe_ids),
                warmup=warmup,
                iterations=iterations,
            )
            plan_text = " ".join(
                pl for st in memo_res["statements"] for pl in st["plan"]
            )
            memo_res["uses_pk_id_seek"] = (
                "SEARCH messages USING" in plan_text
                and "(id=?)" in plan_text
                and "SCAN messages" not in plan_text
            )
            out["memo_user_messages"] = memo_res

        elif group == "vault_audit":
            from storage import vault_service
            from vibe.authorization import AuthorizationContext

            owner_ctx = AuthorizationContext(instance_role="owner")
            non_owner_ctx = AuthorizationContext(
                instance_role="editor",
                subject="usr_bench_editor",
                email="editor@example.test",
                is_remote=False,
                instance_kind="personal",
            )

            with engine.connect() as conn:
                out["vault_global_owner"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service.list_audit(conn, limit=100, user_context=owner_ctx),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r), "top_ids": [x["id"] for x in r[:5]]},
                )
                out["vault_per_secret_owner"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service.list_audit(
                        conn, secret_name=TARGET_VAULT_SECRET, limit=100, user_context=owner_ctx
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r), "top_ids": [x["id"] for x in r[:5]]},
                )
                out["vault_global_non_owner_acl"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service.list_audit(conn, limit=25, user_context=non_owner_ctx),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r), "top_ids": [x["id"] for x in r[:5]]},
                )
                out["vault_per_secret_non_owner_tombstone"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service.list_audit(
                        conn, secret_name=DELETED_VAULT_SECRET, limit=25, user_context=non_owner_ctx
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"count": len(r), "top_ids": [x["id"] for x in r[:5]]},
                )
                out["vault_tombstone_recent"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service._deleted_audit_policy_snapshot(
                        conn, DELETED_VAULT_SECRET, tombstone_policies={}
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"present": bool(r[0])},
                )
                out["vault_tombstone_old_history"] = _bench_query(
                    db_path=db_path,
                    engines=[engine],
                    fn=lambda: vault_service._deleted_audit_policy_snapshot(
                        conn, OLD_DELETED_VAULT_SECRET, tombstone_policies={}
                    ),
                    warmup=warmup,
                    iterations=iterations,
                    summarize_result=lambda r: {"present": bool(r[0])},
                )
    finally:
        engine.dispose()

    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _resolve_worker_python(explicit_python: str | None, candidate: Path, base: Path) -> str:
    if explicit_python:
        return str(Path(explicit_python).expanduser())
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
    for root in (candidate, base, base.parent / "avibe", Path.cwd() / "avibe"):
        py = Path(root) / ".venv" / "bin" / "python"
        if py.exists():
            return str(py)
    raise RuntimeError("Could not find Python with sqlalchemy/alembic; pass --python.")


def _spawn_worker(worker_python: str, repo_path: Path, avibe_home: Path, args: Sequence[str]) -> None:
    avibe_home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["AVIBE_HOME"] = str(avibe_home)
    env["PYTHONPATH"] = str(repo_path.resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [worker_python, str(Path(__file__).resolve()), "_worker", *args],
        env=env,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Worker failed ({repo_path}, rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )


def _run_query_config(
    *,
    worker_python: str,
    repo_path: Path,
    work_dir: Path,
    tag: str,
    group: str,
    db_path: Path,
    meta: dict[str, Any],
    warmup: int,
    iterations: int,
    include_distinct_prefix: bool = False,
) -> dict[str, Any]:
    cfg_p = work_dir / f"cfg_{tag}.json"
    out_p = work_dir / f"out_{tag}.json"
    cfg_p.write_text(
        json.dumps(
            {
                "group": group,
                "db_path": str(db_path),
                "meta": meta,
                "warmup": warmup,
                "iterations": iterations,
                "include_distinct_prefix": include_distinct_prefix,
            }
        ),
        encoding="utf-8",
    )
    _spawn_worker(
        worker_python,
        repo_path,
        work_dir / f"home_{tag}",
        ["run-queries", "--config", str(cfg_p), "--out", str(out_p)],
    )
    return json.loads(out_p.read_text(encoding="utf-8"))


def _render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    meta = report["meta"]
    lines.append("# Per-Index SQLite Attribution Report (10k / 100k / 1M)")
    lines.append("")
    lines.append(
        f"- **Preset:** `{meta['preset']}` | **Base:** `{meta['base_rev']}` | **Candidate:** `{meta['candidate_rev']}` "
        f"| **Warmup/Iters:** `{meta['warmup']}/{meta['iterations']}` | **Insert A/B:** `{meta['insert_batch']} rows × {meta['insert_rounds']} paired rounds`"
    )
    lines.append("")

    # Section 1: Storage, Build Time, and Amortized Insert Cost per Index
    lines.append("## 1. Per-Index Storage, Build Time & Paired A/B Amortized Insert Cost")
    lines.append("")
    lines.append(
        "| Table | Index | Rows | Build (ms) | DB Delta (MiB) | dbstat (MiB) | "
        "Insert OFF p50 (µs/row) | Insert ON p50 (µs/row) | Δ p50 (µs/row) | Δ % | Noise (stdev / IQR µs, SNR) |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for item in report["index_costs"]:
        ins = item["insert_ab"]
        dbstat_s = f"{item['dbstat_mb']:.2f}" if item["dbstat_mb"] is not None else "n/a"
        sign = "+" if ins["delta_p50_us_per_row"] >= 0 else ""
        lines.append(
            f"| `{item['table']}` | `{item['index_name']}` | {item['rows']:,} | "
            f"{item['build_ms']:.1f} | {item['storage_delta_mb']:.2f} | {dbstat_s} | "
            f"{ins['off_p50_us_per_row']:.2f} | {ins['on_p50_us_per_row']:.2f} | "
            f"{sign}{ins['delta_p50_us_per_row']:.2f} | {sign}{ins['delta_pct']:.1f}% | "
            f"±{ins['delta_stdev_us_per_row']:.2f} / IQR {ins['delta_iqr_us_per_row']:.2f} (SNR {ins['signal_to_noise']:.2f}) |"
        )
    lines.append("")

    # Section 2: Query p50/p95 Before vs After per Group
    lines.append("## 2. Isolated Query Attribution (Warm p50 / p95 ms & Plan)")
    lines.append("")
    for group_name, scales in report["query_attribution"].items():
        lines.append(f"### Group: `{group_name}`")
        lines.append("")
        lines.append("| Scale | Rows | Config | Query | p50 (ms) | p95 (ms) | Δ vs Baseline (ms) | SQLs | Primary Plan |")
        lines.append("|---|---:|---|---|---:|---:|---:|---:|---|")
        for sc in scales:
            label = sc["scale_label"]
            n_rows = sc["rows"]
            configs = sc["configs"]
            # Pick baseline config for delta column
            base_cfg_key = (
                "cand_tuple_no_index"
                if "cand_tuple_no_index" in configs
                else ("none" if "none" in configs else next(iter(configs)))
            )
            base_queries = configs[base_cfg_key]
            for cfg_name, qmap in configs.items():
                for qname, qdata in qmap.items():
                    p50 = qdata["timings"]["p50_ms"]
                    p95 = qdata["timings"]["p95_ms"]
                    ref_q = base_queries.get(qname)
                    if ref_q and cfg_name != base_cfg_key:
                        diff_ms = p50 - ref_q["timings"]["p50_ms"]
                        delta_s = f"{diff_ms:+.2f}"
                    elif cfg_name == base_cfg_key:
                        delta_s = "baseline"
                    else:
                        # e.g. distinct_prefix compared against unread_all_platforms_2types on none
                        alt_ref = base_queries.get("unread_all_platforms_2types")
                        if qname == "unread_all_platforms_2types_distinct_prefix" and alt_ref:
                            delta_s = f"{p50 - alt_ref['timings']['p50_ms']:+.2f} (vs 2types)"
                        else:
                            delta_s = "n/a"
                    plan_s = "; ".join(qdata["statements"][0]["plan"][:3]) if qdata["statements"] else ""
                    if qname == "memo_user_messages":
                        plan_s = f"pk_id_seek={qdata.get('uses_pk_id_seek')} | {plan_s}"
                    lines.append(
                        f"| `{label}` | {n_rows:,} | `{cfg_name}` | `{qname}` | "
                        f"{p50:.3f} | {p95:.3f} | {delta_s} | {qdata['sql_count']} | `{plan_s}` |"
                    )
        lines.append("")
    return "\n".join(lines)


def _git_short_rev(repo_path: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return "unknown"


def run_attribution(args: argparse.Namespace) -> int:
    base_path = Path(args.base).expanduser().resolve()
    cand_path = Path(args.candidate).expanduser().resolve()
    scales = PRESET_SCALES[args.preset]
    max_rows = max(n for _, n in scales)
    if max_rows > 5_000 and sys.platform == "darwin" and not args.allow_heavy_local:
        raise SystemExit(
            f"Refusing heavy attribution ({max_rows:,} rows) on macOS desktop. Use --preset tiny locally or run on hosted CI."
        )

    worker_python = _resolve_worker_python(args.python, cand_path, base_path)
    groups = ["agent_runs", "show_session_events", "messages", "vault_audit"] if args.groups == "all" else [g.strip() for g in args.groups.split(",") if g.strip()]

    work_root = Path(tempfile.mkdtemp(prefix="avibe-index-attr-"))
    index_costs: list[dict[str, Any]] = []
    query_attribution: dict[str, list[dict[str, Any]]] = {g: [] for g in groups}

    try:
        for group in groups:
            for label, n_rows in scales:
                pt_dir = work_root / f"{group}_{label}_{n_rows}"
                pt_dir.mkdir(parents=True, exist_ok=True)
                base_db = pt_dir / "base_no_new_ix.sqlite"

                # 1. Initialize base schema (28852fd47 — no candidate indexes)
                _spawn_worker(
                    worker_python,
                    base_path,
                    pt_dir / "home_init",
                    ["init-base", "--db", str(base_db)],
                )

                # 2. Seed relevant table at n_rows
                if group == "agent_runs":
                    meta = seed_agent_runs_db(base_db, n_rows)
                    ins_batch = build_agent_runs_insert_batch(meta["insert_keys"], min(args.insert_batch, max(50, n_rows // 2)))
                    ix_specs = [
                        ("ix_agent_runs_created_id", "CREATE INDEX IF NOT EXISTS ix_agent_runs_created_id ON agent_runs (created_at, id)"),
                    ]
                elif group == "show_session_events":
                    meta = seed_show_events_db(base_db, n_rows)
                    ins_batch = build_show_events_insert_batch(meta["insert_keys"], min(args.insert_batch, max(50, n_rows // 2)))
                    ix_specs = [
                        ("ix_show_session_events_replay", "CREATE INDEX IF NOT EXISTS ix_show_session_events_replay ON show_session_events (session_id, created_at, id)"),
                    ]
                elif group == "messages":
                    meta = seed_messages_db(base_db, n_rows)
                    ins_batch = build_messages_insert_batch(meta["insert_keys"], min(args.insert_batch, max(50, n_rows // 2)))
                    ix_specs = [
                        ("ix_messages_unread_all_platforms", "CREATE INDEX IF NOT EXISTS ix_messages_unread_all_platforms ON messages (type, author, read_at, session_id)"),
                        ("ix_messages_unread_all_platforms_read_at_first", "CREATE INDEX IF NOT EXISTS ix_messages_unread_all_platforms_read_at_first ON messages (read_at, author, type, session_id)"),
                        ("ix_messages_unread_all_platforms_partial", "CREATE INDEX IF NOT EXISTS ix_messages_unread_all_platforms_partial ON messages (type, author, session_id) WHERE read_at IS NULL"),
                    ]
                elif group == "vault_audit":
                    meta = seed_vault_audit_db(base_db, n_rows)
                    ins_batch = build_vault_audit_insert_batch(meta["insert_keys"], min(args.insert_batch, max(50, n_rows // 2)))
                    ix_specs = [
                        ("ix_vault_audit_ts_id", "CREATE INDEX IF NOT EXISTS ix_vault_audit_ts_id ON vault_audit (ts, id)"),
                        ("ix_vault_audit_secret_ts_id", "CREATE INDEX IF NOT EXISTS ix_vault_audit_secret_ts_id ON vault_audit (secret_name, ts, id)"),
                        ("ix_vault_audit_tombstone", "CREATE INDEX IF NOT EXISTS ix_vault_audit_tombstone ON vault_audit (secret_name, event, ts, id)"),
                    ]
                else:
                    raise ValueError(f"Unknown group {group}")

                # 3. Measure each candidate index in isolation: build ms, storage bytes, paired A/B insert cost
                single_ix_dbs: dict[str, Path] = {}
                for ix_name, ddl in ix_specs:
                    ix_db = pt_dir / f"only_{ix_name}.sqlite"
                    shutil.copy2(base_db, ix_db)
                    build_info = _build_index_and_measure(ix_db, ix_name, ddl)
                    insert_ab = _measure_paired_insert_ab(
                        db_off=base_db,
                        db_on=ix_db,
                        table=meta["table"],
                        keys=meta["insert_keys"],
                        batch=ins_batch,
                        rounds=args.insert_rounds,
                    )
                    index_costs.append(
                        {
                            "table": meta["table"],
                            "rows": n_rows,
                            "scale_label": label,
                            **build_info,
                            "insert_ab": insert_ab,
                        }
                    )
                    single_ix_dbs[ix_name] = ix_db

                # 4. Run unchanged application query suite across each required index config
                cfg_results: dict[str, Any] = {}
                if group == "agent_runs":
                    cfg_results["none"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="ar_none", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["ix_agent_runs_created_id"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="ar_on", group=group, db_path=single_ix_dbs["ix_agent_runs_created_id"], meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )

                elif group == "show_session_events":
                    cfg_results["base_or_no_index"] = _run_query_config(
                        worker_python=worker_python, repo_path=base_path, work_dir=pt_dir,
                        tag="sse_base_or", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["cand_tuple_no_index"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="sse_tuple_none", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["ix_show_session_events_replay"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="sse_replay_on", group=group, db_path=single_ix_dbs["ix_show_session_events_replay"], meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )

                elif group == "messages":
                    cfg_results["none"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="msg_none", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                        include_distinct_prefix=True,
                    )
                    for ix_name, _ddl in ix_specs:
                        cfg_results[ix_name] = _run_query_config(
                            worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                            tag=f"msg_{ix_name}", group=group, db_path=single_ix_dbs[ix_name], meta=meta,
                            warmup=args.warmup, iterations=args.iterations,
                        )

                elif group == "vault_audit":
                    cfg_results["base_or_no_index"] = _run_query_config(
                        worker_python=worker_python, repo_path=base_path, work_dir=pt_dir,
                        tag="va_base_or", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["cand_tuple_no_index"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_tuple_none", group=group, db_path=base_db, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["only_tombstone"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_only_tomb", group=group, db_path=single_ix_dbs["ix_vault_audit_tombstone"], meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["only_secret_ts_id"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_only_sec", group=group, db_path=single_ix_dbs["ix_vault_audit_secret_ts_id"], meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    cfg_results["only_ts_id"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_only_ts", group=group, db_path=single_ix_dbs["ix_vault_audit_ts_id"], meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    # Build secret_ts_id + tombstone combo
                    combo_st = pt_dir / "combo_secret_tomb.sqlite"
                    shutil.copy2(single_ix_dbs["ix_vault_audit_secret_ts_id"], combo_st)
                    _build_index_and_measure(
                        combo_st,
                        "ix_vault_audit_tombstone",
                        "CREATE INDEX IF NOT EXISTS ix_vault_audit_tombstone ON vault_audit (secret_name, event, ts, id)",
                    )
                    cfg_results["secret_ts_id_plus_tombstone"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_sec_tomb", group=group, db_path=combo_st, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )
                    # Build all three
                    combo_all = pt_dir / "combo_all_three.sqlite"
                    shutil.copy2(combo_st, combo_all)
                    _build_index_and_measure(
                        combo_all,
                        "ix_vault_audit_ts_id",
                        "CREATE INDEX IF NOT EXISTS ix_vault_audit_ts_id ON vault_audit (ts, id)",
                    )
                    cfg_results["all_three"] = _run_query_config(
                        worker_python=worker_python, repo_path=cand_path, work_dir=pt_dir,
                        tag="va_all3", group=group, db_path=combo_all, meta=meta,
                        warmup=args.warmup, iterations=args.iterations,
                    )

                query_attribution[group].append(
                    {"scale_label": label, "rows": n_rows, "configs": cfg_results}
                )
                # Free disk promptly after each scale point!
                shutil.rmtree(pt_dir, ignore_errors=True)

        report = {
            "meta": {
                "preset": args.preset,
                "groups": groups,
                "scales": scales,
                "warmup": args.warmup,
                "iterations": args.iterations,
                "insert_batch": args.insert_batch,
                "insert_rounds": args.insert_rounds,
                "base_path": str(base_path),
                "base_rev": _git_short_rev(base_path),
                "candidate_path": str(cand_path),
                "candidate_rev": _git_short_rev(cand_path),
            },
            "index_costs": index_costs,
            "query_attribution": query_attribution,
        }
        md_text = _render_markdown(report)
        if args.json_out:
            p = Path(args.json_out).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.md_out:
            p = Path(args.md_out).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md_text, encoding="utf-8")
        if not args.quiet:
            print(md_text)
        return 0
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-index SQLite attribution harness.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run per-index attribution across 10k/100k/1M rows.")
    p_run.add_argument("--base", required=True)
    p_run.add_argument("--candidate", required=True)
    p_run.add_argument("--preset", choices=sorted(PRESET_SCALES.keys()), default="tiny")
    p_run.add_argument("--groups", default="all", help="Comma-separated: agent_runs,show_session_events,messages,vault_audit or all")
    p_run.add_argument("--warmup", type=int, default=2)
    p_run.add_argument("--iterations", type=int, default=7)
    p_run.add_argument("--insert-batch", type=int, default=2000)
    p_run.add_argument("--insert-rounds", type=int, default=7)
    p_run.add_argument("--python", default=None)
    p_run.add_argument("--json-out", default=None)
    p_run.add_argument("--md-out", default=None)
    p_run.add_argument("--quiet", action="store_true")
    p_run.add_argument("--allow-heavy-local", action="store_true")
    p_run.set_defaults(func=run_attribution)

    p_wrk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wrk.add_argument("action", choices=("init-base", "run-queries"))
    p_wrk.add_argument("--db", default=None)
    p_wrk.add_argument("--config", default=None)
    p_wrk.add_argument("--out", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "_worker":
        if args.action == "init-base":
            _worker_init_base_schema(Path(args.db))
            return 0
        if args.action == "run-queries":
            _worker_run_queries(Path(args.config), Path(args.out))
            return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
