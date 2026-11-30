"""Hermetic unit tests for scripts/rc_perf_record.py and scripts/rc_perf_harness/.

Contract protected:
- Frozen v3 harness files (workload.py, viewers.py, verify_delivery.py) retain
  exact SHA-256 digests so cross-RC comparisons run identical workloads.
- Guest boundary (guest_runner + sitecustomize): /proc/<pid>/stat parsing,
  percentiles, 1 Hz telemetry window slicing by execution timestamp, complete
  untruncated normalized SQL identity, real SQLite EXPLAIN QUERY PLAN
  classification (including table aliases), supplemental HMR delivery checks,
  and synthetic remote_access fixture detection (including custom --public-host).
- Missing UI or controller probe telemetry stays distinct from zero activity
  (rendered as n/a with an explicit warning rather than 0.00 /s).
- Host record orchestration enforces port 5123 (frozen viewers.py), takes
  target_update_lock, establishes and releases temporary holds on unheld
  worktree targets, and preserves caller-owned holds.
- Comparison flags rows exceeding both relative (+25%) and absolute thresholds
  (or +1 growing-table full scan), warns on window/tick mismatches, renders a
  concise markdown hand-over table, and never exits non-zero because of a worse
  metric.
"""

from __future__ import annotations

import hashlib
import json
import signal
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import incus_regression as reg
from scripts import rc_perf_record as perf
from scripts.rc_perf_harness import guest_runner
from scripts.rc_perf_harness import sitecustomize as probe_mod


def _qid(stmt: str) -> str:
    return hashlib.sha256(stmt.encode("utf-8")).hexdigest()[:16]


def _sample_guest_raw(
    *,
    sha: str = "a365e2dca111222333",
    ui_cpu_pct: float = 11.4,
    health_p95: float = 4.2,
    opens_idle: float = 1.6,
    opens_load: float = 14.2,
    bi_idle: float = 0.67,
    bi_load: float = 2.30,
    slow_sql_ms: float = 16.5,
    slow_sql_stmt: str = "SELECT * FROM agent_runs ORDER BY created_at DESC LIMIT ?",
    full_scan_count: int = 2,
    load_window_s: float = 60.0,
    cycles: int = 30,
    period_s: float = 2.0,
    delivery_ok: bool = True,
    hmr_checks: list[dict[str, object]] | None = None,
    idle_ui_present: bool = True,
    idle_ctrl_present: bool = True,
    load_ui_present: bool = True,
    load_ctrl_present: bool = True,
    load_ui_sql_count: int = 420,
    load_ctrl_sql_count: int = 90,
    tabs: list[str] | None = None,
    idle_window_s: float = 60.0,
    vcpus: int = 4,
    mem_mib: int = 3072,
) -> dict:
    verify_stdout = (
        "ok   published 30 show events + 30 bus events, 0 failures\n"
        "ok   fixed schedule held: max lateness 0.042s, max CLI wall 185ms, period 2.0s\n"
        if delivery_ok
        else "FAIL published 30 show events + 30 bus events, 0 failures\n"
    )
    default_hmr = (
        [{"ok": True, "message": "hmr source edits=6 expected=6"}]
        if hmr_checks is None
        else hmr_checks
    )
    return {
        "source_sha": sha,
        "source_sha_end": sha,
        "metadata_commit": sha,
        "environment": {"vcpus": vcpus, "mem_mib": mem_mib, "kernel": "Linux 6.8.0", "loadavg": ["0.3", "0.2", "0.1"]},
        "db_row_counts": {"agent_sessions": 450, "messages": 12000, "agent_runs": 5000},
        "fixture_params": {
            "tabs": ["owner_a1:0", "owner_a1:1", "owner_a2:2"] if tabs is None else tabs,
            "cycles": cycles,
            "period_s": period_s,
            "warmup_s": 30.0,
            "tab_settle_s": 15.0,
            "idle_window_s": idle_window_s,
            "load_window_s": load_window_s,
            "health_probe_hz": 2.0,
            "run_id": "rcperf",
        },
        "idle": {
            "wall_s": idle_window_s,
            "ui_pid": 1234,
            "ui_pid_same_at_end": True,
            "ui_cpu_seconds": 0.9,
            "ui_cpu_pct_of_1_core": 1.5,
            "other_cpu_seconds": {"controller": 0.4},
            "health": {"probe_hz": 2.0, "n": 120, "errors": 0, "p50_ms": 1.4, "p95_ms": 2.5, "max_ms": 5.1},
            "ui_telemetry": {
                "present": idle_ui_present,
                "wall_s": idle_window_s,
                "opens_total": int(round(opens_idle * idle_window_s)) if idle_ui_present else None,
                "opens_per_s": opens_idle if idle_ui_present else None,
                "config_json_opens": 0 if idle_ui_present else None,
                "config_json_opens_per_s": 0.0 if idle_ui_present else None,
                "v2config_loads": 20 if idle_ui_present else None,
                "v2config_loads_per_s": 0.333 if idle_ui_present else None,
                "config_json_parses": 0 if idle_ui_present else None,
                "config_json_parses_per_s": 0.0 if idle_ui_present else None,
                "uncached_engines_per_s": 0.0 if idle_ui_present else None,
                "sql_count": 120 if idle_ui_present else None,
                "sql_total_ms": 42.0 if idle_ui_present else None,
                "begin_immediate_total": int(round(bi_idle * idle_window_s)) if idle_ui_present else None,
                "begin_immediate_per_s": bi_idle if idle_ui_present else None,
                "mobile_begin_immediate": 0 if idle_ui_present else None,
                "opens_by_kind": {"other": 96} if idle_ui_present else {},
                "sql_by_id": {},
            },
            "controller_telemetry": {
                "present": idle_ctrl_present,
                "wall_s": idle_window_s,
                "opens_total": 0 if idle_ctrl_present else None,
                "opens_per_s": 0.0 if idle_ctrl_present else None,
                "begin_immediate_total": 0 if idle_ctrl_present else None,
                "begin_immediate_per_s": 0.0 if idle_ctrl_present else None,
                "uncached_engines_per_s": 0.0 if idle_ctrl_present else None,
                "sql_count": 20 if idle_ctrl_present else None,
                "sql_total_ms": 5.0 if idle_ctrl_present else None,
                "sql_by_id": {},
            },
        },
        "load": {
            "wall_s": load_window_s,
            "ui_pid": 1234,
            "ui_pid_same_at_end": True,
            "ui_cpu_seconds": round(ui_cpu_pct / 100.0 * load_window_s, 3),
            "ui_cpu_pct_of_1_core": ui_cpu_pct,
            "other_cpu_seconds": {"controller": 1.2},
            "health": {"probe_hz": 2.0, "n": 120, "errors": 0, "p50_ms": 2.1, "p95_ms": health_p95, "max_ms": 9.3},
            "ui_telemetry": {
                "present": load_ui_present,
                "wall_s": load_window_s,
                "opens_total": int(round(opens_load * 0.8 * load_window_s)) if load_ui_present else None,
                "opens_per_s": round(opens_load * 0.8, 3) if load_ui_present else None,
                "config_json_opens": 0 if load_ui_present else None,
                "config_json_opens_per_s": 0.0 if load_ui_present else None,
                "v2config_loads": 180 if load_ui_present else None,
                "v2config_loads_per_s": 3.0 if load_ui_present else None,
                "config_json_parses": 0 if load_ui_present else None,
                "config_json_parses_per_s": 0.0 if load_ui_present else None,
                "uncached_engines_per_s": 0.1 if load_ui_present else None,
                "sql_count": load_ui_sql_count if load_ui_present else None,
                "sql_total_ms": 210.5 if load_ui_present else None,
                "begin_immediate_total": int(round(bi_load * 0.7 * load_window_s)) if load_ui_present else None,
                "begin_immediate_per_s": round(bi_load * 0.7, 3) if load_ui_present else None,
                "mobile_begin_immediate": 0 if load_ui_present else None,
                "opens_by_kind": {"sqlite:vibe.sqlite": 30, "other": 650} if load_ui_present else {},
                "sql_by_id": (
                    {
                        _qid(slow_sql_stmt): {
                            "query_id": _qid(slow_sql_stmt),
                            "statement": slow_sql_stmt,
                            "count": 12,
                            "total_ms": round(slow_sql_ms * 4, 2),
                            "max_ms": slow_sql_ms,
                        },
                        _qid("SELECT id FROM agent_sessions WHERE id = ?"): {
                            "query_id": _qid("SELECT id FROM agent_sessions WHERE id = ?"),
                            "statement": "SELECT id FROM agent_sessions WHERE id = ?",
                            "count": 90,
                            "total_ms": 18.0,
                            "max_ms": 0.6,
                        },
                    }
                    if load_ui_present
                    else {}
                ),
            },
            "controller_telemetry": {
                "present": load_ctrl_present,
                "wall_s": load_window_s,
                "opens_total": int(round(opens_load * 0.2 * load_window_s)) if load_ctrl_present else None,
                "opens_per_s": round(opens_load * 0.2, 3) if load_ctrl_present else None,
                "begin_immediate_total": int(round(bi_load * 0.3 * load_window_s)) if load_ctrl_present else None,
                "begin_immediate_per_s": round(bi_load * 0.3, 3) if load_ctrl_present else None,
                "uncached_engines_per_s": 0.0 if load_ctrl_present else None,
                "sql_count": load_ctrl_sql_count if load_ctrl_present else None,
                "sql_total_ms": 40.0 if load_ctrl_present else None,
                "sql_by_id": (
                    {
                        _qid("INSERT INTO agent_events (session_id, kind) VALUES (?, ?)"): {
                            "query_id": _qid("INSERT INTO agent_events (session_id, kind) VALUES (?, ?)"),
                            "statement": "INSERT INTO agent_events (session_id, kind) VALUES (?, ?)",
                            "count": 30,
                            "total_ms": 25.0,
                            "max_ms": 2.4,
                        }
                    }
                    if load_ctrl_present
                    else {}
                ),
            },
        },
        "workload": {
            "run_id": "rcperf",
            "cycles": cycles,
            "period": period_s,
            "wall_s": 58.6,
            "show_ok": cycles if delivery_ok else cycles - 1,
            "show_fail": 0 if delivery_ok else 1,
            "bus_ok": cycles,
            "bus_fail": 0,
            "hmr_edits": cycles // 5,
            "max_late_s": 0.042,
            "max_cli_ms": 185,
        },
        "verify_delivery": {
            "returncode": 0 if delivery_ok else 1,
            "stdout": verify_stdout,
            "stderr": "",
            "hmr_checks": default_hmr,
        },
        "sql_explain": {
            "growing_tables": list(perf.GROWING_TABLES),
            "explained_query_count": 14,
            "unexplained_query_count": 0,
            "full_scan_count": full_scan_count,
            "scan_query_count": full_scan_count,
            "temp_btree_query_count": 1 if full_scan_count else 0,
            "full_scan_queries": [],
        },
    }


def test_frozen_v3_harness_hashes_match() -> None:
    hashes = perf.verify_frozen_harness()
    assert hashes == perf.FROZEN_HARNESS_SHA256


def test_guest_parse_proc_stat_handles_spaces_and_parens_in_comm() -> None:
    after_comm = ["S"] + ["0"] * 10 + ["150", "50"] + ["0"] * 6 + ["2500"] + ["0"] * 5
    stat_line = f"4242 (python3 (ui) worker) {' '.join(after_comm)}"
    cpu_s, start_s = guest_runner._parse_proc_stat(stat_line, clk_tck=100)
    assert cpu_s == pytest.approx(2.0)
    assert start_s == pytest.approx(25.0)
    assert guest_runner._parse_proc_stat("4242 malformed", clk_tck=100) == (None, None)


def test_guest_percentile_calculation() -> None:
    assert guest_runner._percentile([], 0.95) is None
    assert guest_runner._percentile([5.0], 0.95) == 5.0
    samples = [float(i) for i in range(1, 22)]
    assert guest_runner._percentile(samples, 0.50) == 11.0
    assert guest_runner._percentile(samples, 0.95) == 20.0


def test_probe_normalization_preserves_full_query_identity_past_220_chars() -> None:
    long_cols = ", ".join(f"agent_sessions.col_{i:02d}" for i in range(25))
    q_indexed = f"SELECT {long_cols} FROM agent_sessions WHERE agent_sessions.id = 'ses_1'"
    q_scan = f"SELECT {long_cols} FROM agent_sessions ORDER BY agent_sessions.updated_at DESC LIMIT 50"
    assert len(q_indexed) > 260
    assert q_indexed[:220] == q_scan[:220]

    norm_a = probe_mod._normalize_sql(q_indexed)
    norm_b = probe_mod._normalize_sql(q_scan)
    assert norm_a != norm_b
    assert probe_mod._query_id(norm_a) != probe_mod._query_id(norm_b)


def test_guest_summarize_telemetry_slices_sql_by_execution_time_and_separates_counters() -> None:
    q_startup = "SELECT * FROM migrations_startup"
    q_pre_boundary = "SELECT * FROM agent_runs WHERE status = 'pre_boundary'"
    q_post_boundary = "SELECT * FROM agent_runs WHERE status = 'post_boundary'"
    q_in_window = "SELECT * FROM agent_runs ORDER BY created_at DESC"
    q_fast = "SELECT id FROM messages WHERE session_id = '?'"
    id_startup = _qid(q_startup)
    id_pre = _qid(q_pre_boundary)
    id_post = _qid(q_post_boundary)
    id_in = _qid(q_in_window)
    id_fast = _qid(q_fast)

    # id_pre ran at t=99.9 (before t_start=100.0) but was dumped at t=100.4;
    # id_post ran at t=160.2 (after t_end=160.0) and was dumped at t=160.8.
    records = [
        {
            "t": 99.4,
            "opens_total": 100,
            "config_json_opens": 5,
            "v2config_loads": 20,
            "config_json_parses": 3,
            "uncached_engines": 2,
            "sql_count": 50,
            "sql_total_ms": 900.0,
            "sql_begin_immediate": 4,
            "mobile_begin_immediate": 1,
            "new_queries": {id_startup: q_startup},
            "sql_events": [[99.1, id_startup, 800.0]],
        },
        {
            "t": 100.0,
            "opens_total": 110,
            "config_json_opens": 6,
            "v2config_loads": 25,
            "config_json_parses": 3,
            "uncached_engines": 2,
            "sql_count": 60,
            "sql_total_ms": 910.0,
            "sql_begin_immediate": 5,
            "mobile_begin_immediate": 1,
            "new_queries": {id_in: q_in_window},
            "sql_events": [],
        },
        {
            "t": 100.4,
            "opens_total": 114,
            "config_json_opens": 6,
            "v2config_loads": 28,
            "config_json_parses": 3,
            "uncached_engines": 2,
            "sql_count": 62,
            "sql_total_ms": 1410.0,
            "sql_begin_immediate": 6,
            "mobile_begin_immediate": 1,
            "new_queries": {id_pre: q_pre_boundary},
            "sql_events": [
                [99.9, id_pre, 500.0],
                [100.2, id_in, 19.5],
            ],
        },
        {
            "t": 160.0,
            "opens_total": 710,
            "config_json_opens": 12,
            "v2config_loads": 205,
            "config_json_parses": 5,
            "uncached_engines": 8,
            "sql_count": 360,
            "sql_total_ms": 1610.0,
            "sql_begin_immediate": 65,
            "mobile_begin_immediate": 31,
            "opens_by_kind": {"config.json": 12, "other": 698},
            "new_queries": {id_fast: q_fast},
            "sql_events": [
                [159.8, id_in, 14.0],
                [159.9, id_fast, 1.2],
            ],
        },
        {
            "t": 160.8,
            "opens_total": 715,
            "config_json_opens": 12,
            "v2config_loads": 208,
            "config_json_parses": 5,
            "uncached_engines": 8,
            "sql_count": 362,
            "sql_total_ms": 2210.0,
            "sql_begin_immediate": 65,
            "mobile_begin_immediate": 31,
            "sql_events": [
                [160.2, id_post, 600.0],
            ],
        },
    ]

    summary = guest_runner._summarize_role_telemetry(records, 100.0, 160.0)
    assert summary["present"] is True
    assert summary["v2config_loads"] == 183
    assert summary["config_json_opens"] == 6
    assert summary["config_json_parses"] == 2
    assert summary["begin_immediate_total"] == 90

    sql_map = summary["sql_by_id"]
    assert id_startup not in sql_map
    assert id_pre not in sql_map
    assert id_post not in sql_map
    assert sql_map[id_in] == {
        "query_id": id_in,
        "statement": q_in_window,
        "count": 2,
        "total_ms": 33.5,
        "max_ms": 19.5,
    }
    assert sql_map[id_fast]["max_ms"] == 1.2


def test_guest_explain_window_queries_real_sqlite_including_aliases_and_filtering(tmp_path: Path) -> None:
    db_path = tmp_path / "fixture.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE agent_runs (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX ix_agent_runs_session_created ON agent_runs (session_id, created_at);
            CREATE TABLE vault_audit (
                id TEXT PRIMARY KEY,
                secret_name TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX ix_vault_audit_secret_ts ON vault_audit (secret_name, ts);
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE agent_sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    active_queries = [
        # 1. Indexed SEARCH with matching ORDER BY on growing table -> clean (NOT counted)
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM agent_runs WHERE session_id = '?' ORDER BY created_at DESC LIMIT ?",
            "raw_sql": "SELECT id FROM agent_runs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            "params": ["ses_1", 20],
        },
        # 2. Unindexed full SCAN + TEMP B-TREE on growing table -> counted
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?",
            "raw_sql": "SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?",
            "params": [50],
        },
        # 3. Indexed SEARCH but ORDER BY needs TEMP B-TREE on growing table -> counted
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM vault_audit WHERE secret_name = '?' ORDER BY ts DESC, id DESC LIMIT ?",
            "raw_sql": "SELECT id FROM vault_audit WHERE secret_name = ? ORDER BY ts DESC, id DESC LIMIT ?",
            "params": ["api_key", 20],
        },
        # 4. Aliased growing table (`messages AS m`) producing `SCAN m` + `USE TEMP B-TREE` -> counted
        {
            "role": "ui",
            "norm_sql": "SELECT m.id FROM messages AS m ORDER BY m.created_at DESC LIMIT ?",
            "raw_sql": "SELECT m.id FROM messages AS m ORDER BY m.created_at DESC LIMIT ?",
            "params": [25],
        },
        # 5. Implicit alias + comma join (`messages m, agent_sessions s`) -> resolves both aliases
        {
            "role": "ui",
            "norm_sql": "SELECT m.id FROM messages m, agent_sessions s WHERE s.id = m.session_id",
            "raw_sql": "SELECT m.id FROM messages m, agent_sessions s WHERE s.id = m.session_id",
            "params": None,
        },
        # 6. Full SCAN on small non-growing table -> ignored (NOT counted)
        {
            "role": "controller",
            "norm_sql": "SELECT key, value FROM state_meta",
            "raw_sql": "SELECT key, value FROM state_meta",
            "params": None,
        },
    ]
    # 7. Inactive warm-up-only scanning query (not in active_ids) -> excluded!
    inactive_query = {
        "role": "ui",
        "norm_sql": "SELECT * FROM messages",
        "raw_sql": "SELECT * FROM messages",
        "params": None,
    }

    probe_out = tmp_path / "probe_out"
    probe_out.mkdir()
    q_file = probe_out / "queries_ui_1.jsonl"
    active_ids: set[str] = set()
    with q_file.open("w", encoding="utf-8") as fh:
        for q in active_queries:
            qid = _qid(q["norm_sql"])
            active_ids.add(qid)
            fh.write(json.dumps({**q, "db_path": str(db_path), "query_id": qid}) + "\n")
        fh.write(
            json.dumps({**inactive_query, "db_path": str(db_path), "query_id": _qid(inactive_query["norm_sql"])})
            + "\n"
        )

    result = guest_runner._explain_window_queries(probe_out, active_ids)
    assert result["explained_query_count"] == 6
    assert result["unexplained_query_count"] == 0
    assert result["full_scan_count"] == 4
    flagged = {item["statement"]: item for item in result["full_scan_queries"]}
    assert inactive_query["norm_sql"] not in flagged
    assert "messages" in flagged["SELECT m.id FROM messages AS m ORDER BY m.created_at DESC LIMIT ?"]["tables"]
    assert flagged["SELECT m.id FROM messages AS m ORDER BY m.created_at DESC LIMIT ?"]["kinds"] == [
        "SCAN",
        "TEMP B-TREE",
    ]
    assert set(flagged["SELECT m.id FROM messages m, agent_sessions s WHERE s.id = m.session_id"]["tables"]) == {
        "messages",
        "agent_sessions",
    }


def test_guest_hmr_verification_catches_unopened_hmr_sockets() -> None:
    sent = [{"n": i, "page": f"p{i % 3}"} for i in range(30)]
    workload_ok = {"cycles": 30, "hmr_edits": 6, "sent": sent}
    viewers_broken = {
        "tabs": [
            {"page": "p0", "hmr_open": False, "hmr_frames": 0, "hmr_types": {}},
            {"page": "p1", "hmr_open": False, "hmr_frames": 0, "hmr_types": {}},
            {"page": "p2", "hmr_open": False, "hmr_frames": 0, "hmr_types": {}},
        ]
    }
    broken_checks = guest_runner._verify_hmr_participation(workload_ok, viewers_broken)
    # Even when frozen verify_delivery.py exits 0, failed HMR checks must fail delivery.
    parsed_broken = perf.parse_verify_delivery_output("ok   published 30 show events\n", 0, hmr_checks=broken_checks)
    assert parsed_broken["ok"] is False
    assert any("hmr websocket opened (False)" in msg for msg in parsed_broken["failed_checks"])

    viewers_ok = {
        "tabs": [
            {"page": "p0", "hmr_open": True, "hmr_frames": 3, "hmr_types": {"connected": 1, "update": 2}},
            {"page": "p1", "hmr_open": True, "hmr_frames": 3, "hmr_types": {"connected": 1, "update": 2}},
            {"page": "p2", "hmr_open": True, "hmr_frames": 3, "hmr_types": {"connected": 1, "full-reload": 2}},
        ]
    }
    ok_checks = guest_runner._verify_hmr_participation(workload_ok, viewers_ok)
    parsed_ok = perf.parse_verify_delivery_output("ok   published 30 show events\n", 0, hmr_checks=ok_checks)
    assert parsed_ok["ok"] is True
    assert parsed_ok["failed_count"] == 0


def test_guest_recognizes_custom_public_host_synthetic_fixture_and_protects_real_pairing() -> None:
    unconfigured = SimpleNamespace(enabled=False, instance_id="", client_id="", public_url="", issuer="", token_endpoint="")
    assert guest_runner._is_synthetic_remote_config(unconfigured) is True

    custom_host_synthetic = SimpleNamespace(
        enabled=True,
        instance_id=guest_runner.SYNTHETIC_INSTANCE_ID,
        client_id=guest_runner.SYNTHETIC_CLIENT_ID,
        public_url="https://perf.example.test",
        issuer=guest_runner.SYNTHETIC_ISSUER,
        token_endpoint=guest_runner.SYNTHETIC_TOKEN_ENDPOINT,
    )
    assert guest_runner._is_synthetic_remote_config(custom_host_synthetic) is True

    real_paired = SimpleNamespace(
        enabled=True,
        instance_id="inst_real_prod_123",
        client_id="vr_client_real",
        public_url="https://my-mac.avibe.bot",
        issuer="https://avibe.bot",
        token_endpoint="https://avibe.bot/oauth/token",
    )
    assert guest_runner._is_synthetic_remote_config(real_paired) is False

    real_issuer_collision = SimpleNamespace(
        enabled=True,
        instance_id=guest_runner.SYNTHETIC_INSTANCE_ID,
        client_id=guest_runner.SYNTHETIC_CLIENT_ID,
        public_url="https://my-mac.avibe.bot",
        issuer="https://avibe.bot",
        token_endpoint="https://avibe.bot/oauth/token",
    )
    assert guest_runner._is_synthetic_remote_config(real_issuer_collision) is False


def test_parse_verify_delivery_output() -> None:
    ok_res = perf.parse_verify_delivery_output(
        "ok   published 30 show events + 30 bus events, 0 failures\n"
        "ok   page ses1: no cross-page event\n",
        0,
    )
    assert ok_res["ok"] is True
    assert ok_res["passed_count"] == 2
    assert ok_res["failed_count"] == 0

    fail_res = perf.parse_verify_delivery_output(
        "ok   published 30 show events + 30 bus events, 0 failures\n"
        "FAIL page ses1: no cross-page event\n",
        1,
    )
    assert fail_res["ok"] is False
    assert fail_res["failed_count"] == 1
    assert fail_res["failed_checks"] == ["page ses1: no cross-page event"]


def test_missing_probe_telemetry_is_unavailable_not_zero() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(sha="111111111aaaa"),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(
            sha="222222222bbbb",
            idle_ui_present=False,
            load_ctrl_present=False,
        ),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )

    m = curr["metrics"]
    assert m["file_opens_per_s_idle"] is None
    assert m["sqlite_begin_immediate_per_s_idle"] is None
    assert m["file_opens_per_s_load"] is None
    assert m["sqlite_begin_immediate_per_s_load"] is None
    assert m["slowest_sql_ms"] is None
    assert m["full_scan_count"] is None
    assert m["ui_cpu_pct_of_1_core"] == 11.4
    assert m["health_p95_ms"] == 4.2

    md = perf.format_markdown_comparison(curr, prev)
    assert "| File opens/s (load) | n/a | 14.20 /s | n/a |" in md
    assert "| Growing-table full scans (SCAN / TEMP B-TREE) | n/a | 2 | n/a |" in md
    assert "Warning: Probe telemetry incomplete for gh-v3.5.0rc4 (idle.ui_missing, load.controller_missing)" in md


def test_empty_window_hook_errors_and_zero_sql_under_load_are_incomplete() -> None:
    # 1. Telemetry file has records, but none fall inside (200.0, 260.0] -> present=False (never 0.00 /s).
    stale_records = [
        {"t": 100.0, "opens_total": 50, "sql_count": 10, "sql_begin_immediate": 1, "mobile_begin_immediate": 0},
        {"t": 120.0, "opens_total": 60, "sql_count": 12, "sql_begin_immediate": 2, "mobile_begin_immediate": 0},
    ]
    empty_win = guest_runner._summarize_role_telemetry(stale_records, 200.0, 260.0)
    assert empty_win["present"] is False
    assert empty_win["opens_per_s"] is None
    assert empty_win["begin_immediate_per_s"] is None

    # 2. A hook installation failure recorded in telemetry marks the window incomplete.
    errored_records = [
        {"t": 100.0, "opens_total": 10, "sql_count": 0, "hook_errors": {"storage.db": "RuntimeError('boom')"}},
        {"t": 160.0, "opens_total": 20, "sql_count": 0, "hook_errors": {"storage.db": "RuntimeError('boom')"}},
    ]
    errored_win = guest_runner._summarize_role_telemetry(errored_records, 100.0, 160.0)
    assert errored_win["present"] is False
    assert errored_win["hook_errors"] == {"storage.db": "RuntimeError('boom')"}

    # 3. sql_count == 0 under load marks load telemetry incomplete even if present=True,
    #    and valid records include opens_total and sql_count beside the rates.
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    valid = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    assert valid["load"]["opens"]["opens_total"] == 852
    assert valid["load"]["sqlite"]["sql_count"] == 510
    assert valid["idle"]["opens"]["opens_total"] == 96
    assert valid["idle"]["sqlite"]["sql_count"] == 140

    zero_sql_load = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(load_ui_sql_count=0, load_ctrl_sql_count=0),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )
    assert zero_sql_load["load"]["telemetry_present"]["complete"] is False
    assert "zero_sql_under_load" in zero_sql_load["load"]["telemetry_present"]["reasons"]
    assert zero_sql_load["metrics"]["file_opens_per_s_load"] is None
    assert zero_sql_load["metrics"]["sqlite_begin_immediate_per_s_load"] is None
    assert zero_sql_load["metrics"]["slowest_sql_ms"] is None
    assert zero_sql_load["metrics"]["full_scan_count"] is None
    md = perf.format_markdown_comparison(zero_sql_load, valid)
    assert "load.zero_sql_under_load" in md


def test_comparison_thresholds_noise_floor_and_one_line_callout() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(
            sha="111111111aaaa",
            ui_cpu_pct=10.0,
            health_p95=4.0,
            opens_idle=0.4,
            opens_load=12.0,
            bi_idle=0.67,
            bi_load=2.0,
            slow_sql_ms=12.0,
            full_scan_count=1,
        ),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(
            sha="222222222bbbb",
            ui_cpu_pct=10.8,
            health_p95=7.5,
            opens_idle=0.8,
            opens_load=11.0,
            bi_idle=0.67,
            bi_load=2.1,
            slow_sql_ms=15.0,
            full_scan_count=2,
        ),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )

    cmp = perf.compare_records(curr, prev)
    assert [r.spec.key for r in cmp.worse_rows] == ["health_p95_ms", "full_scan_count"]
    assert cmp.warnings == ()

    md = perf.format_markdown_comparison(curr, prev)
    assert "| Metric | gh-v3.5.0rc4 (`222222222`) | gh-v3.5.0rc3 (`111111111`) | Change |" in md
    assert "| Local /health p95 | 7.50 ms | 4.00 ms | **+3.50 ms (+88%) (worse)** |" in md
    assert "| File opens/s (idle) | 0.80 /s | 0.40 /s | +0.40 /s (+100%) |" in md
    assert "| Growing-table full scans (SCAN / TEMP B-TREE) | 2 | 1 | **+1 (worse)** |" in md
    assert (
        "Clearly worse: Local /health p95 (4.00 ms -> 7.50 ms, +88%); "
        "Growing-table full scans (SCAN / TEMP B-TREE) (1 -> 2, +1)."
    ) in md


def test_comparison_handles_baseline_zero_and_window_mismatch() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc2",
        guest_raw=_sample_guest_raw(sha="aaa111111", bi_idle=0.0, load_window_s=120.0, cycles=60),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-28T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(sha="bbb222222", bi_idle=0.67, load_window_s=60.0, cycles=30),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )

    baseline_md = perf.format_markdown_comparison(curr, None)
    assert "Baseline record (no previous RC to compare)." in baseline_md
    assert "| UI CPU share (1 core) | 11.4% | — | baseline |" in baseline_md

    cmp = perf.compare_records(curr, prev)
    assert [r.spec.key for r in cmp.worse_rows] == ["sqlite_begin_immediate_per_s_idle"]
    assert len(cmp.warnings) == 1
    assert "60.0s / 30 ticks" in cmp.warnings[0]
    assert "120.0s / 60 ticks" in cmp.warnings[0]

    md = perf.format_markdown_comparison(curr, prev)
    assert "+0.67 /s (from 0)" in md
    assert "Warning: Workload window differs" in md


def test_cli_compare_always_exits_zero_on_regression(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(ui_cpu_pct=8.0, health_p95=3.0, full_scan_count=0),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(ui_cpu_pct=42.0, health_p95=95.0, full_scan_count=5),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )
    prev_file = tmp_path / "rc3.json"
    curr_file = tmp_path / "rc4.json"
    prev_file.write_text(json.dumps(prev), encoding="utf-8")
    curr_file.write_text(json.dumps(curr), encoding="utf-8")

    exit_code = perf.main(["compare", str(curr_file), str(prev_file)])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "Clearly worse:" in out
    assert "UI CPU share (1 core)" in out
    assert "Local /health p95" in out
    assert "Growing-table full scans" in out


def test_find_previous_record_picks_latest_prior_rc(tmp_path: Path) -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    for tag, ts in (
        ("gh-v3.5.0rc2", "2026-11-28T10:00:00Z"),
        ("gh-v3.5.0rc3", "2026-11-29T10:00:00Z"),
        ("gh-v3.5.0rc4", "2026-11-30T10:00:00Z"),
    ):
        rec = perf.build_perf_record(
            rc_tag=tag,
            guest_raw=_sample_guest_raw(),
            target_info={"type": "worktree", "slug": "rc-perf", "project": "p", "instance": "i"},
            harness_hashes=hashes,
            recorded_at=ts,
        )
        (tmp_path / f"{tag}.json").write_text(json.dumps(rec), encoding="utf-8")
    (tmp_path / "not-a-record.json").write_text("{bad json", encoding="utf-8")

    found = perf.find_previous_record(tmp_path, "gh-v3.5.0rc4")
    assert found is not None
    assert found.name == "gh-v3.5.0rc3.json"


def test_rejects_non_5123_ui_port_in_host_and_guest(capsys: pytest.CaptureFixture[str]) -> None:
    rc = perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--ui-port", "5124", "--dry-run"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "5123" in err

    grc = guest_runner.main(["measure", "--port", "5124"])
    gerr = capsys.readouterr().err
    assert grc == 2
    assert "5123" in gerr


def test_cli_record_dry_run_shows_hold_and_cleanup_without_touching_incus(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_file = tmp_path / "gh-v3.5.0rc4.json"
    exit_code = perf.main(
        [
            "record",
            "--rc-tag",
            "gh-v3.5.0rc4",
            "--target",
            "worktree",
            "--slug",
            "rc-perf-dry",
            "--out",
            str(out_file),
            "--dry-run",
        ]
    )
    out = capsys.readouterr().out
    assert exit_code == 0
    assert not out_file.exists()
    assert "avibe-wt-rc-perf-dry" in out
    assert "user.avibe-regression.hold.owner=rc-perf:gh-v3.5.0rc4" in out
    assert "user.avibe-regression.hold.owner=" in out
    assert "guest_runner.py measure" in out
    assert "rm -f /etc/systemd/system/avibe-regression.service.d/99-rc-perf-probe.conf" in out


def test_record_locks_target_holds_unheld_worktree_and_preserves_existing_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    guest_json = json.dumps(_sample_guest_raw())

    @contextmanager
    def fake_lock(repo_root, remote, project, *, dry_run, blocking=True):
        events.append(f"lock_enter:{project}:blocking={blocking}")
        try:
            yield
        finally:
            events.append(f"lock_exit:{project}")

    class FakeRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events.append("config_set:" + " ".join(c for c in command if "hold.owner=" in c))
            elif "guest_runner.py measure" in joined:
                events.append("measure")
            elif "rm -f /etc/systemd/system" in joined:
                events.append("remove_dropin")
            stdout = (
                guest_json
                if command[-2:] == ["cat", "/home/avibe/rc4probe/probe_out/measure_gh-v3.5.0rc4.json"]
                else ""
            )
            return subprocess.CompletedProcess(list(command), 0, stdout, "")

    monkeypatch.setattr(reg, "require_incus", lambda: None)
    monkeypatch.setattr(reg, "target_update_lock", fake_lock)
    monkeypatch.setattr(reg, "Runner", FakeRunner)

    # Case 1: unheld worktree -> acquires lock, sets temporary hold, cleans probe, clears temporary hold, unlocks.
    monkeypatch.setattr(reg, "instance_record", lambda *a, **kw: {"name": "avibe-wt-rc-perf", "config": {}})
    out1 = tmp_path / "rc4-unheld.json"
    rc1 = perf.main(
        ["record", "--rc-tag", "gh-v3.5.0rc4", "--target", "worktree", "--slug", "rc-perf", "--out", str(out1)]
    )
    assert rc1 == 0
    assert out1.is_file()
    assert events[0] == "lock_enter:avr-wt-rc-perf:blocking=False"
    assert "config_set:user.avibe-regression.hold.owner=rc-perf:gh-v3.5.0rc4" in events
    assert events[-2] == "config_set:user.avibe-regression.hold.owner="
    assert events[-1] == "lock_exit:avr-wt-rc-perf"
    assert events.index("remove_dropin") < events.index("config_set:user.avibe-regression.hold.owner=")

    # Case 2: already held by caller -> verifies --hold-owner, does NOT overwrite or clear caller's hold.
    events.clear()
    monkeypatch.setattr(
        reg,
        "instance_record",
        lambda *a, **kw: {
            "name": "avibe-wt-rc-perf",
            "config": {
                "user.avibe-regression.hold.owner": "release-lane",
                "user.avibe-regression.hold.reason": "RC4 gate",
                "user.avibe-regression.hold.since": "2026-11-30T00:00:00Z",
            },
        },
    )
    out2 = tmp_path / "rc4-held.json"
    rc2 = perf.main(
        [
            "record",
            "--rc-tag",
            "gh-v3.5.0rc4",
            "--target",
            "worktree",
            "--slug",
            "rc-perf",
            "--hold-owner",
            "release-lane",
            "--out",
            str(out2),
        ]
    )
    assert rc2 == 0
    assert not any(ev.startswith("config_set:") for ev in events)
    assert events[0] == "lock_enter:avr-wt-rc-perf:blocking=False"
    assert events[-1] == "lock_exit:avr-wt-rc-perf"


def test_compare_warns_on_tabs_idle_window_and_guest_vcpu_mem_mismatch() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(
            tabs=["owner_a1:0", "owner_a1:1", "owner_a2:2"],
            idle_window_s=60.0,
            vcpus=4,
            mem_mib=3072,
        ),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(
            tabs=["owner_a1:0", "owner_a1:1"],
            idle_window_s=30.0,
            vcpus=2,
            mem_mib=2048,
        ),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )
    cmp = perf.compare_records(curr, prev)
    joined = "\n".join(cmp.warnings)
    assert "Idle window differs" in joined
    assert "Simulated tab count differs" in joined
    assert "Guest environment differs (vCPUs 2 vs 4, mem 2048 MiB vs 3072 MiB)" in joined


def test_record_refuses_master_and_other_owner_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Refuses --target master (both unheld and with --hold-owner) before touching Incus.
    for extra in ([], ["--hold-owner", "release-lane"]):
        rc = perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--target", "master", *extra])
        err = capsys.readouterr().err
        assert rc == 1
        assert "Refusing --target master" in err

    # 2. Refuses worktree target held by a different owner without touching config/drop-in.
    mutated: list[str] = []

    @contextmanager
    def fake_lock(repo_root, remote, project, *, dry_run, blocking=True):
        yield

    class NoMutateRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            mutated.append(" ".join(command))
            return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(reg, "require_incus", lambda: None)
    monkeypatch.setattr(reg, "target_update_lock", fake_lock)
    monkeypatch.setattr(reg, "Runner", NoMutateRunner)
    monkeypatch.setattr(
        reg,
        "instance_record",
        lambda *a, **kw: {
            "name": "avibe-wt-rc-perf",
            "config": {
                "user.avibe-regression.hold.owner": "other-lane",
                "user.avibe-regression.hold.reason": "In progress",
                "user.avibe-regression.hold.since": "2026-11-30T00:00:00Z",
            },
        },
    )
    rc_other = perf.main(
        [
            "record",
            "--rc-tag",
            "gh-v3.5.0rc4",
            "--target",
            "worktree",
            "--slug",
            "rc-perf",
            "--hold-owner",
            "my-lane",
            "--out",
            str(tmp_path / "out.json"),
        ]
    )
    err_other = capsys.readouterr().err
    assert rc_other == 1
    assert "other-lane" in err_other
    assert mutated == []


def test_record_cleans_up_on_push_measure_sigterm_and_warns_on_cleanup_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    @contextmanager
    def fake_lock(repo_root, remote, project, *, dry_run, blocking=True):
        yield

    monkeypatch.setattr(reg, "require_incus", lambda: None)
    monkeypatch.setattr(reg, "target_update_lock", fake_lock)
    monkeypatch.setattr(reg, "instance_record", lambda *a, **kw: {"name": "avibe-wt-rc-perf", "config": {}})

    # Case A: push fails before probe drop-in is installed -> temporary hold cleared, no drop-in rm.
    events_a: list[str] = []

    class PushFailRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events_a.append("hold:" + " ".join(c for c in command if "hold.owner=" in c))
            if "cat > /home/avibe/rc4probe/workload.py" in joined:
                raise reg.RegressionError("push failed")
            if "rm -f /etc/systemd/system" in joined:
                events_a.append("rm_dropin")
            return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(reg, "Runner", PushFailRunner)
    assert perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--out", str(tmp_path / "a.json")]) == 1
    assert "hold:user.avibe-regression.hold.owner=rc-perf:gh-v3.5.0rc4" in events_a
    assert events_a[-1] == "hold:user.avibe-regression.hold.owner="
    assert "rm_dropin" not in events_a

    # Case B: measure raises after drop-in installed -> removes drop-in, restarts service, clears hold.
    events_b: list[str] = []

    class MeasureFailRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events_b.append("hold:" + " ".join(c for c in command if "hold.owner=" in c))
            elif "guest_runner.py measure" in joined:
                raise reg.RegressionError("measure failed")
            elif "rm -f /etc/systemd/system" in joined:
                events_b.append("rm_dropin")
            elif "systemctl restart" in joined:
                events_b.append("restart")
            return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(reg, "Runner", MeasureFailRunner)
    assert perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--out", str(tmp_path / "b.json")]) == 1
    assert "rm_dropin" in events_b
    assert events_b[-1] == "hold:user.avibe-regression.hold.owner="
    assert events_b.index("rm_dropin") < events_b.index("hold:user.avibe-regression.hold.owner=")

    # Case C: SIGTERM during measure unwinds via SystemExit and cleans up drop-in + hold.
    events_c: list[str] = []

    class SigtermRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events_c.append("hold:" + " ".join(c for c in command if "hold.owner=" in c))
            elif "guest_runner.py measure" in joined:
                signal.raise_signal(signal.SIGTERM)
            elif "rm -f /etc/systemd/system" in joined:
                events_c.append("rm_dropin")
            return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(reg, "Runner", SigtermRunner)
    with pytest.raises(SystemExit) as exc_info:
        perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--out", str(tmp_path / "c.json")])
    assert exc_info.value.code == 128 + int(signal.SIGTERM)
    assert "rm_dropin" in events_c
    assert events_c[-1] == "hold:user.avibe-regression.hold.owner="

    # Case D: drop-in removal fails -> loud warning AND temporary hold is NOT released.
    events_d: list[str] = []

    class DropinRmFailRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events_d.append("hold:" + " ".join(c for c in command if "hold.owner=" in c))
            elif "guest_runner.py measure" in joined:
                raise reg.RegressionError("measure failed")
            elif "rm -f /etc/systemd/system" in joined:
                events_d.append("rm_dropin_failed")
                return subprocess.CompletedProcess(list(command), 1, "", "permission denied")
            return subprocess.CompletedProcess(list(command), 0, "", "")

    capsys.readouterr()
    monkeypatch.setattr(reg, "Runner", DropinRmFailRunner)
    assert perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--out", str(tmp_path / "d.json")]) == 1
    err_d = capsys.readouterr().err
    assert "WARNING: Failed to remove probe drop-in" in err_d
    assert "Temporary hold left in place" in err_d
    assert "hold:user.avibe-regression.hold.owner=" not in events_d

    # Case E: drop-in removal raises RegressionError (e.g. command timeout) -> loud warning AND temp hold retained.
    events_e: list[str] = []

    class DropinRmTimeoutRunner:
        def __init__(self, *, dry_run: bool = False) -> None:
            self.dry_run = dry_run

        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "config set" in joined:
                events_e.append("hold:" + " ".join(c for c in command if "hold.owner=" in c))
            elif "guest_runner.py measure" in joined:
                raise reg.RegressionError("measure failed")
            elif "rm -f /etc/systemd/system" in joined:
                events_e.append("rm_dropin_timeout")
                raise reg.RegressionError("Command timed out after 30 seconds")
            return subprocess.CompletedProcess(list(command), 0, "", "")

    capsys.readouterr()
    monkeypatch.setattr(reg, "Runner", DropinRmTimeoutRunner)
    assert perf.main(["record", "--rc-tag", "gh-v3.5.0rc4", "--slug", "rc-perf", "--out", str(tmp_path / "e.json")]) == 1
    err_e = capsys.readouterr().err
    assert "WARNING: Cleanup failed" in err_e
    assert "Temporary hold left in place" in err_e
    assert "hold:user.avibe-regression.hold.owner=" not in events_e


def test_guest_measure_terminates_children_on_sigterm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminated: list[tuple[str, int]] = []

    class FakeProc:
        def __init__(self, name: str) -> None:
            self.name = name
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def send_signal(self, sig: int) -> None:
            terminated.append((self.name, int(sig)))
            self._rc = -int(sig)

        def wait(self, timeout: float | None = None) -> int:
            return self._rc or 0

        def kill(self) -> None:
            self._rc = -9

    def fake_popen(cmd, **kwargs):
        label = "viewers" if "viewers.py" in " ".join(cmd) else "workload"
        return FakeProc(label)

    window_calls = 0

    def fake_sample_window(**kwargs):
        nonlocal window_calls
        window_calls += 1
        if window_calls == 2:
            signal.raise_signal(signal.SIGTERM)
        return {"wall_s": 1.0, "ui_telemetry": {"present": True, "sql_by_id": {}}, "controller_telemetry": {"present": True, "sql_by_id": {}}}

    monkeypatch.setattr(guest_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(guest_runner, "_run_sample_window", fake_sample_window)
    monkeypatch.setattr(guest_runner, "_read_version_sha", lambda port: "abc123")
    monkeypatch.setattr(guest_runner, "_read_metadata_commit", lambda: "abc123")
    monkeypatch.setattr(guest_runner, "_read_db_row_counts", lambda p: {})

    with pytest.raises(SystemExit) as exc_info:
        guest_runner.main(
            [
                "measure",
                "--warmup",
                "0",
                "--tab-settle",
                "0",
                "--idle-duration",
                "1",
                "--load-duration",
                "1",
                "--probe-out",
                str(tmp_path / "probe_out"),
            ]
        )
    assert exc_info.value.code == 128 + int(signal.SIGTERM)
    assert ("workload", int(signal.SIGTERM)) in terminated
    assert ("viewers", int(signal.SIGTERM)) in terminated


def test_guest_seed_hmr_fixture_creates_renderable_home_and_resets_between_runs(tmp_path: Path) -> None:
    page_dir = tmp_path / "show_ses1"
    (page_dir / "src" / "pages").mkdir(parents=True)
    (page_dir / "src" / "pages" / "index.tsx").write_text("export default function Old() { return null }\n")

    guest_runner._seed_hmr_fixture(page_dir, "rc4-page-1")
    home_path = page_dir / "src" / "pages" / "Home.tsx"
    index_path = page_dir / "src" / "pages" / "index.tsx"
    initial_home = home_path.read_text(encoding="utf-8")
    assert "export default function Home()" in initial_home
    assert 'export { default } from "./Home"' in index_path.read_text(encoding="utf-8")

    # Simulate frozen workload.py appending HMR edits during a run, then re-seed for next RC.
    with home_path.open("a", encoding="utf-8") as fh:
        fh.write("\n// rc4 hmr edit 4\n")
    assert "// rc4 hmr edit 4" in home_path.read_text(encoding="utf-8")

    guest_runner._seed_hmr_fixture(page_dir, "rc4-page-1")
    assert home_path.read_text(encoding="utf-8") == initial_home


def test_partial_window_coverage_is_rejected_as_incomplete() -> None:
    # Writer stopped after 1 s of a 60 s window -> must NOT return present=True over 1 s.
    truncated = [
        {"t": 100.0, "pid": 42, "opens_total": 10, "sql_count": 5, "sql_begin_immediate": 1, "mobile_begin_immediate": 0},
        {"t": 101.0, "pid": 42, "opens_total": 12, "sql_count": 6, "sql_begin_immediate": 1, "mobile_begin_immediate": 0},
    ]
    res = guest_runner._summarize_role_telemetry(truncated, 100.0, 160.0)
    assert res["present"] is False
    assert res["opens_per_s"] is None
    assert "partial_coverage" in str(res.get("coverage_error"))

    # Process restarted mid-window (pid changed) -> rejected.
    restarted = [
        {"t": 100.0, "pid": 42, "opens_total": 10, "sql_count": 5, "sql_begin_immediate": 1, "mobile_begin_immediate": 0},
        {"t": 160.0, "pid": 99, "opens_total": 12, "sql_count": 6, "sql_begin_immediate": 1, "mobile_begin_immediate": 0},
    ]
    res_pid = guest_runner._summarize_role_telemetry(restarted, 100.0, 160.0)
    assert res_pid["present"] is False
    assert res_pid.get("coverage_error") == "pid_changed"


def test_unexplained_queries_preserve_unavailable_scan_count_and_warn() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(full_scan_count=2),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    raw_failed_explain = _sample_guest_raw(full_scan_count=0)
    raw_failed_explain["sql_explain"]["explained_query_count"] = 0
    raw_failed_explain["sql_explain"]["unexplained_query_count"] = 1
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=raw_failed_explain,
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )
    assert curr["sql"]["plan_status"] == "unavailable"
    assert curr["metrics"]["full_scan_count"] is None
    md = perf.format_markdown_comparison(curr, prev)
    assert "| Growing-table full scans (SCAN / TEMP B-TREE) | n/a | 2 | n/a |" in md
    assert "Warning: EXPLAIN QUERY PLAN unavailable for gh-v3.5.0rc4 (0 explained, 1 unexplained)" in md


def test_failed_health_probes_surface_in_comparison_and_degrade_p95() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    target = {"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"}
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(health_p95=4.2),
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    # 1 fast 200 + 5 HTTP 503s (83% failure) -> must NOT look like an improved p95!
    raw_bad = _sample_guest_raw(health_p95=1.1)
    raw_bad["load"]["health"] = {"probe_hz": 2.0, "n": 1, "errors": 5, "p50_ms": 1.1, "p95_ms": 1.1, "max_ms": 1.1}
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=raw_bad,
        target_info=target,
        harness_hashes=hashes,
        recorded_at="2026-11-30T12:00:00Z",
    )
    assert curr["metrics"]["health_p95_ms"] is None
    md = perf.format_markdown_comparison(curr, prev)
    assert "/health errors: `5/6`" in md
    assert "| Local /health p95 | n/a | 4.20 ms | n/a |" in md
    assert "Warning: Local /health probe failures for gh-v3.5.0rc4: 5/6 failed (p95 shown as n/a)." in md
