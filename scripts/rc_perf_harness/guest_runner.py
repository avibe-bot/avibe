#!/usr/bin/env python3
"""Guest-side setup and measurement driver for the standing per-RC performance record.

Runs INSIDE an isolated Incus regression container (never on the operator's Mac).
Uses only Python stdlib + packages already installed in /opt/avibe/venv.
Drives the frozen v3 harness (workload.py, viewers.py, verify_delivery.py) unmodified.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

PROBE_ROOT = Path("/home/avibe/rc4probe")
COOKIES_PATH = PROBE_ROOT / "cookies.json"
PAGES_PATH = PROBE_ROOT / "pages.json"
DEFAULT_PROBE_OUT = PROBE_ROOT / "probe_out"
DEFAULT_PUBLIC_HOST = "rc4-remote.avibe.test"
DEFAULT_UI_PORT = 5123
DEFAULT_TABS = "owner_a1:0,owner_a1:1,owner_a2:2"
DEFAULT_CYCLES = 30
DEFAULT_PERIOD = 2.0
DEFAULT_IDLE_DURATION = 60.0
DEFAULT_LOAD_DURATION = 60.0
DEFAULT_WARMUP = 30.0
DEFAULT_TAB_SETTLE = 15.0
DEFAULT_PROBE_HZ = 2.0
VIBE_BIN = "/opt/avibe/venv/bin/vibe"
PYTHON_BIN = "/opt/avibe/venv/bin/python"
METADATA_PATH = Path("/var/lib/avibe-regression/metadata.json")
SQLITE_STATE_PATH = Path("/home/avibe/.avibe/state/vibe.sqlite")

GROWING_TABLES = (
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
_GROWING_SET = frozenset(GROWING_TABLES)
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


def _ident_from_match(match: re.Match[str], start_group: int = 1) -> str:
    for offset in range(4):
        val = match.group(start_group + offset)
        if val is not None:
            return val
    return ""


def _extract_table_aliases(sql: str) -> dict[str, str]:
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
            # Optional explicit AS keyword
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
            # Only comma-separated FROM tables continue the table-ref list.
            while cur < length and cleaned[cur].isspace():
                cur += 1
            if cur < length and cleaned[cur] == ",":
                cur += 1
                continue
            break
        pos = max(cur, clause.end())
    return aliases


def _clk_tck() -> int:
    return int(os.sysconf("SC_CLK_TCK"))


def _parse_proc_stat(stat_text: str, clk_tck: int) -> tuple[float, float] | tuple[None, None]:
    idx = stat_text.rfind(")")
    if idx < 0:
        return None, None
    fields = stat_text[idx + 1 :].split()
    if len(fields) < 20:
        return None, None
    return (int(fields[11]) + int(fields[12])) / clk_tck, int(fields[19]) / clk_tck


def _proc_cpu(pid: int) -> tuple[float | None, float | None]:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None, None
    return _parse_proc_stat(text, _clk_tck())


def _find_pids() -> dict[str, int]:
    found: dict[str, int] = {}
    for proc_dir in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(proc_dir))
            cmd = Path(proc_dir, "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore")
        except OSError:
            continue
        if "run_ui_server" in cmd or "vibe.ui_server" in cmd:
            found["ui"] = pid
        elif ("main.py" in cmd or "service_main.py" in cmd) and "run_ui_server" not in cmd:
            found.setdefault("controller", pid)
        elif "cli-proxy-api" in cmd or "cliproxyapi" in cmd:
            found["model_hub"] = pid
        elif "show-runtime" in cmd and "node" in cmd:
            found[f"show_runtime_node_{pid}"] = pid
        elif "vite" in cmd:
            found[f"vite_{pid}"] = pid
    return found


def _named_cpu() -> dict[str, float]:
    out: dict[str, float] = {}
    for name, pid in _find_pids().items():
        cpu_s, _ = _proc_cpu(pid)
        if cpu_s is not None:
            out[name] = cpu_s
    return out


def _wait_for_ui_pid(timeout_s: float = 60.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        pid = _find_pids().get("ui")
        if pid is not None:
            return pid
        time.sleep(0.25)
    raise RuntimeError("Timed out waiting for UI server PID in /proc")


def _read_version_sha(port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=5) as resp:
            payload = json.load(resp)
        rev = payload.get("build", {}).get("revision")
        return str(rev) if rev else None
    except Exception:
        return None


def _read_metadata_commit() -> str | None:
    try:
        payload = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
        commit = payload.get("commit")
        return str(commit) if commit else None
    except Exception:
        return None


def _read_environment() -> dict[str, object]:
    mem_mib = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_mib = int(line.split()[1]) // 1024
                break
    except OSError:
        pass
    loadavg = None
    try:
        loadavg = Path("/proc/loadavg").read_text(encoding="utf-8").split()[:3]
    except OSError:
        pass
    return {
        "vcpus": os.cpu_count(),
        "mem_mib": mem_mib,
        "kernel": f"{platform.system()} {platform.release()}",
        "loadavg": loadavg,
    }


def _read_db_row_counts(db_path: Path) -> dict[str, int]:
    if not db_path.is_file():
        return {}
    counts: dict[str, int] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for table in GROWING_TABLES:
                if table in tables:
                    row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
                    counts[table] = int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return counts


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    xs = sorted(values)
    idx = min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))
    return xs[idx]


def _read_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    if not path.is_file():
        return records
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        pass
    return records


def _load_role_telemetry(probe_out: Path, role: str, pid: int | None) -> list[dict]:
    if pid is not None:
        direct = probe_out / f"telemetry_{role}_{pid}.jsonl"
        if direct.is_file():
            return _read_jsonl(direct)
    files = sorted(probe_out.glob(f"telemetry_{role}_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return _read_jsonl(files[0]) if files else []


def _empty_telemetry_summary(
    wall_s: float,
    *,
    hook_errors: dict[str, str] | None = None,
    coverage_error: str | None = None,
) -> dict[str, object]:
    summary: dict[str, object] = {
        "present": False,
        "wall_s": round(max(0.0, wall_s), 3),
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
    if hook_errors:
        summary["hook_errors"] = hook_errors
    if coverage_error:
        summary["coverage_error"] = coverage_error
    return summary


def _summarize_role_telemetry(records: list[dict], t_start: float, t_end: float) -> dict[str, object]:
    expected_span = max(0.0, t_end - t_start)
    if not records:
        return _empty_telemetry_summary(expected_span)

    ordered = sorted(records, key=lambda r: float(r.get("t", 0.0)))
    before = [r for r in ordered if float(r.get("t", 0.0)) <= t_start]
    in_window = [r for r in ordered if t_start < float(r.get("t", 0.0)) <= t_end + 1.5]
    if not in_window:
        return _empty_telemetry_summary(expected_span, coverage_error="no_samples_in_window")

    hook_errors: dict[str, str] = {}
    for rec in ordered:
        errs = rec.get("hook_errors")
        if isinstance(errs, dict):
            for mod_name, detail in errs.items():
                hook_errors[str(mod_name)] = str(detail)

    if before:
        base = before[-1]
        end_rec = in_window[-1]
    elif len(in_window) >= 2:
        base = in_window[0]
        end_rec = in_window[-1]
    else:
        return _empty_telemetry_summary(expected_span, hook_errors=hook_errors, coverage_error="single_sample_only")

    base_t = float(base.get("t", 0.0))
    end_t = float(end_rec.get("t", 0.0))
    dt = end_t - base_t
    if dt <= 0.0:
        return _empty_telemetry_summary(expected_span, hook_errors=hook_errors, coverage_error="zero_span")

    if base.get("pid") is not None and end_rec.get("pid") is not None and base.get("pid") != end_rec.get("pid"):
        return _empty_telemetry_summary(expected_span, hook_errors=hook_errors, coverage_error="pid_changed")

    if expected_span > 0.0:
        start_slack = max(5.0, expected_span * 0.15)
        end_slack = max(3.0, expected_span * 0.10)
        if abs(base_t - t_start) > start_slack or end_t < (t_end - end_slack) or dt < (expected_span * 0.85):
            return _empty_telemetry_summary(
                expected_span,
                hook_errors=hook_errors,
                coverage_error=f"partial_coverage_{dt:.1f}s_of_{expected_span:.1f}s",
            )

    if hook_errors:
        return _empty_telemetry_summary(dt, hook_errors=hook_errors)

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

    # Build full query catalog across the process lifetime, then slice SQL events
    # strictly by per-statement execution timestamp [t_start, t_end].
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


def _run_sample_window(
    *,
    duration_s: float,
    port: int,
    probe_hz: float,
    probe_out: Path,
) -> dict[str, object]:
    ui_pid = _wait_for_ui_pid()
    pids_before = _find_pids()
    ctrl_pid = pids_before.get("controller")
    ui_cpu0, _ = _proc_cpu(ui_pid)
    named0 = _named_cpu()

    latencies: list[float] = []
    errors = [0]
    stop = threading.Event()

    def _probe_loop() -> None:
        period = (1.0 / probe_hz) if probe_hz > 0 else None
        while not stop.is_set() and period is not None:
            t_req = time.perf_counter()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status == 200:
                    latencies.append((time.perf_counter() - t_req) * 1000.0)
                else:
                    errors[0] += 1
            except Exception:
                errors[0] += 1
            remaining = period - (time.perf_counter() - t_req)
            if remaining > 0:
                stop.wait(remaining)

    t0 = time.time()
    mono0 = time.monotonic()
    probe_thread = threading.Thread(target=_probe_loop, daemon=True)
    probe_thread.start()
    try:
        while True:
            rem = duration_s - (time.monotonic() - mono0)
            if rem <= 0:
                break
            time.sleep(min(1.0, rem))
    finally:
        stop.set()
        probe_thread.join(timeout=5.0)
    t1 = time.time()
    wall_s = max(1e-3, time.monotonic() - mono0)

    pids_after = _find_pids()
    ui_pid_end = pids_after.get("ui")
    ui_cpu1, _ = _proc_cpu(ui_pid)
    named1 = _named_cpu()

    # Wait briefly so the 1 Hz probe dumper flushes the final tick covering t1.
    time.sleep(1.5)

    ui_cpu_s = (ui_cpu1 - ui_cpu0) if (ui_cpu0 is not None and ui_cpu1 is not None and ui_pid == ui_pid_end) else None
    ui_cpu_pct = round((ui_cpu_s / wall_s) * 100.0, 2) if ui_cpu_s is not None else None

    ui_tel = _summarize_role_telemetry(_load_role_telemetry(probe_out, "ui", ui_pid), t0, t1)
    ctrl_tel = _summarize_role_telemetry(_load_role_telemetry(probe_out, "controller", ctrl_pid), t0, t1)

    other_cpu = {
        k: round(max(0.0, named1.get(k, 0.0) - named0.get(k, 0.0)), 3)
        for k in named1
        if k != "ui"
    }

    return {
        "wall_s": round(wall_s, 2),
        "ui_pid": ui_pid,
        "ui_pid_same_at_end": ui_pid == ui_pid_end,
        "ui_cpu_seconds": None if ui_cpu_s is None else round(ui_cpu_s, 3),
        "ui_cpu_pct_of_1_core": ui_cpu_pct,
        "other_cpu_seconds": other_cpu,
        "health": {
            "probe_hz": probe_hz,
            "n": len(latencies),
            "errors": errors[0],
            "p50_ms": None if not latencies else round(_percentile(latencies, 0.50) or 0.0, 2),
            "p95_ms": None if not latencies else round(_percentile(latencies, 0.95) or 0.0, 2),
            "max_ms": None if not latencies else round(max(latencies), 2),
        },
        "ui_telemetry": ui_tel,
        "controller_telemetry": ctrl_tel,
    }


def _explain_window_queries(probe_out: Path, active_query_ids: set[str]) -> dict[str, object]:
    entries: list[dict] = []
    for path in sorted(probe_out.glob("queries_*.jsonl")):
        entries.extend(_read_jsonl(path))

    seen: set[tuple[str, str]] = set()
    to_explain: list[dict] = []
    for item in entries:
        db_path = str(item.get("db_path") or "")
        norm_sql = str(item.get("norm_sql") or "")
        qid = str(item.get("query_id") or "")
        if not qid and norm_sql:
            qid = hashlib.sha256(norm_sql.encode("utf-8")).hexdigest()[:16]
        if not db_path or not qid or qid not in active_query_ids:
            continue
        if (db_path, qid) in seen:
            continue
        seen.add((db_path, qid))
        to_explain.append(item)

    conns: dict[str, sqlite3.Connection] = {}
    findings: list[dict[str, object]] = []
    scan_count = 0
    temp_btree_count = 0
    explained_count = 0
    unexplained_count = 0

    try:
        for item in to_explain:
            db_path = str(item["db_path"])
            raw_sql = str(item.get("raw_sql") or "")
            norm_sql = str(item.get("norm_sql") or "")
            params = item.get("params")
            if not Path(db_path).is_file():
                unexplained_count += 1
                continue
            conn = conns.get(db_path)
            if conn is None:
                try:
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
                    conns[db_path] = conn
                except sqlite3.Error:
                    unexplained_count += 1
                    continue
            try:
                if params is None:
                    rows = conn.execute("EXPLAIN QUERY PLAN " + raw_sql).fetchall()
                else:
                    rows = conn.execute("EXPLAIN QUERY PLAN " + raw_sql, params).fetchall()
                plan_lines = [str(row[-1]) for row in rows]
            except sqlite3.Error:
                unexplained_count += 1
                continue

            explained_count += 1
            aliases = _extract_table_aliases(raw_sql or norm_sql)
            touched_growing: set[str] = set()
            scanned_growing: set[str] = set()
            has_temp_btree = False
            for line in plan_lines:
                upper = line.upper()
                if "USE TEMP B-TREE" in upper:
                    has_temp_btree = True
                for match in _PLAN_TABLE_RE.finditer(line):
                    op = match.group(1).upper()
                    ident = match.group(2).lower()
                    table = aliases.get(ident, ident)
                    if table in _GROWING_SET:
                        touched_growing.add(table)
                        if op == "SCAN":
                            scanned_growing.add(table)

            kinds: list[str] = []
            if scanned_growing:
                kinds.append("SCAN")
                scan_count += 1
            if has_temp_btree and touched_growing:
                kinds.append("TEMP B-TREE")
                temp_btree_count += 1
            if kinds:
                findings.append(
                    {
                        "statement": norm_sql,
                        "role": str(item.get("role") or "unknown"),
                        "tables": sorted(touched_growing),
                        "kinds": kinds,
                        "plan": plan_lines[:10],
                    }
                )
    finally:
        for conn in conns.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass

    return {
        "growing_tables": list(GROWING_TABLES),
        "explained_query_count": explained_count,
        "unexplained_query_count": unexplained_count,
        "full_scan_count": len(findings),
        "scan_query_count": scan_count,
        "temp_btree_query_count": temp_btree_count,
        "full_scan_queries": findings[:25],
    }


SYNTHETIC_INSTANCE_ID = "inst_rc4test"
SYNTHETIC_CLIENT_ID = "vr_client_rc4test"
SYNTHETIC_ISSUER = "https://backend.invalid"
SYNTHETIC_TOKEN_ENDPOINT = "https://backend.invalid/oauth/token"
SYNTHETIC_JWKS_URI = "https://backend.invalid/oauth/jwks.json"


def _is_synthetic_remote_config(cloud: object) -> bool:
    """Whether remote_access.vibe_cloud is unconfigured or owned by this synthetic fixture."""
    existing_url = str(getattr(cloud, "public_url", "") or "").strip()
    existing_instance = str(getattr(cloud, "instance_id", "") or "").strip()
    existing_client = str(getattr(cloud, "client_id", "") or "").strip()
    existing_issuer = str(getattr(cloud, "issuer", "") or "").strip()
    existing_token = str(getattr(cloud, "token_endpoint", "") or "").strip()
    enabled = bool(getattr(cloud, "enabled", False))

    if not enabled and not existing_url and not existing_instance:
        return True

    # Tool-owned synthetic fixtures always bind to RFC 2606 `.invalid` backend endpoints
    # and the dedicated synthetic instance/client IDs, regardless of custom --public-host.
    return (
        existing_instance in {SYNTHETIC_INSTANCE_ID, "inst_rc_perf"}
        and existing_client in {"", SYNTHETIC_CLIENT_ID}
        and existing_issuer == SYNTHETIC_ISSUER
        and existing_token == SYNTHETIC_TOKEN_ENDPOINT
    )


def _verify_hmr_participation(workload_payload: dict, viewers_payload: dict) -> list[dict[str, object]]:
    """Supplement frozen verify_delivery.py with Vite HMR connection and update checks."""
    checks: list[dict[str, object]] = []
    cycles = int(workload_payload.get("cycles") or 0)
    expected_edits = cycles // 5
    actual_edits = int(workload_payload.get("hmr_edits") or 0)
    hmr_err = workload_payload.get("hmr_err")

    checks.append(
        {
            "ok": actual_edits == expected_edits and not hmr_err,
            "message": (
                f"hmr source edits={actual_edits} expected={expected_edits}"
                + (f" err={hmr_err}" if hmr_err else "")
            ),
        }
    )

    # Determine expected edits per page from workload.py's deterministic schedule:
    # `if n % 5 == 4: pages[(n // 5) % len(pages)]`
    page_tabs = [t for t in (viewers_payload.get("tabs") or []) if isinstance(t, dict) and t.get("page")]
    pages_order: list[str] = []
    for sent in workload_payload.get("sent") or []:
        if isinstance(sent, dict) and sent.get("page"):
            page = str(sent["page"])
            if page not in pages_order:
                pages_order.append(page)
    expected_by_page: dict[str, int] = {}
    if pages_order:
        for n in range(cycles):
            if n % 5 == 4:
                page = pages_order[(n // 5) % len(pages_order)]
                expected_by_page[page] = expected_by_page.get(page, 0) + 1

    if not page_tabs:
        checks.append({"ok": False, "message": "hmr tabs present (got 0 page tabs)"})
        return checks

    for tab in page_tabs:
        page = str(tab.get("page") or "unknown")
        hmr_open = bool(tab.get("hmr_open"))
        checks.append({"ok": hmr_open, "message": f"page {page}: hmr websocket opened ({hmr_open})"})
        need = expected_by_page.get(page, 1 if expected_edits > 0 else 0)
        if need > 0:
            hmr_types = tab.get("hmr_types") if isinstance(tab.get("hmr_types"), dict) else {}
            updates = int(hmr_types.get("update", 0) or 0) + int(hmr_types.get("full-reload", 0) or 0)
            checks.append(
                {
                    "ok": updates >= need,
                    "message": f"page {page}: hmr update/full-reload frames >= {need} (got {updates})",
                }
            )
    return checks


def _seed_hmr_fixture(page_dir: Path, page_label: str) -> None:
    """Write a deterministic, renderable src/pages/Home.tsx imported by index.tsx.

    Frozen workload.py appends comments to src/pages/Home.tsx every 5th cycle.
    Re-seeding Home.tsx and wiring index.tsx to re-export it guarantees that the
    first and every subsequent RC run start from identical bytes and exercise
    real Vite HMR invalidation on the displayed landing route.
    """
    pages_dir = page_dir / "src" / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    safe_label = json.dumps(page_label)
    (pages_dir / "Home.tsx").write_text(
        f"export default function Home() {{\n"
        f"  return <main data-rc-perf-page={safe_label}>RC Perf Fixture {page_label}</main>\n"
        f"}}\n",
        encoding="utf-8",
    )
    (pages_dir / "index.tsx").write_text('export { default } from "./Home"\n', encoding="utf-8")


def _require_frozen_port(port: int) -> None:
    if port != DEFAULT_UI_PORT:
        raise ValueError(
            f"Unsupported container UI port {port}: frozen v3 viewers.py connects to loopback port "
            f"{DEFAULT_UI_PORT}. Only port {DEFAULT_UI_PORT} is supported."
        )


def _cmd_setup(args: argparse.Namespace) -> int:
    _require_frozen_port(int(args.port))
    PROBE_ROOT.mkdir(parents=True, exist_ok=True)
    if str(Path("/opt/avibe/source")) not in sys.path:
        sys.path.insert(0, "/opt/avibe/source")
    from config.v2_config import V2Config
    from vibe import remote_access

    public_host = (args.public_host or DEFAULT_PUBLIC_HOST).strip()
    if not public_host or "://" in public_host or "/" in public_host or any(ch.isspace() for ch in public_host):
        raise ValueError(f"Invalid --public-host {public_host!r}: expected a bare hostname.")
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud

    if not _is_synthetic_remote_config(cloud):
        existing_url = str(getattr(cloud, "public_url", "") or "").strip()
        existing_instance = str(getattr(cloud, "instance_id", "") or "").strip()
        print(
            "Refusing to overwrite non-synthetic remote_access configuration "
            f"(instance_id={existing_instance!r}, public_url={existing_url!r}). "
            "Run RC perf recording on an isolated worktree target (--target worktree).",
            file=sys.stderr,
        )
        return 2

    if not cloud.session_secret:
        cloud.session_secret = secrets.token_urlsafe(32)
    cloud.enabled = True
    cloud.instance_id = SYNTHETIC_INSTANCE_ID
    cloud.client_id = SYNTHETIC_CLIENT_ID
    cloud.public_url = f"https://{public_host}"
    cloud.token_endpoint = SYNTHETIC_TOKEN_ENDPOINT
    cloud.redirect_uri = f"https://{public_host}/auth/callback"
    cloud.jwks_uri = SYNTHETIC_JWKS_URI
    cloud.issuer = SYNTHETIC_ISSUER
    config.save()
    config = V2Config.load()

    def _claims(role: str) -> dict[str, str]:
        return {
            "vibe_instance_id": config.remote_access.vibe_cloud.instance_id,
            "vibe_instance_role": role,
            "vibe_instance_access_source": "owner",
        }

    cookies_payload = {
        "public_host": public_host,
        "cookie_name": remote_access.SESSION_COOKIE_NAME,
        "cookies": {
            name: remote_access.make_session_cookie(config, email, sub, session_claims=_claims(role))
            for name, email, sub, role in (
                ("owner_a1", "alice@rc4.test", "rc4-user-alice", "owner"),
                ("owner_a2", "alice@rc4.test", "rc4-user-alice", "owner"),
                ("viewer_b", "bob@rc4.test", "rc4-user-bob", "viewer"),
            )
        },
    }
    COOKIES_PATH.write_text(json.dumps(cookies_payload), encoding="utf-8")
    os.chmod(COOKIES_PATH, stat.S_IRUSR | stat.S_IWUSR)

    # Reuse existing 3 Show pages if already created on disk.
    reuse_pages = False
    existing_pages: list[str] = []
    if PAGES_PATH.is_file():
        try:
            raw_pages = json.loads(PAGES_PATH.read_text(encoding="utf-8")).get("pages") or []
            if len(raw_pages) == 3 and all(
                (Path("/home/avibe/.avibe/show") / str(sid) / "src" / "App.tsx").is_file()
                for sid in raw_pages
            ):
                existing_pages = [str(sid) for sid in raw_pages]
                reuse_pages = True
        except Exception:
            reuse_pages = False

    if reuse_pages:
        for idx, sid in enumerate(existing_pages, start=1):
            _seed_hmr_fixture(Path("/home/avibe/.avibe/show") / sid, f"rc4-page-{idx}")
    else:
        def _local(method: str, path: str, body: dict | None = None) -> tuple[int, str]:
            conn = http.client.HTTPConnection("127.0.0.1", args.port, timeout=120)
            headers = {
                "Host": f"127.0.0.1:{args.port}",
                "Accept": "application/json",
                "Origin": f"http://127.0.0.1:{args.port}",
                "Cookie": "vibe_csrf_token=rc4csrf",
                "X-Vibe-CSRF-Token": "rc4csrf",
            }
            raw = None
            if body is not None:
                raw = json.dumps(body)
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", "replace")
            conn.close()
            return resp.status, data

        proj_dir = Path("/home/avibe/work/rc4proj")
        proj_dir.mkdir(parents=True, exist_ok=True)
        status, body = _local("POST", "/api/projects", {"folder_path": str(proj_dir), "display_name": "rc4proj"})
        if status not in {200, 201}:
            print(f"Failed to create synthetic project: HTTP {status}: {body[:200]}", file=sys.stderr)
            return 1
        proj = json.loads(body)
        project_id = proj.get("id") or proj.get("project_id")
        pages: list[str] = []
        for idx in (1, 2, 3):
            status, body = _local("POST", "/api/sessions", {"project_id": project_id, "title": f"rc4 page {idx}"})
            if status not in {200, 201}:
                print(f"Failed to create synthetic session {idx}: HTTP {status}: {body[:200]}", file=sys.stderr)
                return 1
            sess = json.loads(body)
            sid = sess.get("id") or (sess.get("session") or {}).get("id")
            if not sid:
                print(f"Missing session id in response: {body[:200]}", file=sys.stderr)
                return 1
            proc = subprocess.run([VIBE_BIN, "show", "path", "--session-id", sid], capture_output=True, text=True)
            if proc.returncode != 0:
                print(f"vibe show path failed for {sid}: {(proc.stdout + proc.stderr)[:300]}", file=sys.stderr)
                return 1
            _seed_hmr_fixture(Path("/home/avibe/.avibe/show") / sid, f"rc4-page-{idx}")
            pages.append(sid)
        PAGES_PATH.write_text(json.dumps({"project_id": project_id, "pages": pages}), encoding="utf-8")

    print(json.dumps({"ok": True, "public_host": public_host, "reused_pages": reuse_pages}))
    return 0


def _terminate_child(proc: subprocess.Popen[str] | None, *, sig: int = signal.SIGTERM, timeout: float = 10.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(sig)
    except OSError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5.0)
        except OSError:
            pass


def _cmd_measure(args: argparse.Namespace) -> int:
    _require_frozen_port(int(args.port))
    probe_out = Path(args.probe_out)
    probe_out.mkdir(parents=True, exist_ok=True)

    # Convert SIGTERM/SIGHUP into SystemExit so finally blocks always terminate
    # child processes (viewers.py with --duration 0 and workload.py).
    watched_sigs = [s for s in (signal.SIGTERM, getattr(signal, "SIGHUP", None)) if s is not None]
    prev_handlers: dict[int, object] = {}

    def _raise_on_signal(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    for sig in watched_sigs:
        prev_handlers[int(sig)] = signal.getsignal(sig)
        signal.signal(sig, _raise_on_signal)

    try:
        if args.warmup > 0:
            time.sleep(args.warmup)

        source_sha = _read_version_sha(args.port)
        metadata_commit = _read_metadata_commit()
        db_row_counts = _read_db_row_counts(SQLITE_STATE_PATH)

        # 1. Idle window (no simulated viewers, no workload)
        idle_summary = _run_sample_window(
            duration_s=args.idle_duration,
            port=args.port,
            probe_hz=args.probe_hz,
            probe_out=probe_out,
        )

        # 2. Load window: 3 simulated remote tabs (Workbench + Show + HMR) + frozen 30-tick workload
        viewers_out = probe_out / f"viewers_{args.run_id}.json"
        viewers_log = probe_out / f"viewers_{args.run_id}.log"
        workload_out = probe_out / f"workload_{args.run_id}.json"

        with viewers_log.open("w", encoding="utf-8") as vlog:
            viewers_proc = subprocess.Popen(
                [
                    PYTHON_BIN,
                    str(PROBE_ROOT / "viewers.py"),
                    "--tabs",
                    args.tabs,
                    "--duration",
                    "0",
                    "--out",
                    str(viewers_out),
                ],
                stdout=vlog,
                stderr=subprocess.STDOUT,
                text=True,
            )

        workload_proc: subprocess.Popen[str] | None = None
        completed_load = False
        try:
            if args.tab_settle > 0:
                time.sleep(args.tab_settle)

            workload_proc = subprocess.Popen(
                [
                    PYTHON_BIN,
                    str(PROBE_ROOT / "workload.py"),
                    "--cycles",
                    str(args.cycles),
                    "--period",
                    str(args.period),
                    "--run-id",
                    args.run_id,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            load_summary = _run_sample_window(
                duration_s=args.load_duration,
                port=args.port,
                probe_hz=args.probe_hz,
                probe_out=probe_out,
            )

            wl_stdout, wl_stderr = workload_proc.communicate(timeout=max(60.0, args.load_duration + 60.0))
            workload_out.write_text(wl_stdout or "", encoding="utf-8")
            try:
                workload_payload = json.loads((wl_stdout or "").strip() or "{}")
            except json.JSONDecodeError:
                workload_payload = {"parse_error": (wl_stderr or wl_stdout or "")[:300]}
            completed_load = True
        finally:
            # Ignore termination signals briefly while reaping children so none are orphaned.
            for sig in watched_sigs:
                signal.signal(sig, signal.SIG_IGN)
            _terminate_child(workload_proc, sig=signal.SIGTERM, timeout=10.0)
            if completed_load:
                time.sleep(2.0)
            _terminate_child(viewers_proc, sig=signal.SIGTERM, timeout=15.0)
            for sig in watched_sigs:
                signal.signal(sig, _raise_on_signal)

        verify_proc = subprocess.run(
            [PYTHON_BIN, str(PROBE_ROOT / "verify_delivery.py"), str(workload_out), str(viewers_out)],
            capture_output=True,
            text=True,
        )
        try:
            viewers_payload = json.loads(viewers_out.read_text(encoding="utf-8"))
        except Exception:
            viewers_payload = {}
        hmr_checks = _verify_hmr_participation(workload_payload, viewers_payload)

        active_query_ids: set[str] = set()
        for tel_key in ("ui_telemetry", "controller_telemetry"):
            tel = load_summary.get(tel_key)
            if isinstance(tel, dict) and isinstance(tel.get("sql_by_id"), dict):
                active_query_ids.update(str(k) for k in tel["sql_by_id"].keys())
        sql_explain = _explain_window_queries(probe_out, active_query_ids)

        result = {
            "source_sha": source_sha,
            "source_sha_end": _read_version_sha(args.port),
            "metadata_commit": metadata_commit,
            "environment": _read_environment(),
            "db_row_counts": db_row_counts,
            "fixture_params": {
                "tabs": [t.strip() for t in args.tabs.split(",") if t.strip()],
                "cycles": args.cycles,
                "period_s": args.period,
                "warmup_s": args.warmup,
                "tab_settle_s": args.tab_settle,
                "idle_window_s": args.idle_duration,
                "load_window_s": args.load_duration,
                "health_probe_hz": args.probe_hz,
                "run_id": args.run_id,
            },
            "idle": idle_summary,
            "load": load_summary,
            "workload": workload_payload,
            "verify_delivery": {
                "returncode": verify_proc.returncode,
                "stdout": verify_proc.stdout,
                "stderr": verify_proc.stderr,
                "hmr_checks": hmr_checks,
            },
            "sql_explain": sql_explain,
        }
        encoded = json.dumps(result, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(encoded, encoding="utf-8")
        else:
            sys.stdout.write(encoded)
        return 0
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Guest-side RC performance harness driver.")
    sub = parser.add_subparsers(dest="command", required=True)

    setup_p = sub.add_parser("setup", help="Prepare synthetic remote fixture and 3 Show pages.")
    setup_p.add_argument("--public-host", default=DEFAULT_PUBLIC_HOST)
    setup_p.add_argument("--port", type=int, default=DEFAULT_UI_PORT)

    meas_p = sub.add_parser("measure", help="Run idle + 60 s load window and emit raw JSON.")
    meas_p.add_argument("--run-id", default="rcperf")
    meas_p.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    meas_p.add_argument("--tabs", default=DEFAULT_TABS)
    meas_p.add_argument("--cycles", type=int, default=DEFAULT_CYCLES)
    meas_p.add_argument("--period", type=float, default=DEFAULT_PERIOD)
    meas_p.add_argument("--idle-duration", type=float, default=DEFAULT_IDLE_DURATION)
    meas_p.add_argument("--load-duration", type=float, default=DEFAULT_LOAD_DURATION)
    meas_p.add_argument("--warmup", type=float, default=DEFAULT_WARMUP)
    meas_p.add_argument("--tab-settle", type=float, default=DEFAULT_TAB_SETTLE)
    meas_p.add_argument("--probe-hz", type=float, default=DEFAULT_PROBE_HZ)
    meas_p.add_argument("--probe-out", default=str(DEFAULT_PROBE_OUT))
    meas_p.add_argument("--out", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "setup":
            return _cmd_setup(args)
        if args.command == "measure":
            return _cmd_measure(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
