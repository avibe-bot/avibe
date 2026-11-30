#!/usr/bin/env python3
"""Standing per-RC performance record and comparison tool for Avibe.

Records one fixed 60 s realistic-load window on an Incus regression instance
(zero real model tokens) and compares three metric groups against the previous
RC's record:
  1. UI-service CPU share (of one core) and local /health p95 latency
  2. File opens/s and SQLite BEGIN IMMEDIATE write transactions/s (idle & load)
  3. Slowest SQL statement and growing-table full scan / temp B-tree count

Policy: records and compares; never blocks an RC cut and never exits non-zero
because a metric got worse.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import textwrap
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import incus_regression as reg  # noqa: E402

SCHEMA_VERSION = 1
HARNESS_DIR = Path(__file__).resolve().parent / "rc_perf_harness"
GUEST_PROBE_DIR = "/home/avibe/rc4probe"
GUEST_PROBE_OUT_DIR = f"{GUEST_PROBE_DIR}/probe_out"
SYSTEMD_DROPIN_DIR = f"/etc/systemd/system/{reg.SERVICE_NAME}.d"
SYSTEMD_DROPIN_PATH = f"{SYSTEMD_DROPIN_DIR}/99-rc-perf-probe.conf"

# Frozen v3 harness digests from lane ses4kyanr7hx6 (_tmp/rc4-remote-ui/guest/).
FROZEN_HARNESS_SHA256: dict[str, str] = {
    "workload.py": "ef949279698afa71d178b70bd17256a0f818933750596b600303834032169ba5",
    "viewers.py": "88b707186cf573564ed73d3a259906756da19e9658c9e7c89535276483c0b5c7",
    "verify_delivery.py": "0538bd16bf99a8ffaaa59cbfd30782e7393f185de1b6f1f38004983c7808b8a4",
}

HARNESS_PUSH_FILES: tuple[str, ...] = (
    "workload.py",
    "viewers.py",
    "verify_delivery.py",
    "sitecustomize.py",
    "guest_runner.py",
)

GROWING_TABLES: tuple[str, ...] = (
    "agent_sessions",
    "messages",
    "agent_events",
    "agent_runs",
    "session_turns",
    "run_definitions",
    "show_pages",
    "show_session_events",
    "vault_audit",
    "message_search_documents",
)
_PLAN_TABLE_RE = re.compile(r"\b(SCAN|SEARCH)\s+(?:TABLE\s+)?(?:\"?([A-Za-z_][A-Za-z0-9_]*)\"?)")
_STR_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
_IDENT_PART = r'(?:"([A-Za-z_][A-Za-z0-9_]*)"|`([A-Za-z_][A-Za-z0-9_]*)`|\[([A-Za-z_][A-Za-z0-9_]*)\]|([A-Za-z_][A-Za-z0-9_]*))'
_QUALIFIED_TABLE_RE = re.compile(
    r"(?:(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?" + _IDENT_PART
)
_FROM_CLAUSE_START_RE = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO)\b", re.IGNORECASE)
_CLAUSE_STOP_KEYWORDS = frozenset(
    {
        "WHERE",
        "ON",
        "USING",
        "SET",
        "ORDER",
        "GROUP",
        "HAVING",
        "LIMIT",
        "OFFSET",
        "JOIN",
        "LEFT",
        "RIGHT",
        "FULL",
        "INNER",
        "OUTER",
        "CROSS",
        "NATURAL",
        "UNION",
        "EXCEPT",
        "INTERSECT",
        "VALUES",
        "SELECT",
        "INDEXED",
        "NOT",
        "RETURNING",
        "WINDOW",
        "AS",
        "AND",
        "OR",
    }
)
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")

DEFAULT_TABS = "owner_a1:0,owner_a1:1,owner_a2:2"
DEFAULT_CYCLES = 30
DEFAULT_PERIOD = 2.0
DEFAULT_IDLE_DURATION = 60.0
DEFAULT_LOAD_DURATION = 60.0
DEFAULT_WARMUP = 30.0
DEFAULT_TAB_SETTLE = 15.0
DEFAULT_PROBE_HZ = 2.0
DEFAULT_PUBLIC_HOST = "rc4-remote.avibe.test"


@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    unit: str
    decimals: int
    rel_threshold: float
    abs_threshold: float
    is_integer: bool = False


# Every metric is "lower is better". A row is flagged clearly worse when it
# worsens by at least both `rel_threshold` (e.g. +25%) and `abs_threshold`,
# or increases from 0 by at least `abs_threshold`. Full scans are discrete
# structural counts, so any +1 increase flags the row.
METRIC_SPECS: tuple[MetricSpec, ...] = (
    MetricSpec("ui_cpu_pct_of_1_core", "UI CPU share (1 core)", "%", 1, 0.25, 2.0),
    MetricSpec("health_p95_ms", "Local /health p95", "ms", 2, 0.25, 2.0),
    MetricSpec("file_opens_per_s_idle", "File opens/s (idle)", "/s", 2, 0.25, 1.0),
    MetricSpec("file_opens_per_s_load", "File opens/s (load)", "/s", 2, 0.25, 2.0),
    MetricSpec("sqlite_begin_immediate_per_s_idle", "SQLite BEGIN IMMEDIATE/s (idle)", "/s", 2, 0.25, 0.25),
    MetricSpec("sqlite_begin_immediate_per_s_load", "SQLite BEGIN IMMEDIATE/s (load)", "/s", 2, 0.25, 0.50),
    MetricSpec("slowest_sql_ms", "Slowest SQL", "ms", 2, 0.25, 5.0),
    MetricSpec(
        "full_scan_count",
        "Growing-table full scans (SCAN / TEMP B-TREE)",
        "",
        0,
        0.0,
        1.0,
        is_integer=True,
    ),
)


@dataclass(frozen=True)
class MetricDelta:
    spec: MetricSpec
    current: float | int | None
    previous: float | int | None
    delta: float | int | None
    pct_change: float | None
    clearly_worse: bool


@dataclass(frozen=True)
class ComparisonResult:
    current_tag: str
    previous_tag: str | None
    rows: tuple[MetricDelta, ...]
    worse_rows: tuple[MetricDelta, ...]
    warnings: tuple[str, ...]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_frozen_harness(harness_dir: Path = HARNESS_DIR) -> dict[str, str]:
    """Verify frozen v3 harness scripts match their expected SHA-256 hashes."""
    actual: dict[str, str] = {}
    for filename, expected in FROZEN_HARNESS_SHA256.items():
        file_path = harness_dir / filename
        if not file_path.is_file():
            raise ValueError(f"Missing frozen harness file: {file_path}")
        digest = sha256_file(file_path)
        if digest != expected:
            raise ValueError(
                f"Frozen harness file {filename} hash mismatch: expected {expected}, got {digest}"
            )
        actual[filename] = digest
    return actual


def default_records_dir(repo_root: Path | None = None) -> Path:
    env_dir = os.environ.get("AVIBE_RC_PERF_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    root = repo_root or reg.current_repo_root()
    return reg.runtime_root(root) / "rc-perf"


def sanitize_rc_tag(rc_tag: str) -> str:
    cleaned = _SAFE_TAG_RE.sub("-", rc_tag.strip()).strip("-.")
    if not cleaned:
        raise ValueError(f"Invalid RC tag: {rc_tag!r}")
    return cleaned


def parse_proc_stat(stat_text: str, clk_tck: int) -> tuple[float, float]:
    """Parse Linux /proc/<pid>/stat into (cpu_seconds, start_time_seconds)."""
    if clk_tck <= 0:
        raise ValueError(f"clk_tck must be positive, got {clk_tck}")
    idx = stat_text.rfind(")")
    if idx < 0:
        raise ValueError("Malformed /proc/<pid>/stat line: missing ')'")
    fields = stat_text[idx + 1 :].split()
    if len(fields) < 20:
        raise ValueError(f"Malformed /proc/<pid>/stat line: expected >=20 fields after comm, got {len(fields)}")
    utime = int(fields[11])
    stime = int(fields[12])
    starttime = int(fields[19])
    return (utime + stime) / clk_tck, starttime / clk_tck


def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    if not 0.0 <= q <= 1.0:
        raise ValueError(f"Quantile must be in [0, 1], got {q}")
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def _ident_from_match(match: re.Match[str], start_group: int = 1) -> str:
    for offset in range(4):
        val = match.group(start_group + offset)
        if val is not None:
            return val
    return ""


def extract_sql_table_aliases(sql: str) -> dict[str, str]:
    """Extract lowercase alias -> lowercase physical table name mappings from SQL."""
    cleaned = _STR_LITERAL_RE.sub("''", sql or "")
    aliases: dict[str, str] = {}
    pos = 0
    length = len(cleaned)
    while pos < length:
        clause = _FROM_CLAUSE_START_RE.search(cleaned, pos)
        if clause is None:
            break
        cur = clause.end()
        while cur < length:
            while cur < length and cleaned[cur].isspace():
                cur += 1
            if cur >= length or cleaned[cur] in "();":
                break
            tbl_match = _QUALIFIED_TABLE_RE.match(cleaned, cur)
            if tbl_match is None:
                break
            table_name = _ident_from_match(tbl_match).lower()
            cur = tbl_match.end()
            if not table_name or table_name.upper() in _CLAUSE_STOP_KEYWORDS:
                break
            while cur < length and cleaned[cur].isspace():
                cur += 1
            as_match = re.match(r"AS\b", cleaned[cur:], re.IGNORECASE)
            if as_match:
                cur += as_match.end()
                while cur < length and cleaned[cur].isspace():
                    cur += 1
                alias_match = re.match(_IDENT_PART, cleaned[cur:])
                if alias_match:
                    alias_name = _ident_from_match(alias_match).lower()
                    if alias_name and alias_name.upper() not in _CLAUSE_STOP_KEYWORDS:
                        aliases[alias_name] = table_name
                    cur += alias_match.end()
            else:
                alias_match = re.match(_IDENT_PART, cleaned[cur:])
                if alias_match:
                    alias_name = _ident_from_match(alias_match).lower()
                    if alias_name and alias_name.upper() not in _CLAUSE_STOP_KEYWORDS:
                        aliases[alias_name] = table_name
                        cur += alias_match.end()
            while cur < length and cleaned[cur].isspace():
                cur += 1
            if cur < length and cleaned[cur] == ",":
                cur += 1
                continue
            break
        pos = max(cur, clause.end())
    return aliases


def summarize_telemetry_window(records: Sequence[dict], t_start: float, t_end: float) -> dict[str, object]:
    """Compute per-window counter deltas and execution-timestamp-sliced SQL stats."""
    if not records:
        return {
            "present": False,
            "wall_s": round(max(0.0, t_end - t_start), 3),
            "opens_total": None,
            "opens_per_s": None,
            "config_json_opens": None,
            "config_json_opens_per_s": None,
            "v2config_loads": None,
            "v2config_loads_per_s": None,
            "config_json_parses": None,
            "config_json_parses_per_s": None,
            "uncached_engines": None,
            "uncached_engines_per_s": None,
            "sql_count": None,
            "sql_total_ms": None,
            "sql_begin_immediate": None,
            "mobile_begin_immediate": None,
            "begin_immediate_total": None,
            "begin_immediate_per_s": None,
            "opens_by_kind": {},
            "sql_by_id": {},
        }

    ordered = sorted(records, key=lambda r: float(r.get("t", 0.0)))
    before = [r for r in ordered if float(r.get("t", 0.0)) <= t_start]
    in_window = [r for r in ordered if t_start < float(r.get("t", 0.0)) <= t_end + 1.5]
    if before:
        base = before[-1]
        end_rec = in_window[-1] if in_window else base
    elif in_window:
        base = in_window[0]
        end_rec = in_window[-1]
    else:
        base = ordered[-1]
        end_rec = ordered[-1]

    dt = float(end_rec.get("t", 0.0)) - float(base.get("t", 0.0))
    if dt <= 0.0:
        dt = max(1e-3, t_end - t_start)

    def _delta(key: str) -> int:
        return max(0, int(end_rec.get(key, 0)) - int(base.get(key, 0)))

    opens_total = _delta("opens_total")
    cfg_opens = _delta("config_json_opens")
    v2_loads = _delta("v2config_loads")
    cfg_parses = _delta("config_json_parses")
    uncached = _delta("uncached_engines")
    sql_count = _delta("sql_count")
    sql_total_ms = max(0.0, float(end_rec.get("sql_total_ms", 0.0)) - float(base.get("sql_total_ms", 0.0)))
    sql_bi = _delta("sql_begin_immediate")
    mobile_bi = _delta("mobile_begin_immediate")
    bi_total = sql_bi + mobile_bi

    catalog: dict[str, str] = {}
    for rec in ordered:
        new_q = rec.get("new_queries")
        if isinstance(new_q, dict):
            for qid, stmt in new_q.items():
                catalog[str(qid)] = str(stmt)

    sql_by_id: dict[str, list[float]] = {}
    for rec in ordered:
        for entry in rec.get("sql_events") or []:
            if not isinstance(entry, list) or len(entry) < 3:
                continue
            t_exec, qid, dt_ms = float(entry[0]), str(entry[1]), float(entry[2])
            if t_exec < t_start or t_exec > t_end:
                continue
            acc = sql_by_id.get(qid)
            if acc is None:
                sql_by_id[qid] = [1, dt_ms, dt_ms]
            else:
                acc[0] += 1
                acc[1] += dt_ms
                if dt_ms > acc[2]:
                    acc[2] = dt_ms

    opens_by_kind: dict[str, int] = {}
    for rec in reversed(in_window or [end_rec]):
        if isinstance(rec.get("opens_by_kind"), dict):
            opens_by_kind = dict(rec["opens_by_kind"])
            break

    return {
        "present": True,
        "wall_s": round(dt, 3),
        "opens_total": opens_total,
        "opens_per_s": round(opens_total / dt, 3),
        "config_json_opens": cfg_opens,
        "config_json_opens_per_s": round(cfg_opens / dt, 3),
        "v2config_loads": v2_loads,
        "v2config_loads_per_s": round(v2_loads / dt, 3),
        "config_json_parses": cfg_parses,
        "config_json_parses_per_s": round(cfg_parses / dt, 3),
        "uncached_engines": uncached,
        "uncached_engines_per_s": round(uncached / dt, 3),
        "sql_count": sql_count,
        "sql_total_ms": round(sql_total_ms, 2),
        "sql_begin_immediate": sql_bi,
        "mobile_begin_immediate": mobile_bi,
        "begin_immediate_total": bi_total,
        "begin_immediate_per_s": round(bi_total / dt, 3),
        "opens_by_kind": opens_by_kind,
        "sql_by_id": {
            qid: {
                "query_id": qid,
                "statement": catalog.get(qid, qid),
                "count": int(v[0]),
                "total_ms": round(v[1], 2),
                "max_ms": round(v[2], 2),
            }
            for qid, v in sql_by_id.items()
        },
    }


def analyze_explain_plan(
    plan_lines: Sequence[str],
    growing_tables: Iterable[str] = GROWING_TABLES,
    *,
    sql: str | None = None,
) -> dict[str, object]:
    """Classify SQLite EXPLAIN QUERY PLAN detail lines for growing-table scans/sorts."""
    growing = frozenset(t.lower() for t in growing_tables)
    aliases = extract_sql_table_aliases(sql) if sql else {}
    touched: set[str] = set()
    scanned: set[str] = set()
    has_temp_btree = False
    for line in plan_lines:
        text = str(line)
        if "USE TEMP B-TREE" in text.upper():
            has_temp_btree = True
        for match in _PLAN_TABLE_RE.finditer(text):
            op = match.group(1).upper()
            ident = match.group(2).lower()
            table = aliases.get(ident, ident)
            if table in growing:
                touched.add(table)
                if op == "SCAN":
                    scanned.add(table)

    kinds: list[str] = []
    if scanned:
        kinds.append("SCAN")
    if has_temp_btree and touched:
        kinds.append("TEMP B-TREE")
    return {
        "tables": sorted(touched),
        "scanned_tables": sorted(scanned),
        "has_temp_btree": has_temp_btree and bool(touched),
        "kinds": kinds,
        "is_full_scan": bool(kinds),
    }


def explain_queries_against_db(
    db_path: Path,
    queries: Sequence[dict],
    growing_tables: Iterable[str] = GROWING_TABLES,
) -> dict[str, object]:
    """Run read-only EXPLAIN QUERY PLAN against a SQLite database for a list of queries."""
    growing = tuple(growing_tables)
    findings: list[dict[str, object]] = []
    scan_count = 0
    temp_btree_count = 0
    explained = 0
    unexplained = 0

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        seen: set[str] = set()
        for item in queries:
            norm_sql = str(item.get("norm_sql") or item.get("statement") or "").strip()
            raw_sql = str(item.get("raw_sql") or norm_sql).strip()
            qid = str(item.get("query_id") or "")
            if not qid and norm_sql:
                qid = hashlib.sha256(norm_sql.encode("utf-8")).hexdigest()[:16]
            params = item.get("params")
            if not qid or qid in seen:
                continue
            seen.add(qid)
            try:
                if params is None:
                    rows = conn.execute("EXPLAIN QUERY PLAN " + raw_sql).fetchall()
                else:
                    rows = conn.execute("EXPLAIN QUERY PLAN " + raw_sql, params).fetchall()
                plan_lines = [str(row[-1]) for row in rows]
            except sqlite3.Error:
                unexplained += 1
                continue
            explained += 1
            verdict = analyze_explain_plan(plan_lines, growing_tables=growing, sql=raw_sql or norm_sql)
            if verdict["is_full_scan"]:
                kinds = list(verdict["kinds"])  # type: ignore[arg-type]
                if "SCAN" in kinds:
                    scan_count += 1
                if "TEMP B-TREE" in kinds:
                    temp_btree_count += 1
                findings.append(
                    {
                        "statement": norm_sql,
                        "role": str(item.get("role") or "unknown"),
                        "tables": verdict["tables"],
                        "kinds": kinds,
                        "plan": plan_lines[:10],
                    }
                )
    finally:
        conn.close()

    return {
        "growing_tables": list(growing),
        "explained_query_count": explained,
        "unexplained_query_count": unexplained,
        "full_scan_count": len(findings),
        "scan_query_count": scan_count,
        "temp_btree_query_count": temp_btree_count,
        "full_scan_queries": findings[:25],
    }


def parse_verify_delivery_output(stdout: str, returncode: int) -> dict[str, object]:
    """Parse frozen verify_delivery.py stdout into structured check results."""
    checks: list[dict[str, object]] = []
    failed: list[str] = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ok "):
            msg = line[2:].strip()
            checks.append({"ok": True, "message": msg})
        elif line.startswith("FAIL "):
            msg = line[4:].strip()
            checks.append({"ok": False, "message": msg})
            failed.append(msg)
    return {
        "ok": returncode == 0 and not failed,
        "returncode": returncode,
        "passed_count": sum(1 for c in checks if c["ok"]),
        "failed_count": len(failed),
        "failed_checks": failed,
        "checks": checks,
    }


def extract_slowest_sql(
    ui_sql_map: dict[str, dict] | None,
    controller_sql_map: dict[str, dict] | None,
) -> tuple[dict[str, object] | None, list[dict[str, object]]]:
    """Return (slowest_statement, top_10_by_max_ms) across UI and controller."""
    combined: list[dict[str, object]] = []
    for role, mapping in (("ui", ui_sql_map or {}), ("controller", controller_sql_map or {})):
        for key, stats in mapping.items():
            if not isinstance(stats, dict):
                continue
            stmt = str(stats.get("statement") or key)
            combined.append(
                {
                    "statement": stmt,
                    "role": role,
                    "count": int(stats.get("count", 0)),
                    "total_ms": round(float(stats.get("total_ms", 0.0)), 2),
                    "max_ms": round(float(stats.get("max_ms", 0.0)), 2),
                }
            )
    combined.sort(key=lambda item: (-float(item["max_ms"]), -float(item["total_ms"]), str(item["statement"])))
    slowest = combined[0] if combined else None
    return slowest, combined[:10]


def _opt_float(tel: dict, key: str, present: bool) -> float | None:
    if not present or tel.get(key) is None:
        return None
    return float(tel[key])


def _opt_int(tel: dict, key: str, present: bool) -> int | None:
    if not present or tel.get(key) is None:
        return None
    return int(tel[key])


def _sum_opt_floats(a: float | None, b: float | None, *, decimals: int = 3) -> float | None:
    if a is None or b is None:
        return None
    return round(a + b, decimals)


def _sum_opt_ints(a: int | None, b: int | None) -> int | None:
    if a is None or b is None:
        return None
    return a + b


def _build_window_section(raw_window: dict) -> dict[str, object]:
    ui_tel = raw_window.get("ui_telemetry") if isinstance(raw_window.get("ui_telemetry"), dict) else {}
    ctrl_tel = (
        raw_window.get("controller_telemetry")
        if isinstance(raw_window.get("controller_telemetry"), dict)
        else {}
    )
    ui_present = bool(ui_tel.get("present"))
    ctrl_present = bool(ctrl_tel.get("present"))
    complete = ui_present and ctrl_present

    health = raw_window.get("health") if isinstance(raw_window.get("health"), dict) else {}

    ui_opens = _opt_float(ui_tel, "opens_per_s", ui_present)
    ctrl_opens = _opt_float(ctrl_tel, "opens_per_s", ctrl_present)
    ui_bi = _opt_float(ui_tel, "begin_immediate_per_s", ui_present)
    ctrl_bi = _opt_float(ctrl_tel, "begin_immediate_per_s", ctrl_present)
    ui_uncached = _opt_float(ui_tel, "uncached_engines_per_s", ui_present)
    ctrl_uncached = _opt_float(ctrl_tel, "uncached_engines_per_s", ctrl_present)

    return {
        "wall_s": raw_window.get("wall_s"),
        "ui_pid": raw_window.get("ui_pid"),
        "ui_pid_same_at_end": raw_window.get("ui_pid_same_at_end"),
        "ui_cpu_seconds": raw_window.get("ui_cpu_seconds"),
        "ui_cpu_pct_of_1_core": raw_window.get("ui_cpu_pct_of_1_core"),
        "other_cpu_seconds": raw_window.get("other_cpu_seconds") or {},
        "telemetry_present": {
            "ui": ui_present,
            "controller": ctrl_present,
            "complete": complete,
        },
        "health": {
            "probe_hz": health.get("probe_hz"),
            "n": int(health.get("n", 0) or 0),
            "errors": int(health.get("errors", 0) or 0),
            "p50_ms": health.get("p50_ms"),
            "p95_ms": health.get("p95_ms"),
            "max_ms": health.get("max_ms"),
        },
        "config_counters": {
            "v2config_loads": _opt_int(ui_tel, "v2config_loads", ui_present),
            "v2config_loads_per_s": _opt_float(ui_tel, "v2config_loads_per_s", ui_present),
            "config_json_opens": _opt_int(ui_tel, "config_json_opens", ui_present),
            "config_json_opens_per_s": _opt_float(ui_tel, "config_json_opens_per_s", ui_present),
            "config_json_parses": _opt_int(ui_tel, "config_json_parses", ui_present),
            "config_json_parses_per_s": _opt_float(ui_tel, "config_json_parses_per_s", ui_present),
        },
        "opens": {
            "total_per_s": _sum_opt_floats(ui_opens, ctrl_opens),
            "ui_per_s": ui_opens,
            "controller_per_s": ctrl_opens,
            "ui_by_kind": (ui_tel.get("opens_by_kind") or {}) if ui_present else {},
        },
        "sqlite": {
            "begin_immediate_per_s": _sum_opt_floats(ui_bi, ctrl_bi),
            "ui_begin_immediate_per_s": ui_bi,
            "controller_begin_immediate_per_s": ctrl_bi,
            "mobile_begin_immediate": _opt_int(ui_tel, "mobile_begin_immediate", ui_present),
            "uncached_engines_per_s": _sum_opt_floats(ui_uncached, ctrl_uncached),
            "sql_count": _sum_opt_ints(
                _opt_int(ui_tel, "sql_count", ui_present),
                _opt_int(ctrl_tel, "sql_count", ctrl_present),
            ),
            "sql_total_ms": _sum_opt_floats(
                _opt_float(ui_tel, "sql_total_ms", ui_present),
                _opt_float(ctrl_tel, "sql_total_ms", ctrl_present),
                decimals=2,
            ),
        },
    }


def _sql_map_from_tel(tel: dict | None) -> dict[str, dict]:
    if not isinstance(tel, dict) or not tel.get("present"):
        return {}
    if isinstance(tel.get("sql_by_id"), dict):
        return tel["sql_by_id"]
    if isinstance(tel.get("sql_by_stmt"), dict):
        return tel["sql_by_stmt"]
    return {}


def build_perf_record(
    *,
    rc_tag: str,
    guest_raw: dict,
    target_info: dict[str, object],
    harness_hashes: dict[str, str],
    recorded_at: str | None = None,
) -> dict[str, object]:
    """Assemble the canonical schema-v1 JSON performance record from guest measurements."""
    idle_raw = guest_raw.get("idle") if isinstance(guest_raw.get("idle"), dict) else {}
    load_raw = guest_raw.get("load") if isinstance(guest_raw.get("load"), dict) else {}
    workload_raw = guest_raw.get("workload") if isinstance(guest_raw.get("workload"), dict) else {}
    verify_raw = guest_raw.get("verify_delivery") if isinstance(guest_raw.get("verify_delivery"), dict) else {}
    explain_raw = guest_raw.get("sql_explain") if isinstance(guest_raw.get("sql_explain"), dict) else {}
    fixture_raw = guest_raw.get("fixture_params") if isinstance(guest_raw.get("fixture_params"), dict) else {}

    idle_sec = _build_window_section(idle_raw)
    load_sec = _build_window_section(load_raw)
    load_tel_complete = bool(load_sec["telemetry_present"]["complete"])  # type: ignore[index]

    ui_load_sql = _sql_map_from_tel(load_raw.get("ui_telemetry"))
    ctrl_load_sql = _sql_map_from_tel(load_raw.get("controller_telemetry"))
    slowest_sql, top_sql = (
        extract_slowest_sql(ui_load_sql, ctrl_load_sql) if load_tel_complete else (None, [])
    )

    delivery = parse_verify_delivery_output(
        str(verify_raw.get("stdout") or ""),
        int(verify_raw.get("returncode", 1)),
    )
    delivery["workload"] = {
        "run_id": workload_raw.get("run_id"),
        "cycles": workload_raw.get("cycles"),
        "period_s": workload_raw.get("period"),
        "wall_s": workload_raw.get("wall_s"),
        "show_ok": workload_raw.get("show_ok"),
        "show_fail": workload_raw.get("show_fail"),
        "bus_ok": workload_raw.get("bus_ok"),
        "bus_fail": workload_raw.get("bus_fail"),
        "hmr_edits": workload_raw.get("hmr_edits"),
        "max_late_s": workload_raw.get("max_late_s"),
        "max_cli_ms": workload_raw.get("max_cli_ms"),
    }
    load_sec["delivery"] = delivery

    full_scan_count: int | None = (
        int(explain_raw.get("full_scan_count", 0) or 0) if load_tel_complete else None
    )
    cycles = int(fixture_raw.get("cycles", DEFAULT_CYCLES) or DEFAULT_CYCLES)
    period_s = float(fixture_raw.get("period_s", DEFAULT_PERIOD) or DEFAULT_PERIOD)
    tabs = list(fixture_raw.get("tabs") or DEFAULT_TABS.split(","))
    load_window_s = float(fixture_raw.get("load_window_s", DEFAULT_LOAD_DURATION) or DEFAULT_LOAD_DURATION)
    idle_window_s = float(fixture_raw.get("idle_window_s", DEFAULT_IDLE_DURATION) or DEFAULT_IDLE_DURATION)

    source_sha = str(guest_raw.get("source_sha") or guest_raw.get("metadata_commit") or "unknown")
    timestamp = recorded_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    metrics: dict[str, object] = {
        "ui_cpu_pct_of_1_core": load_sec["ui_cpu_pct_of_1_core"],
        "health_p95_ms": load_sec["health"]["p95_ms"],  # type: ignore[index]
        "file_opens_per_s_idle": idle_sec["opens"]["total_per_s"],  # type: ignore[index]
        "file_opens_per_s_load": load_sec["opens"]["total_per_s"],  # type: ignore[index]
        "sqlite_begin_immediate_per_s_idle": idle_sec["sqlite"]["begin_immediate_per_s"],  # type: ignore[index]
        "sqlite_begin_immediate_per_s_load": load_sec["sqlite"]["begin_immediate_per_s"],  # type: ignore[index]
        "slowest_sql_ms": None if slowest_sql is None else slowest_sql["max_ms"],
        "slowest_sql_statement": None if slowest_sql is None else slowest_sql["statement"],
        "full_scan_count": full_scan_count,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "rc_tag": rc_tag,
        "source_sha": source_sha,
        "source_sha_end": guest_raw.get("source_sha_end"),
        "metadata_commit": guest_raw.get("metadata_commit"),
        "recorded_at": timestamp,
        "target": dict(target_info),
        "fixture": {
            "description": (
                f"{int(round(load_window_s))}s load ({cycles} ticks @ {period_s:g}s), "
                f"{len(tabs)} remote Show+Workbench+HMR tabs, 0 model tokens"
            ),
            "workload_sha256": harness_hashes["workload.py"],
            "viewers_sha256": harness_hashes["viewers.py"],
            "verify_delivery_sha256": harness_hashes["verify_delivery.py"],
            "tabs": tabs,
            "cycles": cycles,
            "period_s": period_s,
            "warmup_s": float(fixture_raw.get("warmup_s", DEFAULT_WARMUP) or 0.0),
            "tab_settle_s": float(fixture_raw.get("tab_settle_s", DEFAULT_TAB_SETTLE) or 0.0),
            "idle_window_s": idle_window_s,
            "load_window_s": load_window_s,
            "health_probe_hz": float(fixture_raw.get("health_probe_hz", DEFAULT_PROBE_HZ) or DEFAULT_PROBE_HZ),
            "db_row_counts": guest_raw.get("db_row_counts") or {},
            "no_real_model_tokens": True,
        },
        "metrics": metrics,
        "idle": idle_sec,
        "load": load_sec,
        "sql": {
            "slowest": slowest_sql,
            "top_by_max_ms": top_sql,
            "growing_tables": list(explain_raw.get("growing_tables") or GROWING_TABLES),
            "explained_query_count": int(explain_raw.get("explained_query_count", 0) or 0),
            "unexplained_query_count": int(explain_raw.get("unexplained_query_count", 0) or 0),
            "full_scan_count": full_scan_count,
            "scan_query_count": int(explain_raw.get("scan_query_count", 0) or 0) if load_tel_complete else None,
            "temp_btree_query_count": (
                int(explain_raw.get("temp_btree_query_count", 0) or 0) if load_tel_complete else None
            ),
            "full_scan_queries": list(explain_raw.get("full_scan_queries") or []) if load_tel_complete else [],
        },
        "environment": guest_raw.get("environment") or {},
    }


def _to_number(value: object, *, is_integer: bool) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if is_integer:
        return int(value)  # type: ignore[arg-type]
    return float(value)  # type: ignore[arg-type]


def _missing_telemetry_roles(record: dict) -> list[str]:
    missing: list[str] = []
    for window in ("idle", "load"):
        sec = record.get(window)
        if not isinstance(sec, dict):
            continue
        tp = sec.get("telemetry_present")
        if not isinstance(tp, dict):
            continue
        for role in ("ui", "controller"):
            if tp.get(role) is False:
                missing.append(f"{window}.{role}")
    return missing


def compare_records(current: dict, previous: dict | None = None) -> ComparisonResult:
    """Compare current RC record against previous RC record without gating."""
    cur_metrics = current.get("metrics") if isinstance(current.get("metrics"), dict) else {}
    prev_metrics = (
        previous.get("metrics")
        if isinstance(previous, dict) and isinstance(previous.get("metrics"), dict)
        else {}
    )
    rows: list[MetricDelta] = []
    for spec in METRIC_SPECS:
        cur_val = _to_number(cur_metrics.get(spec.key), is_integer=spec.is_integer)
        prev_val = (
            _to_number(prev_metrics.get(spec.key), is_integer=spec.is_integer)
            if previous is not None
            else None
        )
        delta: float | int | None = None
        pct_change: float | None = None
        worse = False
        if cur_val is not None and prev_val is not None:
            raw_delta = cur_val - prev_val
            delta = int(raw_delta) if spec.is_integer else round(float(raw_delta), 4)
            if prev_val > 0:
                pct_change = (float(raw_delta) / float(prev_val)) * 100.0
                worse = float(raw_delta) >= spec.abs_threshold and (
                    float(raw_delta) / float(prev_val) >= spec.rel_threshold
                )
            else:
                pct_change = None
                worse = float(raw_delta) >= spec.abs_threshold
        rows.append(
            MetricDelta(
                spec=spec,
                current=cur_val,
                previous=prev_val,
                delta=delta,
                pct_change=pct_change,
                clearly_worse=worse,
            )
        )

    warnings: list[str] = []
    cur_missing = _missing_telemetry_roles(current)
    if cur_missing:
        warnings.append(
            f"Probe telemetry incomplete for {current.get('rc_tag', 'this RC')} "
            f"(missing: {', '.join(cur_missing)}); affected metrics shown as n/a."
        )
    if previous is not None:
        prev_missing = _missing_telemetry_roles(previous)
        if prev_missing:
            warnings.append(
                f"Probe telemetry incomplete for {previous.get('rc_tag', 'previous RC')} "
                f"(missing: {', '.join(prev_missing)}); affected metrics shown as n/a."
            )
        cur_fix = current.get("fixture") if isinstance(current.get("fixture"), dict) else {}
        prev_fix = previous.get("fixture") if isinstance(previous.get("fixture"), dict) else {}
        cur_win = cur_fix.get("load_window_s")
        prev_win = prev_fix.get("load_window_s")
        cur_cyc = cur_fix.get("cycles")
        prev_cyc = prev_fix.get("cycles")
        cur_per = cur_fix.get("period_s")
        prev_per = prev_fix.get("period_s")
        if (cur_win, cur_cyc, cur_per) != (prev_win, prev_cyc, prev_per):
            warnings.append(
                f"Workload window differs ({current.get('rc_tag', 'this RC')}: "
                f"{cur_win}s / {cur_cyc} ticks @ {cur_per}s vs "
                f"{previous.get('rc_tag', 'previous RC')}: {prev_win}s / {prev_cyc} ticks @ {prev_per}s); "
                "do not compare raw totals directly."
            )
        for digest_key in ("workload_sha256", "viewers_sha256"):
            if cur_fix.get(digest_key) and prev_fix.get(digest_key) and cur_fix[digest_key] != prev_fix[digest_key]:
                warnings.append(f"Harness digest {digest_key} changed between records.")

    worse_rows = tuple(r for r in rows if r.clearly_worse)
    return ComparisonResult(
        current_tag=str(current.get("rc_tag") or "this RC"),
        previous_tag=None if previous is None else str(previous.get("rc_tag") or "previous RC"),
        rows=tuple(rows),
        worse_rows=worse_rows,
        warnings=tuple(warnings),
    )


def _fmt_value(spec: MetricSpec, value: float | int | None) -> str:
    if value is None:
        return "n/a"
    if spec.is_integer:
        return str(int(value))
    formatted = f"{float(value):.{spec.decimals}f}"
    if spec.unit == "%":
        return f"{formatted}%"
    if spec.unit:
        return f"{formatted} {spec.unit}"
    return formatted


def _fmt_delta(row: MetricDelta, *, has_previous: bool) -> str:
    if not has_previous:
        return "baseline"
    if row.delta is None:
        return "n/a"
    spec = row.spec
    if spec.is_integer:
        sign = "+" if int(row.delta) > 0 else ""
        text = f"{sign}{int(row.delta)}"
    else:
        sign = "+" if float(row.delta) > 0 else ""
        unit = " pp" if spec.unit == "%" else (f" {spec.unit}" if spec.unit else "")
        text = f"{sign}{float(row.delta):.{spec.decimals}f}{unit}"
        if row.pct_change is not None:
            psign = "+" if row.pct_change > 0 else ""
            text = f"{text} ({psign}{row.pct_change:.0f}%)"
        elif float(row.delta) > 0 and row.previous == 0:
            text = f"{text} (from 0)"
    if row.clearly_worse:
        return f"**{text} (worse)**"
    return text


def _short_sha(sha: object) -> str:
    text = str(sha or "").strip()
    return text[:9] if text else "unknown"


def _truncate_sql(stmt: object, limit: int = 120) -> str:
    text = " ".join(str(stmt or "").split()).replace("`", "'")
    if not text:
        return "none"
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def format_markdown_comparison(current: dict, previous: dict | None = None) -> str:
    """Render the short RC hand-over comparison table and one-line regression callout."""
    cmp = compare_records(current, previous)
    cur_sha = _short_sha(current.get("source_sha"))
    cur_col = f"{cmp.current_tag} (`{cur_sha}`)"
    if previous is not None and cmp.previous_tag is not None:
        prev_sha = _short_sha(previous.get("source_sha"))
        prev_col = f"{cmp.previous_tag} (`{prev_sha}`)"
    else:
        prev_col = "Previous RC"

    fixture = current.get("fixture") if isinstance(current.get("fixture"), dict) else {}
    delivery = (
        (current.get("load") or {}).get("delivery")
        if isinstance(current.get("load"), dict)
        else {}
    )
    if isinstance(delivery, dict) and isinstance(delivery.get("ok"), bool):
        delivery_status = "pass" if delivery["ok"] else "FAIL"
    else:
        delivery_status = "unknown"
    desc = str(fixture.get("description") or "60s load, 3 remote tabs, 0 model tokens")

    lines = [
        f"RC perf record — {desc}; delivery check: `{delivery_status}`.",
        "",
        f"| Metric | {cur_col} | {prev_col} | Change |",
        "| --- | ---: | ---: | ---: |",
    ]
    for row in cmp.rows:
        cur_s = _fmt_value(row.spec, row.current)
        prev_s = "—" if previous is None else _fmt_value(row.spec, row.previous)
        chg_s = _fmt_delta(row, has_previous=previous is not None)
        lines.append(f"| {row.spec.label} | {cur_s} | {prev_s} | {chg_s} |")

    slowest_stmt = (current.get("metrics") or {}).get("slowest_sql_statement")
    lines.append("")
    lines.append(f"Slowest SQL: `{_truncate_sql(slowest_stmt)}`")

    if previous is None:
        lines.append("Baseline record (no previous RC to compare).")
    elif not cmp.worse_rows:
        lines.append("Clearly worse: none.")
    else:
        parts = []
        for row in cmp.worse_rows:
            prev_s = _fmt_value(row.spec, row.previous)
            cur_s = _fmt_value(row.spec, row.current)
            if row.pct_change is not None and not row.spec.is_integer:
                parts.append(f"{row.spec.label} ({prev_s} -> {cur_s}, +{row.pct_change:.0f}%)")
            elif row.spec.is_integer and row.delta is not None:
                parts.append(f"{row.spec.label} ({prev_s} -> {cur_s}, +{int(row.delta)})")
            else:
                parts.append(f"{row.spec.label} ({prev_s} -> {cur_s})")
        lines.append("Clearly worse: " + "; ".join(parts) + ".")

    for warning in cmp.warnings:
        lines.append(f"Warning: {warning}")

    return "\n".join(lines) + "\n"


def load_record(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or "metrics" not in payload:
        raise ValueError(f"Not a valid RC perf record: {path}")
    return payload


def find_previous_record(
    records_dir: Path,
    current_rc_tag: str,
    *,
    exclude_path: Path | None = None,
) -> Path | None:
    """Return the most recent prior RC record in records_dir, if any."""
    if not records_dir.is_dir():
        return None
    excluded = exclude_path.resolve() if exclude_path is not None else None
    candidates: list[tuple[str, str, Path]] = []
    for candidate in sorted(records_dir.glob("*.json")):
        if excluded is not None and candidate.resolve() == excluded:
            continue
        try:
            payload = load_record(candidate)
        except Exception:
            continue
        if str(payload.get("rc_tag") or "") == current_rc_tag:
            continue
        recorded_at = str(payload.get("recorded_at") or "")
        candidates.append((recorded_at, candidate.name, candidate))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def _incus_exec(
    runner: reg.Runner,
    remote: str | None,
    target: reg.RegressionTarget,
    command: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    input_text: str | None = None,
    capture: bool = False,
    check: bool = True,
    timeout: float | None = None,
):
    full_cmd = reg.incus(
        "exec",
        reg.remote_ref(remote, target.instance),
        "--",
        *command,
        project=target.project,
    )
    return runner.run(
        full_cmd,
        input_bytes=input_bytes,
        input_text=input_text,
        capture=capture,
        check=check,
        timeout=timeout,
    )


def _guest_avibe_shell_cmd(snippet: str) -> list[str]:
    script = (
        "set -a; "
        "[ ! -f /etc/avibe-regression.env ] || . /etc/avibe-regression.env; "
        "VIBE_DEPLOYMENT_ENV=regression; "
        "AVIBE_ALLOW_DEV_STATE_MIGRATION=1; "
        f"VIBE_INTERNAL_DISPATCH_SOCKET={reg.INTERNAL_DISPATCH_SOCKET}; "
        "set +a; "
        f"cd {reg.SOURCE_DIR} && {snippet}"
    )
    return ["sudo", "-H", "-u", reg.SERVICE_USER, "--", "bash", "-lc", script]


def _wait_guest_health(
    runner: reg.Runner,
    remote: str | None,
    target: reg.RegressionTarget,
    port: int,
) -> None:
    wait_script = (
        f"for _ in $(seq 1 180); do "
        f"curl -fsS -o /dev/null http://127.0.0.1:{port}/health && exit 0; "
        f"sleep 0.5; "
        f"done; "
        f"echo 'Timed out waiting for local /health' >&2; exit 1"
    )
    _incus_exec(runner, remote, target, ["bash", "-lc", wait_script], timeout=120.0)


def _probe_dropin_content() -> str:
    return textwrap.dedent(
        f"""\
        [Service]
        Environment=PYTHONPATH={GUEST_PROBE_DIR}
        Environment=AVIBE_RC_PERF_PROBE=1
        Environment=AVIBE_RC_PERF_DIR={GUEST_PROBE_OUT_DIR}
        """
    )


def _set_instance_hold_values(
    runner: reg.Runner,
    remote: str | None,
    target: reg.RegressionTarget,
    values: tuple[str, str, str],
    *,
    check: bool = True,
) -> None:
    runner.run(
        reg.incus(
            "config",
            "set",
            reg.remote_ref(remote, target.instance),
            *(f"{key}={value}" for key, value in zip(reg.HOLD_CONFIG_KEYS, values)),
            project=target.project,
        ),
        check=check,
        timeout=30.0,
    )


def _cmd_record(args: argparse.Namespace) -> int:
    if int(args.ui_port) != reg.DEFAULT_UI_PORT:
        raise ValueError(
            f"Unsupported --ui-port {args.ui_port}: frozen v3 viewers.py connects to container "
            f"loopback port {reg.DEFAULT_UI_PORT}. Omit --ui-port or pass {reg.DEFAULT_UI_PORT}."
        )
    harness_hashes = verify_frozen_harness(HARNESS_DIR)
    repo_root = reg.current_repo_root()
    records_dir = Path(args.records_dir).expanduser().resolve() if args.records_dir else default_records_dir(repo_root)
    run_id = sanitize_rc_tag(args.rc_tag)
    out_path = Path(args.out).expanduser().resolve() if args.out else (records_dir / f"{run_id}.json")

    if not args.dry_run:
        reg.require_incus()
    runner = reg.Runner(dry_run=args.dry_run)

    # Resolve target using incus_regression conventions without allocating new ports.
    target_ns = argparse.Namespace(
        target=args.target,
        slug=args.slug,
        remote=args.remote,
        ui_host=None,
        ui_port=args.ui_port,
        host_port=None,
        worktree_port_start=reg.DEFAULT_WORKTREE_PORT_START,
        worktree_port_end=reg.DEFAULT_WORKTREE_PORT_END,
    )
    target = reg.resolve_target(target_ns, repo_root, dry_run=args.dry_run, allocate_port=False)

    # Hold target_update_lock across hold check, setup, measurement, and cleanup so no
    # concurrent `up`/`down`/`delete` or second recording can race on the target.
    with reg.target_update_lock(repo_root, args.remote, target.project, dry_run=args.dry_run, blocking=False):
        established_temp_hold = False
        probe_installed = False
        try:
            existing_hold: str | None = None
            if not args.dry_run:
                rec = reg.instance_record(runner, args.remote, target.project, target.instance)
                if rec is None:
                    raise reg.RegressionError(
                        f"Regression instance {target.instance} in project {target.project} does not exist. "
                        "Start it first with scripts/incus_regression.py up."
                    )
                reg.require_mutation_hold(target, rec, args.hold_owner)
                existing_hold = reg.describe_instance_hold(rec)

            # Long-running measurement work must hold its environment (AGENTS.md).
            # For an unheld worktree target, establish a temporary owner hold and
            # release only that temporary hold in finally (never clear a caller's hold).
            if existing_hold is None and (args.dry_run and target.target != reg.MASTER_TARGET or not args.dry_run):
                temp_owner = (args.hold_owner or "").strip() or f"rc-perf:{run_id}"
                temp_reason = f"RC perf record ({args.rc_tag})"
                temp_since = datetime.now(timezone.utc).isoformat()
                _set_instance_hold_values(runner, args.remote, target, (temp_owner, temp_reason, temp_since))
                established_temp_hold = True

            # 1. Push frozen harness + probe scripts into guest /home/avibe/rc4probe.
            _incus_exec(
                runner,
                args.remote,
                target,
                ["bash", "-lc", f"mkdir -p {shlex.quote(GUEST_PROBE_DIR)} {shlex.quote(GUEST_PROBE_OUT_DIR)}"],
                timeout=30.0,
            )
            for filename in HARNESS_PUSH_FILES:
                src = HARNESS_DIR / filename
                dst = f"{GUEST_PROBE_DIR}/{filename}"
                _incus_exec(
                    runner,
                    args.remote,
                    target,
                    ["bash", "-lc", f"cat > {shlex.quote(dst)}"],
                    input_bytes=src.read_bytes(),
                    timeout=30.0,
                )
            _incus_exec(
                runner,
                args.remote,
                target,
                ["chown", "-R", f"{reg.SERVICE_USER}:{reg.SERVICE_USER}", GUEST_PROBE_DIR],
                timeout=30.0,
            )

            # 2. Ensure synthetic remote fixture & 3 Show pages exist (refuses to overwrite real pairing).
            setup_cmd = (
                f"{reg.VENV_DIR}/bin/python {GUEST_PROBE_DIR}/guest_runner.py setup "
                f"--public-host {shlex.quote(args.public_host)} --port {int(args.ui_port)}"
            )
            _incus_exec(runner, args.remote, target, _guest_avibe_shell_cmd(setup_cmd), timeout=180.0)

            # 3. Install temporary probe drop-in, restart service, run measurement.
            dropin = _probe_dropin_content()
            _incus_exec(
                runner,
                args.remote,
                target,
                [
                    "bash",
                    "-lc",
                    f"rm -rf {shlex.quote(GUEST_PROBE_OUT_DIR)} && mkdir -p {shlex.quote(GUEST_PROBE_OUT_DIR)} "
                    f"&& chown -R {reg.SERVICE_USER}:{reg.SERVICE_USER} {shlex.quote(GUEST_PROBE_OUT_DIR)} "
                    f"&& mkdir -p {shlex.quote(SYSTEMD_DROPIN_DIR)} "
                    f"&& cat > {shlex.quote(SYSTEMD_DROPIN_PATH)}",
                ],
                input_text=dropin,
                timeout=30.0,
            )
            probe_installed = True
            _incus_exec(runner, args.remote, target, ["systemctl", "daemon-reload"], timeout=30.0)
            _incus_exec(runner, args.remote, target, ["systemctl", "restart", reg.SERVICE_NAME], timeout=90.0)
            _wait_guest_health(runner, args.remote, target, int(args.ui_port))

            guest_result_path = f"{GUEST_PROBE_OUT_DIR}/measure_{run_id}.json"
            measure_cmd = (
                f"{reg.VENV_DIR}/bin/python {GUEST_PROBE_DIR}/guest_runner.py measure "
                f"--run-id {shlex.quote(run_id)} "
                f"--port {int(args.ui_port)} "
                f"--tabs {shlex.quote(args.tabs)} "
                f"--cycles {int(args.cycles)} "
                f"--period {float(args.period):g} "
                f"--idle-duration {float(args.idle_duration):g} "
                f"--load-duration {float(args.load_duration):g} "
                f"--warmup {float(args.warmup):g} "
                f"--tab-settle {float(args.tab_settle):g} "
                f"--probe-hz {float(args.probe_hz):g} "
                f"--probe-out {shlex.quote(GUEST_PROBE_OUT_DIR)} "
                f"--out {shlex.quote(guest_result_path)}"
            )
            measure_timeout = (
                float(args.warmup)
                + float(args.idle_duration)
                + float(args.tab_settle)
                + float(args.load_duration)
                + 180.0
            )
            _incus_exec(
                runner,
                args.remote,
                target,
                _guest_avibe_shell_cmd(measure_cmd),
                timeout=measure_timeout,
            )
            proc = _incus_exec(
                runner,
                args.remote,
                target,
                ["cat", guest_result_path],
                capture=True,
                timeout=30.0,
            )
        finally:
            try:
                if probe_installed and not args.keep_probe:
                    _incus_exec(
                        runner,
                        args.remote,
                        target,
                        ["rm", "-f", SYSTEMD_DROPIN_PATH],
                        check=False,
                        timeout=30.0,
                    )
                    _incus_exec(
                        runner,
                        args.remote,
                        target,
                        ["systemctl", "daemon-reload"],
                        check=False,
                        timeout=30.0,
                    )
                    _incus_exec(
                        runner,
                        args.remote,
                        target,
                        ["systemctl", "restart", reg.SERVICE_NAME],
                        check=False,
                        timeout=90.0,
                    )
                    if not args.dry_run:
                        _wait_guest_health(runner, args.remote, target, int(args.ui_port))
            finally:
                if established_temp_hold:
                    _set_instance_hold_values(runner, args.remote, target, ("", "", ""), check=False)

    if args.dry_run:
        print(f"[dry-run] Would write RC perf record to: {out_path}")
        return 0

    try:
        guest_raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise reg.RegressionError(f"Could not parse guest measurement JSON: {exc}") from exc

    record = build_perf_record(
        rc_tag=args.rc_tag,
        guest_raw=guest_raw,
        target_info={
            "type": target.target,
            "slug": target.slug,
            "project": target.project,
            "instance": target.instance,
        },
        harness_hashes=harness_hashes,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(out_path)
    print(f"Wrote RC perf record: {out_path}", file=sys.stderr)

    if args.previous:
        prev_path = Path(args.previous).expanduser().resolve()
        previous_record = load_record(prev_path)
    else:
        prev_path = find_previous_record(records_dir, args.rc_tag, exclude_path=out_path)
        previous_record = load_record(prev_path) if prev_path is not None and prev_path.is_file() else None

    sys.stdout.write(format_markdown_comparison(record, previous_record))
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    current = load_record(Path(args.current).expanduser().resolve())
    previous = load_record(Path(args.previous).expanduser().resolve()) if args.previous else None
    sys.stdout.write(format_markdown_comparison(current, previous))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record and compare Avibe's standing per-RC performance numbers."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    rec_p = sub.add_parser("record", help="Run the 60 s window on an Incus regression target and write a JSON record.")
    rec_p.add_argument("--rc-tag", required=True, help="RC label/tag to record (e.g. gh-v3.5.0rc4).")
    rec_p.add_argument("--target", choices=sorted(reg.TARGETS), default=reg.WORKTREE_TARGET)
    rec_p.add_argument("--slug", default=None, help="Worktree regression slug (for --target worktree).")
    rec_p.add_argument("--remote", type=reg.normalized_remote, default=None, help="Optional Incus remote name.")
    rec_p.add_argument("--hold-owner", default=None, help="Hold owner matching the target instance hold.")
    rec_p.add_argument(
        "--ui-port",
        type=int,
        default=reg.DEFAULT_UI_PORT,
        help=f"In-container UI port (only {reg.DEFAULT_UI_PORT} is supported by frozen viewers.py).",
    )
    rec_p.add_argument("--public-host", default=DEFAULT_PUBLIC_HOST)
    rec_p.add_argument("--tabs", default=DEFAULT_TABS)
    rec_p.add_argument("--cycles", type=int, default=DEFAULT_CYCLES)
    rec_p.add_argument("--period", type=float, default=DEFAULT_PERIOD)
    rec_p.add_argument("--idle-duration", type=float, default=DEFAULT_IDLE_DURATION)
    rec_p.add_argument("--load-duration", type=float, default=DEFAULT_LOAD_DURATION)
    rec_p.add_argument("--warmup", type=float, default=DEFAULT_WARMUP)
    rec_p.add_argument("--tab-settle", type=float, default=DEFAULT_TAB_SETTLE)
    rec_p.add_argument("--probe-hz", type=float, default=DEFAULT_PROBE_HZ)
    rec_p.add_argument("--records-dir", default=None, help="Directory for per-RC JSON records.")
    rec_p.add_argument("--out", default=None, help="Explicit output JSON path.")
    rec_p.add_argument("--previous", default=None, help="Previous RC JSON record to compare against.")
    rec_p.add_argument("--keep-probe", action="store_true", help="Keep systemd probe drop-in installed after run.")
    rec_p.add_argument("--dry-run", action="store_true", help="Print planned Incus commands without running them.")

    cmp_p = sub.add_parser("compare", help="Print the markdown comparison table for one or two JSON records.")
    cmp_p.add_argument("current", help="Path to this RC's JSON record.")
    cmp_p.add_argument("previous", nargs="?", default=None, help="Optional path to previous RC's JSON record.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "record":
            return _cmd_record(args)
        if args.command == "compare":
            return _cmd_compare(args)
    except (reg.RegressionError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
