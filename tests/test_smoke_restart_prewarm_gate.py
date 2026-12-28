"""Focused unit tests for scripts/smoke_restart_prewarm_gate.py."""

from __future__ import annotations

import fcntl
import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

import psutil
import pytest

from scripts import smoke_restart_prewarm_gate as gate


def test_classify_home_process_distinguishes_roles_and_zombies():
    assert gate.classify_home_process(["/opt/venv/bin/python", "/repo/main.py"], "sleeping") == "service"
    assert gate.classify_home_process(["python3", "-m", "vibe.service_main"], "running") == "service"
    assert gate.classify_home_process(["python3", "-m", "vibe.ui_server"], "sleeping") == "ui"
    assert gate.classify_home_process(["python3", "-m", "vibe.restart_supervisor", "--job-id", "x"], "sleeping") == "supervisor"
    assert gate.classify_home_process(["python3", "-m", "vibe.log_sink", "foo.log"], "sleeping") is None
    assert gate.classify_home_process(["/opt/venv/bin/python", "/repo/main.py"], psutil.STATUS_ZOMBIE) == "zombie"


def test_mock_upstream_holds_concurrent_streams_and_rejects_duplicate_execution():
    dummy_key = "test-dummy-key"
    upstream = gate.MultiTurnMockUpstream(dummy_key=dummy_key)
    port = upstream.start()
    try:
        t1 = upstream.register("turn_a", hold_on_first_hit=True)
        t2 = upstream.register("turn_b", hold_on_first_hit=True)
        q1 = upstream.register("queued_a", hold_on_first_hit=False)

        def post_stream(messages: list[dict], *, close_on_hold: gate.TokenPlan | None = None) -> bytes:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/messages",
                data=json.dumps({"model": gate.MID, "stream": True, "messages": messages}).encode("utf-8"),
                headers={"x-api-key": dummy_key, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if close_on_hold is not None:
                    assert close_on_hold.held.wait(5)
                    return resp.read(32)
                return resp.read()

        # Hold two concurrent streams simultaneously (proves ThreadingHTTPServer concurrency).
        errs: list[Exception] = []

        def hold_worker(token: str, plan: gate.TokenPlan) -> None:
            try:
                post_stream([{"role": "user", "content": f"RGATE_TOKEN:{token}"}], close_on_hold=plan)
            except Exception as exc:
                errs.append(exc)

        th1 = threading.Thread(target=hold_worker, args=("turn_a", t1))
        th2 = threading.Thread(target=hold_worker, args=("turn_b", t2))
        th1.start()
        th2.start()
        th1.join(timeout=10)
        th2.join(timeout=10)
        assert not errs
        assert t1.closed.wait(5) and t2.closed.wait(5)
        assert t1.hits == 1 and t2.hits == 1

        # Second hit completes cleanly; multi-turn history selects the latest user token.
        body_turn = post_stream([{"role": "user", "content": "RGATE_TOKEN:turn_a"}])
        assert t1.answer.encode("utf-8") in body_turn
        assert t1.completed.is_set() and t1.hits == 2

        body_queued = post_stream(
            [
                {"role": "user", "content": "RGATE_TOKEN:turn_a"},
                {"role": "assistant", "content": t1.answer},
                {"role": "user", "content": "[Harness] RGATE_TOKEN:queued_a"},
            ]
        )
        assert q1.answer.encode("utf-8") in body_queued
        assert q1.completed.is_set() and q1.hits == 1
        assert not upstream.failed

        # A duplicate hit on the queued letter fails closed with HTTP 500 and marks upstream failed.
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            post_stream([{"role": "user", "content": "RGATE_TOKEN:queued_a"}])
        assert exc_info.value.code == 500
        assert upstream.failed is True
        assert any("duplicate_execution:queued_a" in r for r in upstream.failure_reasons)
    finally:
        upstream.close()


def test_inspect_service_lock_detects_held_and_released(tmp_path: Path):
    avibe_home = tmp_path / "avibe"
    lock_path = avibe_home / "runtime" / "service.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(
        json.dumps({"pid": 12345, "avibe_version": "3.2.15rc34", "phase": "started"}),
        encoding="utf-8",
    )

    unlocked = gate.inspect_service_lock(avibe_home)
    assert unlocked["locked"] is False and unlocked["pid"] == 12345 and unlocked["avibe_version"] == "3.2.15rc34"

    with lock_path.open("r+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            held = gate.inspect_service_lock(avibe_home)
            assert held["locked"] is True and held["pid"] == 12345 and held["phase"] == "started"
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)


def test_verify_post_step_invariants_rejects_duplicate_service_process(monkeypatch, tmp_path: Path):
    avibe_home = tmp_path / "avibe"
    (avibe_home / "runtime").mkdir(parents=True)
    (avibe_home / "runtime" / "vibe.pid").write_text("100\n", encoding="utf-8")
    (avibe_home / "runtime" / "vibe-ui.pid").write_text("200\n", encoding="utf-8")

    monkeypatch.setattr(
        gate, "wait_http_ready", lambda api, timeout=60.0: {"ready": True, "health": "ok", "version": "3.2.15"}
    )
    monkeypatch.setattr(
        gate,
        "inspect_home_processes",
        lambda home, exclude_pids=frozenset(): gate.ProcessCensus(
            service_pids=(100, 101),  # two services -> must fail!
            ui_pids=(200,),
            supervisor_pids=(),
            zombie_pids=(),
        ),
    )
    monkeypatch.setattr(
        gate,
        "inspect_service_lock",
        lambda home: {
            "exists": True,
            "locked": True,
            "pid": 100,
            "avibe_version": "3.2.15",
            "phase": "started",
        },
    )

    with pytest.raises(gate.GateError, match="invariant_failed:services=\\(100, 101\\)"):
        gate.verify_post_step_invariants(
            avibe_home=avibe_home,
            api=gate.LoopbackApiClient(5123),
            expected_version="3.2.15",
            expected_repo_root=tmp_path,
            settle_timeout=0.05,
        )


def test_timings_summary_comparison_and_markdown_render():
    base = gate.summarize_timings([3.1, 3.3, 3.2, 3.5, 3.0])
    cand = gate.summarize_timings([2.0, 2.2, 2.1, 2.4, 1.9])
    comp = gate.compare_with_baseline(cand, base)
    assert base["median_s"] == 3.2
    assert cand["median_s"] == 2.1
    assert comp["delta_median_s"] == -1.1
    md = gate.render_markdown_summary(
        {
            "ok": True,
            "label": "candidate",
            "platform": "linux",
            "expected_version": "3.2.15rc34",
            "expect_prewarm": True,
            "runs_requested": 10,
            "restart_cycles": [{"prewarm_released": True}] * 10,
            "timings_summary": {
                "restart_to_ready": cand,
                "restart_total_seconds": cand,
                "prewarm_released_count": 10,
                "prewarm_ms_median": 710.0,
            },
            "comparison": {"restart_to_ready": comp, "restart_total_seconds": comp},
            "supervisor_kill_while_parked": {
                "ok": True,
                "parked_child_observed": True,
                "parked_child_exit_s": 0.04,
                "next_start_ready_s": 2.3,
            },
            "long_drain_over_60s": {
                "ok": True,
                "drain_elapsed_s": 62.1,
                "parked_self_exit_s": 45.2,
                "cold_fallback_ready_s": 2.8,
            },
        }
    )
    assert "Verdict: `PASS`" in md
    assert "delta `-1.100s`" in md
    assert "Drain >60s: `PASS`" in md


def test_count_prewarm_released_parses_log_lines(tmp_path: Path):
    log = tmp_path / "logs" / "vibe_remote.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "2026-12-28 INFO Startup phase=prewarm_released prewarm_ms=684 wait_ms=112\n"
        "2026-12-28 INFO unrelated line\n"
        "2026-12-28 INFO Startup phase=prewarm_released prewarm_ms=701 wait_ms=95\n",
        encoding="utf-8",
    )
    assert gate.count_prewarm_released(tmp_path) == [(684, 112), (701, 95)]
