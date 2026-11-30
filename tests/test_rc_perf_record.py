"""Hermetic unit tests for scripts/rc_perf_record.py and the frozen v3 harness.

Contract protected:
- Frozen v3 harness files (workload.py, viewers.py, verify_delivery.py) retain
  exact SHA-256 digests so cross-RC comparisons run identical workloads.
- Parsing (/proc/<pid>/stat, percentiles, 1 Hz telemetry window slicing,
  verify_delivery stdout) and real SQLite EXPLAIN QUERY PLAN classification
  accurately produce the three approved metric groups without leaking warm-up
  queries into the load window.
- Comparison flags rows exceeding both relative (+25%) and absolute thresholds
  (or +1 growing-table full scan), warns on window/tick mismatches, renders a
  concise markdown hand-over table, and never exits non-zero because of a worse
  metric.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import rc_perf_record as perf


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
) -> dict:
    verify_stdout = (
        "ok   published 30 show events + 30 bus events, 0 failures\n"
        "ok   fixed schedule held: max lateness 0.042s, max CLI wall 185ms, period 2.0s\n"
        if delivery_ok
        else "FAIL published 30 show events + 30 bus events, 0 failures\n"
    )
    return {
        "source_sha": sha,
        "source_sha_end": sha,
        "metadata_commit": sha,
        "environment": {"vcpus": 4, "mem_mib": 3072, "kernel": "Linux 6.8.0", "loadavg": ["0.3", "0.2", "0.1"]},
        "db_row_counts": {"agent_sessions": 450, "messages": 12000, "agent_runs": 5000},
        "fixture_params": {
            "tabs": ["owner_a1:0", "owner_a1:1", "owner_a2:2"],
            "cycles": cycles,
            "period_s": period_s,
            "warmup_s": 30.0,
            "tab_settle_s": 15.0,
            "idle_window_s": 60.0,
            "load_window_s": load_window_s,
            "health_probe_hz": 2.0,
            "run_id": "rcperf",
        },
        "idle": {
            "wall_s": 60.0,
            "ui_pid": 1234,
            "ui_pid_same_at_end": True,
            "ui_cpu_seconds": 0.9,
            "ui_cpu_pct_of_1_core": 1.5,
            "other_cpu_seconds": {"controller": 0.4},
            "health": {"probe_hz": 2.0, "n": 120, "errors": 0, "p50_ms": 1.4, "p95_ms": 2.5, "max_ms": 5.1},
            "ui_telemetry": {
                "present": True,
                "wall_s": 60.0,
                "opens_per_s": opens_idle,
                "config_json_opens": 0,
                "config_json_opens_per_s": 0.0,
                "v2config_loads": 20,
                "v2config_loads_per_s": 0.333,
                "config_json_parses": 0,
                "config_json_parses_per_s": 0.0,
                "uncached_engines_per_s": 0.0,
                "sql_count": 120,
                "sql_total_ms": 42.0,
                "begin_immediate_per_s": bi_idle,
                "mobile_begin_immediate": 0,
                "opens_by_kind": {"other": 96},
                "sql_by_stmt": {},
            },
            "controller_telemetry": {
                "present": True,
                "wall_s": 60.0,
                "opens_per_s": 0.0,
                "begin_immediate_per_s": 0.0,
                "uncached_engines_per_s": 0.0,
                "sql_count": 20,
                "sql_total_ms": 5.0,
                "sql_by_stmt": {},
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
                "present": True,
                "wall_s": load_window_s,
                "opens_per_s": round(opens_load * 0.8, 3),
                "config_json_opens": 0,
                "config_json_opens_per_s": 0.0,
                "v2config_loads": 180,
                "v2config_loads_per_s": 3.0,
                "config_json_parses": 0,
                "config_json_parses_per_s": 0.0,
                "uncached_engines_per_s": 0.1,
                "sql_count": 420,
                "sql_total_ms": 210.5,
                "begin_immediate_per_s": round(bi_load * 0.7, 3),
                "mobile_begin_immediate": 0,
                "opens_by_kind": {"sqlite:vibe.sqlite": 30, "other": 650},
                "sql_by_stmt": {
                    slow_sql_stmt: {"count": 12, "total_ms": round(slow_sql_ms * 4, 2), "max_ms": slow_sql_ms},
                    "SELECT id FROM agent_sessions WHERE id = ?": {"count": 90, "total_ms": 18.0, "max_ms": 0.6},
                },
            },
            "controller_telemetry": {
                "present": True,
                "wall_s": load_window_s,
                "opens_per_s": round(opens_load * 0.2, 3),
                "begin_immediate_per_s": round(bi_load * 0.3, 3),
                "uncached_engines_per_s": 0.0,
                "sql_count": 90,
                "sql_total_ms": 40.0,
                "sql_by_stmt": {
                    "INSERT INTO agent_events (session_id, kind) VALUES (?, ?)": {
                        "count": 30,
                        "total_ms": 25.0,
                        "max_ms": 2.4,
                    }
                },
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
            "hmr_edits": 6,
            "max_late_s": 0.042,
            "max_cli_ms": 185,
        },
        "verify_delivery": {"returncode": 0 if delivery_ok else 1, "stdout": verify_stdout, "stderr": ""},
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


def test_parse_proc_stat_handles_spaces_and_parens_in_comm() -> None:
    # comm contains spaces and an embedded ')' to verify rfind(')') parsing.
    after_comm = ["S"] + ["0"] * 10 + ["150", "50"] + ["0"] * 6 + ["2500"] + ["0"] * 5
    stat_line = f"4242 (python3 (ui) worker) {' '.join(after_comm)}"
    cpu_s, start_s = perf.parse_proc_stat(stat_line, clk_tck=100)
    assert cpu_s == pytest.approx(2.0)
    assert start_s == pytest.approx(25.0)

    with pytest.raises(ValueError):
        perf.parse_proc_stat("4242 malformed", clk_tck=100)


def test_percentile_calculation() -> None:
    assert perf.percentile([], 0.95) is None
    assert perf.percentile([5.0], 0.95) == 5.0
    samples = [float(i) for i in range(1, 22)]
    assert perf.percentile(samples, 0.50) == 11.0
    assert perf.percentile(samples, 0.95) == 20.0


def test_summarize_telemetry_window_excludes_warmup_and_separates_counters() -> None:
    # Record 0 is warm-up (t=95) with a huge slow startup query that MUST NOT leak into [100, 160].
    records = [
        {
            "t": 95.0,
            "opens_total": 100,
            "config_json_opens": 5,
            "v2config_loads": 20,
            "config_json_parses": 3,
            "uncached_engines": 2,
            "sql_count": 50,
            "sql_total_ms": 900.0,
            "sql_begin_immediate": 4,
            "mobile_begin_immediate": 1,
            "sql_delta": [["SELECT * FROM migrations_startup", 1, 800.0, 800.0]],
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
            "sql_delta": [["SELECT * FROM warmup_only", 1, 10.0, 10.0]],
        },
        {
            "t": 130.0,
            "opens_total": 410,
            "config_json_opens": 8,
            "v2config_loads": 115,
            "config_json_parses": 4,
            "uncached_engines": 5,
            "sql_count": 210,
            "sql_total_ms": 1010.0,
            "sql_begin_immediate": 35,
            "mobile_begin_immediate": 16,
            "opens_by_kind": {"config.json": 8, "other": 402},
            "sql_delta": [
                ["SELECT * FROM agent_runs ORDER BY created_at DESC", 5, 60.0, 19.5],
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
            "sql_total_ms": 1110.0,
            "sql_begin_immediate": 65,
            "mobile_begin_immediate": 31,
            "opens_by_kind": {"config.json": 12, "other": 698},
            "sql_delta": [
                ["SELECT * FROM agent_runs ORDER BY created_at DESC", 5, 55.0, 14.0],
                ["SELECT id FROM messages WHERE session_id = '?'", 20, 12.0, 1.2],
            ],
        },
    ]
    summary = perf.summarize_telemetry_window(records, t_start=100.0, t_end=160.0)
    assert summary["present"] is True
    assert summary["wall_s"] == pytest.approx(60.0)
    assert summary["opens_total"] == 600
    assert summary["opens_per_s"] == pytest.approx(10.0)
    # Separate load-entry, open, and parse counters are preserved distinctly.
    assert summary["v2config_loads"] == 180
    assert summary["v2config_loads_per_s"] == pytest.approx(3.0)
    assert summary["config_json_opens"] == 6
    assert summary["config_json_opens_per_s"] == pytest.approx(0.1)
    assert summary["config_json_parses"] == 2
    assert summary["config_json_parses_per_s"] == pytest.approx(0.033)
    # BEGIN IMMEDIATE combines SQLAlchemy (60) + MobileStore (30) = 90 over 60 s = 1.5 /s.
    assert summary["begin_immediate_total"] == 90
    assert summary["begin_immediate_per_s"] == pytest.approx(1.5)
    # Warm-up slow queries are excluded from sql_by_stmt; in-window queries are merged.
    sql_map = summary["sql_by_stmt"]
    assert "SELECT * FROM migrations_startup" not in sql_map
    assert "SELECT * FROM warmup_only" not in sql_map
    assert sql_map["SELECT * FROM agent_runs ORDER BY created_at DESC"] == {
        "count": 10,
        "total_ms": 115.0,
        "max_ms": 19.5,
    }


def test_explain_queries_against_real_sqlite_db(tmp_path: Path) -> None:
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
            """
        )
        conn.commit()
    finally:
        conn.close()

    queries = [
        # 1. Indexed SEARCH with matching ORDER BY on growing table -> clean (NOT counted)
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM agent_runs WHERE session_id = '?' ORDER BY created_at DESC LIMIT ?",
            "raw_sql": "SELECT id FROM agent_runs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            "params": ["ses_1", 20],
        },
        # 2. Unindexed full SCAN + TEMP B-TREE on growing table -> counted (SCAN + TEMP B-TREE)
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?",
            "raw_sql": "SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?",
            "params": [50],
        },
        # 3. Indexed SEARCH but ORDER BY needs TEMP B-TREE on growing table -> counted (TEMP B-TREE)
        {
            "role": "ui",
            "norm_sql": "SELECT id FROM vault_audit WHERE secret_name = '?' ORDER BY ts DESC, id DESC LIMIT ?",
            "raw_sql": "SELECT id FROM vault_audit WHERE secret_name = ? ORDER BY ts DESC, id DESC LIMIT ?",
            "params": ["api_key", 20],
        },
        # 4. Full SCAN on small non-growing table -> ignored (NOT counted)
        {
            "role": "controller",
            "norm_sql": "SELECT key, value FROM state_meta",
            "raw_sql": "SELECT key, value FROM state_meta",
            "params": None,
        },
    ]

    result = perf.explain_queries_against_db(db_path, queries)
    assert result["explained_query_count"] == 4
    assert result["unexplained_query_count"] == 0
    assert result["full_scan_count"] == 2
    assert result["scan_query_count"] == 1
    assert result["temp_btree_query_count"] == 2
    flagged = {item["statement"]: item for item in result["full_scan_queries"]}
    assert set(flagged) == {
        "SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?",
        "SELECT id FROM vault_audit WHERE secret_name = '?' ORDER BY ts DESC, id DESC LIMIT ?",
    }
    assert "SCAN" in flagged["SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ?"]["kinds"]
    assert flagged["SELECT id FROM vault_audit WHERE secret_name = '?' ORDER BY ts DESC, id DESC LIMIT ?"]["kinds"] == [
        "TEMP B-TREE"
    ]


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


def test_comparison_thresholds_noise_floor_and_one_line_callout() -> None:
    hashes = perf.FROZEN_HARNESS_SHA256
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(
            sha="111111111aaaa",
            ui_cpu_pct=10.0,
            health_p95=4.0,
            opens_idle=0.4,  # will increase +100% to 0.8 (below +1.0 /s abs floor -> NOT worse)
            opens_load=12.0,
            bi_idle=0.67,
            bi_load=2.0,
            slow_sql_ms=12.0,
            full_scan_count=1,
        ),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(
            sha="222222222bbbb",
            ui_cpu_pct=10.8,  # +8% -> fine
            health_p95=7.5,  # +87.5% AND +3.5 ms >= 2.0 ms -> clearly worse
            opens_idle=0.8,  # +100% but +0.4 /s < 1.0 /s floor -> NOT worse
            opens_load=11.0,  # improved
            bi_idle=0.67,
            bi_load=2.1,
            slow_sql_ms=15.0,  # +25% but +3.0 ms < 5.0 ms floor -> NOT worse
            full_scan_count=2,  # +1 discrete full scan -> clearly worse
        ),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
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
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc2",
        guest_raw=_sample_guest_raw(
            sha="aaa111111",
            bi_idle=0.0,
            load_window_s=120.0,
            cycles=60,
        ),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
        harness_hashes=hashes,
        recorded_at="2026-11-28T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(
            sha="bbb222222",
            bi_idle=0.67,
            load_window_s=60.0,
            cycles=30,
        ),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )

    # First-RC baseline formatting (no previous record).
    baseline_md = perf.format_markdown_comparison(curr, None)
    assert "Baseline record (no previous RC to compare)." in baseline_md
    assert "| UI CPU share (1 core) | 11.4% | — | baseline |" in baseline_md

    # Zero-to-nonzero regression + window mismatch warning.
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
    prev = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc3",
        guest_raw=_sample_guest_raw(ui_cpu_pct=8.0, health_p95=3.0, full_scan_count=0),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
        harness_hashes=hashes,
        recorded_at="2026-11-29T12:00:00Z",
    )
    curr = perf.build_perf_record(
        rc_tag="gh-v3.5.0rc4",
        guest_raw=_sample_guest_raw(ui_cpu_pct=42.0, health_p95=95.0, full_scan_count=5),
        target_info={"type": "worktree", "slug": "rc-perf", "project": "avr-wt-rc-perf", "instance": "avibe-wt-rc-perf"},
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


def test_cli_record_dry_run_does_not_touch_incus_or_write_file(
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
    assert "guest_runner.py measure" in out
    assert "rm -f /etc/systemd/system/avibe-regression.service.d/99-rc-perf-probe.conf" in out
