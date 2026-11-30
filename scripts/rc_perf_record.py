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
import signal
import sys
import textwrap
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import incus_regression as reg  # noqa: E402
from scripts.rc_perf_harness.guest_runner import GROWING_TABLES  # noqa: E402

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


def parse_verify_delivery_output(
    stdout: str,
    returncode: int,
    hmr_checks: Sequence[dict] | None = None,
) -> dict[str, object]:
    """Parse frozen verify_delivery.py stdout and supplemental HMR checks."""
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
    for item in hmr_checks or []:
        if not isinstance(item, dict):
            continue
        ok = bool(item.get("ok"))
        msg = str(item.get("message") or "").strip()
        checks.append({"ok": ok, "message": msg})
        if not ok:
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


def _build_window_section(raw_window: dict, *, require_sql_activity: bool = False) -> dict[str, object]:
    ui_tel = raw_window.get("ui_telemetry") if isinstance(raw_window.get("ui_telemetry"), dict) else {}
    ctrl_tel = (
        raw_window.get("controller_telemetry")
        if isinstance(raw_window.get("controller_telemetry"), dict)
        else {}
    )
    ui_hook_errors = ui_tel.get("hook_errors") if isinstance(ui_tel.get("hook_errors"), dict) else {}
    ctrl_hook_errors = ctrl_tel.get("hook_errors") if isinstance(ctrl_tel.get("hook_errors"), dict) else {}
    ui_present = bool(ui_tel.get("present")) and not ui_hook_errors
    ctrl_present = bool(ctrl_tel.get("present")) and not ctrl_hook_errors

    reasons: list[str] = []
    if not ui_present:
        if ui_hook_errors:
            reasons.append("ui_hook_error")
        elif ui_tel.get("coverage_error"):
            reasons.append(f"ui_{ui_tel['coverage_error']}")
        else:
            reasons.append("ui_missing")
    if not ctrl_present:
        if ctrl_hook_errors:
            reasons.append("controller_hook_error")
        elif ctrl_tel.get("coverage_error"):
            reasons.append(f"controller_{ctrl_tel['coverage_error']}")
        else:
            reasons.append("controller_missing")

    ui_sql_count = _opt_int(ui_tel, "sql_count", ui_present)
    ctrl_sql_count = _opt_int(ctrl_tel, "sql_count", ctrl_present)
    total_sql_count = _sum_opt_ints(ui_sql_count, ctrl_sql_count)
    if require_sql_activity and ui_present and ctrl_present and (total_sql_count or 0) == 0:
        reasons.append("zero_sql_under_load")

    complete = ui_present and ctrl_present and not reasons

    health = raw_window.get("health") if isinstance(raw_window.get("health"), dict) else {}

    ui_opens = _opt_float(ui_tel, "opens_per_s", ui_present)
    ctrl_opens = _opt_float(ctrl_tel, "opens_per_s", ctrl_present)
    ui_opens_total = _opt_int(ui_tel, "opens_total", ui_present)
    ctrl_opens_total = _opt_int(ctrl_tel, "opens_total", ctrl_present)
    ui_bi = _opt_float(ui_tel, "begin_immediate_per_s", ui_present)
    ctrl_bi = _opt_float(ctrl_tel, "begin_immediate_per_s", ctrl_present)
    ui_bi_total = _opt_int(ui_tel, "begin_immediate_total", ui_present)
    ctrl_bi_total = _opt_int(ctrl_tel, "begin_immediate_total", ctrl_present)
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
            "reasons": reasons,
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
            "total_per_s": _sum_opt_floats(ui_opens, ctrl_opens) if complete else None,
            "opens_total": _sum_opt_ints(ui_opens_total, ctrl_opens_total) if complete else None,
            "ui_per_s": ui_opens,
            "ui_opens_total": ui_opens_total,
            "controller_per_s": ctrl_opens,
            "controller_opens_total": ctrl_opens_total,
            "ui_by_kind": (ui_tel.get("opens_by_kind") or {}) if ui_present else {},
        },
        "sqlite": {
            "begin_immediate_per_s": _sum_opt_floats(ui_bi, ctrl_bi) if complete else None,
            "begin_immediate_total": _sum_opt_ints(ui_bi_total, ctrl_bi_total) if complete else None,
            "ui_begin_immediate_per_s": ui_bi,
            "controller_begin_immediate_per_s": ctrl_bi,
            "mobile_begin_immediate": _opt_int(ui_tel, "mobile_begin_immediate", ui_present),
            "uncached_engines_per_s": _sum_opt_floats(ui_uncached, ctrl_uncached) if complete else None,
            "sql_count": total_sql_count if complete else None,
            "ui_sql_count": ui_sql_count,
            "controller_sql_count": ctrl_sql_count,
            "sql_total_ms": (
                _sum_opt_floats(
                    _opt_float(ui_tel, "sql_total_ms", ui_present),
                    _opt_float(ctrl_tel, "sql_total_ms", ctrl_present),
                    decimals=2,
                )
                if complete
                else None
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

    idle_sec = _build_window_section(idle_raw, require_sql_activity=False)
    load_sec = _build_window_section(load_raw, require_sql_activity=True)
    load_tel_complete = bool(load_sec["telemetry_present"]["complete"])  # type: ignore[index]

    ui_load_sql = _sql_map_from_tel(load_raw.get("ui_telemetry"))
    ctrl_load_sql = _sql_map_from_tel(load_raw.get("controller_telemetry"))
    slowest_sql, top_sql = (
        extract_slowest_sql(ui_load_sql, ctrl_load_sql) if load_tel_complete else (None, [])
    )

    delivery = parse_verify_delivery_output(
        str(verify_raw.get("stdout") or ""),
        int(verify_raw.get("returncode", 1)),
        hmr_checks=verify_raw.get("hmr_checks") if isinstance(verify_raw.get("hmr_checks"), list) else None,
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

    explained_count = int(explain_raw.get("explained_query_count", 0) or 0)
    unexplained_count = int(explain_raw.get("unexplained_query_count", 0) or 0)
    observed_full_scan_count = int(explain_raw.get("full_scan_count", 0) or 0)
    if not load_tel_complete:
        plan_status = "unavailable"
        full_scan_count: int | None = None
    elif unexplained_count > 0:
        plan_status = "unavailable" if explained_count == 0 else "partial"
        full_scan_count = None
    else:
        plan_status = "complete"
        full_scan_count = observed_full_scan_count

    load_health = load_sec["health"]
    health_ok = int(load_health["n"])  # type: ignore[index]
    health_errors = int(load_health["errors"])  # type: ignore[index]
    health_total = health_ok + health_errors
    health_degraded = health_errors > 0 and (health_ok == 0 or (health_errors / max(1, health_total)) >= 0.05)
    published_health_p95 = None if health_degraded else load_health["p95_ms"]  # type: ignore[index]

    cycles = int(fixture_raw.get("cycles", DEFAULT_CYCLES) or DEFAULT_CYCLES)
    period_s = float(fixture_raw.get("period_s", DEFAULT_PERIOD) or DEFAULT_PERIOD)
    tabs = list(fixture_raw.get("tabs") or DEFAULT_TABS.split(","))
    load_window_s = float(fixture_raw.get("load_window_s", DEFAULT_LOAD_DURATION) or DEFAULT_LOAD_DURATION)
    idle_window_s = float(fixture_raw.get("idle_window_s", DEFAULT_IDLE_DURATION) or DEFAULT_IDLE_DURATION)

    source_sha = str(guest_raw.get("source_sha") or guest_raw.get("metadata_commit") or "unknown")
    timestamp = recorded_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    metrics: dict[str, object] = {
        "ui_cpu_pct_of_1_core": load_sec["ui_cpu_pct_of_1_core"],
        "health_p95_ms": published_health_p95,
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
            "plan_status": plan_status,
            "explained_query_count": explained_count,
            "unexplained_query_count": unexplained_count,
            "full_scan_count": full_scan_count,
            "observed_full_scan_count": observed_full_scan_count if load_tel_complete else None,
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


def _incomplete_telemetry_details(record: dict) -> list[str]:
    details: list[str] = []
    for window in ("idle", "load"):
        sec = record.get(window)
        if not isinstance(sec, dict):
            continue
        tp = sec.get("telemetry_present")
        if not isinstance(tp, dict):
            continue
        reasons = tp.get("reasons")
        if isinstance(reasons, list) and reasons:
            for reason in reasons:
                details.append(f"{window}.{reason}")
            continue
        for role in ("ui", "controller"):
            if tp.get(role) is False:
                details.append(f"{window}.{role}")
    return details


def _record_quality_warnings(record: dict, fallback_label: str) -> list[str]:
    warnings: list[str] = []
    label = str(record.get("rc_tag") or fallback_label)
    missing = _incomplete_telemetry_details(record)
    if missing:
        warnings.append(
            f"Probe telemetry incomplete for {label} ({', '.join(missing)}); affected metrics shown as n/a."
        )
    sql_sec = record.get("sql")
    if isinstance(sql_sec, dict):
        unexplained = int(sql_sec.get("unexplained_query_count", 0) or 0)
        explained = int(sql_sec.get("explained_query_count", 0) or 0)
        if unexplained > 0:
            status = str(sql_sec.get("plan_status") or ("unavailable" if explained == 0 else "partial"))
            warnings.append(
                f"EXPLAIN QUERY PLAN {status} for {label} "
                f"({explained} explained, {unexplained} unexplained); full-scan count shown as n/a."
            )
    load_sec = record.get("load")
    if isinstance(load_sec, dict):
        health = load_sec.get("health")
        if isinstance(health, dict):
            h_err = int(health.get("errors", 0) or 0)
            h_ok = int(health.get("n", 0) or 0)
            if h_err > 0:
                h_tot = h_ok + h_err
                degraded = h_ok == 0 or (h_err / max(1, h_tot)) >= 0.05
                suffix = "p95 shown as n/a" if degraded else "p95 excludes failed probes"
                warnings.append(f"Local /health probe failures for {label}: {h_err}/{h_tot} failed ({suffix}).")
    return warnings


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
    warnings.extend(_record_quality_warnings(current, "this RC"))
    if previous is not None:
        warnings.extend(_record_quality_warnings(previous, "previous RC"))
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
        cur_idle_win = cur_fix.get("idle_window_s")
        prev_idle_win = prev_fix.get("idle_window_s")
        if cur_idle_win is not None and prev_idle_win is not None and cur_idle_win != prev_idle_win:
            warnings.append(
                f"Idle window differs ({current.get('rc_tag', 'this RC')}: {cur_idle_win}s vs "
                f"{previous.get('rc_tag', 'previous RC')}: {prev_idle_win}s)."
            )
        cur_tabs = cur_fix.get("tabs")
        prev_tabs = prev_fix.get("tabs")
        if isinstance(cur_tabs, list) and isinstance(prev_tabs, list) and len(cur_tabs) != len(prev_tabs):
            warnings.append(
                f"Simulated tab count differs ({current.get('rc_tag', 'this RC')}: {len(cur_tabs)} tabs vs "
                f"{previous.get('rc_tag', 'previous RC')}: {len(prev_tabs)} tabs)."
            )
        cur_env = current.get("environment") if isinstance(current.get("environment"), dict) else {}
        prev_env = previous.get("environment") if isinstance(previous.get("environment"), dict) else {}
        cur_vcpus, prev_vcpus = cur_env.get("vcpus"), prev_env.get("vcpus")
        cur_mem, prev_mem = cur_env.get("mem_mib"), prev_env.get("mem_mib")
        env_diffs: list[str] = []
        if cur_vcpus is not None and prev_vcpus is not None and cur_vcpus != prev_vcpus:
            env_diffs.append(f"vCPUs {cur_vcpus} vs {prev_vcpus}")
        if cur_mem is not None and prev_mem is not None and cur_mem != prev_mem:
            env_diffs.append(f"mem {cur_mem} MiB vs {prev_mem} MiB")
        if env_diffs:
            warnings.append(f"Guest environment differs ({', '.join(env_diffs)}).")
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

    health_sec = (current.get("load") or {}).get("health") if isinstance(current.get("load"), dict) else {}
    health_err = int(health_sec.get("errors", 0) or 0) if isinstance(health_sec, dict) else 0
    health_ok = int(health_sec.get("n", 0) or 0) if isinstance(health_sec, dict) else 0
    health_note = f"; /health errors: `{health_err}/{health_ok + health_err}`" if health_err > 0 else ""

    lines = [
        f"RC perf record — {desc}; delivery check: `{delivery_status}`{health_note}.",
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
):
    return runner.run(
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


@contextmanager
def _signals_to_system_exit():
    """Convert SIGTERM/SIGHUP into SystemExit so finally cleanup runs on termination."""
    watched = [s for s in (signal.SIGTERM, getattr(signal, "SIGHUP", None)) if s is not None]
    prev_handlers: dict[int, object] = {}

    def _raise_on_signal(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    for sig in watched:
        prev_handlers[int(sig)] = signal.getsignal(sig)
        signal.signal(sig, _raise_on_signal)
    try:
        yield watched
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]


def _cmd_record(args: argparse.Namespace) -> int:
    if args.target != reg.WORKTREE_TARGET:
        raise reg.RegressionError(
            f"Refusing --target {args.target}: RC perf recording writes synthetic fixtures and restarts "
            "the service; use an isolated --target worktree environment."
        )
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
    with _signals_to_system_exit() as watched_sigs:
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
                if existing_hold is None:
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
                # Ignore termination signals during cleanup so drop-in removal and hold release complete.
                for sig in watched_sigs:
                    signal.signal(sig, signal.SIG_IGN)
                needs_probe_cleanup = probe_installed and not args.keep_probe
                dropin_clean = not needs_probe_cleanup
                try:
                    if needs_probe_cleanup:
                        try:
                            res_rm = _incus_exec(
                                runner,
                                args.remote,
                                target,
                                ["rm", "-f", SYSTEMD_DROPIN_PATH],
                                check=False,
                                timeout=30.0,
                            )
                            if res_rm.returncode != 0:
                                print(
                                    f"WARNING: Failed to remove probe drop-in {SYSTEMD_DROPIN_PATH} on "
                                    f"{target.project}/{target.instance} (exit {res_rm.returncode}); "
                                    "retaining temporary hold so the instrumented service is not reused silently.",
                                    file=sys.stderr,
                                )
                            res_reload = _incus_exec(
                                runner,
                                args.remote,
                                target,
                                ["systemctl", "daemon-reload"],
                                check=False,
                                timeout=30.0,
                            )
                            if res_reload.returncode != 0:
                                print(
                                    f"WARNING: systemctl daemon-reload failed during cleanup on "
                                    f"{target.project}/{target.instance} (exit {res_reload.returncode}).",
                                    file=sys.stderr,
                                )
                            res_restart = _incus_exec(
                                runner,
                                args.remote,
                                target,
                                ["systemctl", "restart", reg.SERVICE_NAME],
                                check=False,
                                timeout=90.0,
                            )
                            if res_restart.returncode != 0:
                                print(
                                    f"WARNING: Failed to restart {reg.SERVICE_NAME} during cleanup on "
                                    f"{target.project}/{target.instance} (exit {res_restart.returncode}).",
                                    file=sys.stderr,
                                )
                            elif not args.dry_run:
                                try:
                                    _wait_guest_health(runner, args.remote, target, int(args.ui_port))
                                except Exception as exc:
                                    print(
                                        f"WARNING: {reg.SERVICE_NAME} did not pass /health after cleanup on "
                                        f"{target.project}/{target.instance}: {exc}",
                                        file=sys.stderr,
                                    )
                            dropin_clean = (
                                res_rm.returncode == 0
                                and res_reload.returncode == 0
                                and res_restart.returncode == 0
                            )
                        except (reg.RegressionError, OSError) as exc:
                            dropin_clean = False
                            print(
                                f"WARNING: Cleanup failed on {target.project}/{target.instance}: {exc}; "
                                "retaining temporary hold so the instrumented service is not reused silently.",
                                file=sys.stderr,
                            )
                finally:
                    if established_temp_hold:
                        if not dropin_clean:
                            print(
                                f"WARNING: Temporary hold left in place on {target.project}/{target.instance} "
                                f"because probe drop-in {SYSTEMD_DROPIN_PATH} cleanup did not complete.",
                                file=sys.stderr,
                            )
                        else:
                            try:
                                res_rel = _set_instance_hold_values(
                                    runner, args.remote, target, ("", "", ""), check=False
                                )
                                if res_rel.returncode != 0:
                                    print(
                                        f"WARNING: Failed to release temporary hold on "
                                        f"{target.project}/{target.instance} (exit {res_rel.returncode}); "
                                        "release manually with scripts/incus_regression.py release.",
                                        file=sys.stderr,
                                    )
                            except (reg.RegressionError, OSError) as exc:
                                print(
                                    f"WARNING: Failed to release temporary hold on "
                                    f"{target.project}/{target.instance}: {exc}; "
                                    "release manually with scripts/incus_regression.py release.",
                                    file=sys.stderr,
                                )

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
    rec_p.add_argument(
        "--target",
        default=reg.WORKTREE_TARGET,
        help="Target type (only 'worktree' is allowed; 'master' is refused).",
    )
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
