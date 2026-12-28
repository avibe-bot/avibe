"""Focused unit tests for scripts/smoke_restart_prewarm_gate.py."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request

import psutil
import pytest

from scripts import smoke_restart_prewarm_gate as gate
from vibe import runtime as vibe_runtime


def test_classify_home_process_distinguishes_roles_production_supervisor_and_zombies():
    assert gate.classify_home_process(["/opt/venv/bin/python", "/repo/main.py"], "sleeping") == "service"
    assert gate.classify_home_process(["python3", "-m", "vibe.service_main"], "running") == "service"
    assert gate.classify_home_process(["python3", "-m", "vibe.ui_server"], "sleeping") == "ui"
    assert (
        gate.classify_home_process(
            [
                "/repo/.venv/bin/python",
                "-c",
                "from vibe._fast_cli import main; main()",
                "__restart-supervisor",
                "--job-id",
                "abc123",
            ],
            "sleeping",
        )
        == "supervisor"
    )
    assert gate.classify_home_process(["/usr/local/bin/vibe", "__restart-supervisor", "--job-id", "x"], "running") == "supervisor"
    assert gate.classify_home_process(["python3", "-m", "vibe.restart_supervisor", "--job-id", "x"], "sleeping") == "supervisor"
    assert gate.classify_home_process(["python3", "-m", "vibe.log_sink", "foo.log"], "sleeping") is None
    assert gate.classify_home_process(["/opt/venv/bin/python", "/repo/main.py"], psutil.STATUS_ZOMBIE) == "zombie"


def test_normalize_python_path_preserves_virtualenv_symlink(tmp_path: Path):
    base_py = tmp_path / "base-python"
    base_py.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_py = tmp_path / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.symlink_to(base_py)

    normalized = gate.normalize_python_path(str(venv_py))
    assert normalized == venv_py
    assert normalized != base_py.resolve()


def test_seed_engine_archive_cache_and_stage_avault_binary(tmp_path: Path):
    avibe_home = tmp_path / "avibe_home"
    runner_home = tmp_path / "runner_home"
    archive_src = tmp_path / "CLIProxyAPI_test_linux_amd64.tar.gz"
    payload = b"synthetic-engine-archive-bytes"
    archive_src.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    manifest_path = tmp_path / "offline-manifest.json"
    plat = gate._engine_platform_key()
    real_manifest = json.loads(
        (gate.REPO_ROOT / "vibe" / "model_hub_runtime" / "cliproxyapi_manifest.json").read_text(encoding="utf-8")
    )
    for asset in real_manifest["assets"]:
        if asset["platform"] == plat:
            asset["url"] = archive_src.as_uri()
            asset["sha256"] = digest
            asset["size_bytes"] = len(payload)
    manifest_path.write_text(json.dumps(real_manifest), encoding="utf-8")

    cached = gate.seed_engine_archive_cache(avibe_home=avibe_home, manifest_path=manifest_path)
    expected = avibe_home / "runtime" / "model-hub" / "engine" / "downloads" / f"{digest}-{archive_src.name}"
    assert cached == expected
    assert cached.read_bytes() == payload

    # Verify the real offline EngineRuntimeManager resolves the seeded cache without network.
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    mgr = EngineRuntimeManager(
        runtime_dir=avibe_home / "runtime" / "model-hub" / "engine",
        manifest_path=manifest_path,
        offline=True,
    )
    loaded = mgr._load_manifest(allow_network=False)
    assert loaded is not None
    resolved = mgr._resolve_manifest_archive(loaded.archives[plat])
    assert resolved == cached

    # Corrupt digest fails closed.
    archive_src.write_bytes(b"tampered")
    with pytest.raises(gate.GateError, match="engine_archive_digest_mismatch"):
        gate.seed_engine_archive_cache(avibe_home=avibe_home, manifest_path=manifest_path)

    # Staging avault copies executable into isolated runner_home/.local/bin/avault.
    src_avault = tmp_path / "avault"
    src_avault.write_bytes(b"#!/bin/sh\n")
    staged = gate.stage_avault_binary(avault_bin=src_avault, runner_home=runner_home)
    assert staged == runner_home / ".local" / "bin" / "avault"
    assert os.access(staged, os.X_OK)


def test_inspect_home_processes_tracks_zombies_without_environ(monkeypatch, tmp_path: Path):
    avibe_home = tmp_path / "avibe"
    uid = os.getuid()
    tracker = gate.HomeProcessTracker()
    tracker.observe(5001, 100.5)

    class _FakeProc:
        def __init__(self, pid, ppid, status, ctime, cmdline, env, env_raises=False):
            self.pid = pid
            self.info = {
                "pid": pid,
                "ppid": ppid,
                "uids": SimpleNamespace(real=uid),
                "status": status,
                "cmdline": cmdline,
                "create_time": ctime,
            }
            self._env = env
            self._env_raises = env_raises

        def environ(self):
            if self._env_raises:
                raise psutil.AccessDenied(self.pid)
            return self._env

    fake_procs = [
        # Live service belonging to avibe_home
        _FakeProc(4000, 1, "sleeping", 90.0, ["/repo/.venv/bin/python", "/repo/main.py"], {"AVIBE_HOME": str(avibe_home)}),
        # Previously observed zombie whose /proc/pid/environ is unreadable (Linux zombie behavior)
        _FakeProc(5001, 1, psutil.STATUS_ZOMBIE, 100.5, [], {}, env_raises=True),
        # Unobserved zombie whose parent (4000) is live and home-owned
        _FakeProc(5002, 4000, psutil.STATUS_ZOMBIE, 101.0, [], {}, env_raises=True),
        # Unrelated zombie owned by another parent
        _FakeProc(9999, 1, psutil.STATUS_ZOMBIE, 50.0, [], {}, env_raises=True),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(fake_procs))

    census = gate.inspect_home_processes(avibe_home, tracker=tracker)
    assert census.service_pids == (4000,)
    assert census.zombie_pids == (5001, 5002)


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
        json.dumps({"pid": 12345, "avibe_version": "3.2.15rc34", "phase": vibe_runtime.SERVICE_PHASE_RUNNING}),
        encoding="utf-8",
    )

    unlocked = gate.inspect_service_lock(avibe_home)
    assert unlocked["locked"] is False and unlocked["pid"] == 12345 and unlocked["avibe_version"] == "3.2.15rc34"

    with lock_path.open("r+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            held = gate.inspect_service_lock(avibe_home)
            assert held["locked"] is True and held["pid"] == 12345 and held["phase"] == vibe_runtime.SERVICE_PHASE_RUNNING
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)


def test_verify_post_step_invariants_checks_running_phase_and_rejects_duplicate_service(monkeypatch, tmp_path: Path):
    avibe_home = tmp_path / "avibe"
    (avibe_home / "runtime").mkdir(parents=True)
    (avibe_home / "runtime" / "vibe.pid").write_text("100\n", encoding="utf-8")
    (avibe_home / "runtime" / "vibe-ui.pid").write_text("200\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("", encoding="utf-8")

    monkeypatch.setattr(
        gate, "wait_http_ready", lambda api, timeout=60.0: {"ready": True, "health": "ok", "version": "3.2.15"}
    )
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(cmdline=lambda: ["/venv/bin/python", str(tmp_path / "main.py")]),
    )
    assert gate.SERVICE_PHASE_RUNNING == vibe_runtime.SERVICE_PHASE_RUNNING

    # Rejects non-running phase (e.g. "starting" or bogus "started")
    monkeypatch.setattr(
        gate,
        "inspect_home_processes",
        lambda home, tracker=None, exclude_pids=frozenset(): gate.ProcessCensus(
            service_pids=(100,), ui_pids=(200,), supervisor_pids=(), zombie_pids=()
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
            "phase": "starting",
        },
    )
    with pytest.raises(gate.GateError, match="invariant_failed:"):
        gate.verify_post_step_invariants(
            avibe_home=avibe_home,
            api=gate.LoopbackApiClient(5123),
            expected_version="3.2.15",
            expected_repo_root=tmp_path,
            settle_timeout=0.05,
        )

    # Accepts actual SERVICE_PHASE_RUNNING ("running")
    monkeypatch.setattr(
        gate,
        "inspect_service_lock",
        lambda home: {
            "exists": True,
            "locked": True,
            "pid": 100,
            "avibe_version": "3.2.15",
            "phase": vibe_runtime.SERVICE_PHASE_RUNNING,
        },
    )
    ok = gate.verify_post_step_invariants(
        avibe_home=avibe_home,
        api=gate.LoopbackApiClient(5123),
        expected_version="3.2.15",
        expected_repo_root=tmp_path,
        settle_timeout=0.05,
    )
    assert ok["service_pid"] == 100 and ok["lock_held_by_service"] is True

    # Rejects two services even with valid running lock phase
    monkeypatch.setattr(
        gate,
        "inspect_home_processes",
        lambda home, tracker=None, exclude_pids=frozenset(): gate.ProcessCensus(
            service_pids=(100, 101), ui_pids=(200,), supervisor_pids=(), zombie_pids=()
        ),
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
