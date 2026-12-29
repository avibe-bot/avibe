#!/usr/bin/env python3
"""Hosted Linux & macOS benchmark for PR #6887 (device voice listener lifecycle).

Measures exact head 9fc36a0f72c4193bf16bb41387c9dd2906cc0466 against its merge
base on master (cfcb000d07313492034ba2a946bfd41bd65e3cd0) per Release lead 27078:

1. VOICE OFF (no device, default state):
   - 1a: 10 cycles each of start-to-ready and SIGTERM-to-process-exit (both versions)
   - 1b: stop while DB connection pool is held full (steady-state AND at startup right
         when #6887's restore_task wakes up to read voice_hardware_setting)
   - 1c: stop while SQLite is being written (continuous write storm AND held exclusive
         BEGIN IMMEDIATE writer transaction)
2. RESTART UNDER LOAD (handled by smoke_restart_prewarm_gate.py --runs 5 --skip-fault-scenarios).
3. VOICE ON with a stand-in listener child that ignores SIGTERM (candidate only):
   - 3a: pre-commit / startup stubborn child ignoring SIGTERM & startup_fd EOF:
         does the service still end in time AND leave no child process behind?
   - 3b: post-commit / live stubborn child ignoring SIGTERM & cooperative stop:
         measure service stop time and record whether committed child remains detached.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any
import urllib.request

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
import smoke_restart_prewarm_gate as gate


class BenchError(RuntimeError):
    pass


def _summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    p95_idx = min(n - 1, max(0, int(round(0.95 * (n - 1)))))
    return {
        "count": n,
        "min_s": round(ordered[0], 3),
        "median_s": round(float(statistics.median(ordered)), 3),
        "p95_s": round(ordered[p95_idx], 3),
        "max_s": round(ordered[-1], 3),
    }


def _uds_health_ok(sock_path: Path, timeout: float = 0.5) -> bool:
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall(b"GET /internal/health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            data = s.recv(512)
            return b" 200 " in data
    except OSError:
        return False


def _http_health_ok(port: int, timeout: float = 0.5) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _wait_for_service_ready(
    *,
    avibe_home: Path,
    ui_port: int,
    start_proc: subprocess.Popen[str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, list[int]]:
    sock_path = avibe_home / "state" / "dispatch.sock"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if start_proc is not None and start_proc.poll() is not None and start_proc.returncode != 0:
            out = (start_proc.stdout.read() if start_proc.stdout else "")[-400:]
            err = (start_proc.stderr.read() if start_proc.stderr else "")[-400:]
            raise BenchError(f"vibe_start_failed:rc={start_proc.returncode}:out={out}:err={err}")
        lock_state = gate.inspect_service_lock(avibe_home)
        if lock_state.get("locked") and lock_state.get("pid") and _http_health_ok(ui_port) and _uds_health_ok(sock_path):
            svc_pid = int(lock_state["pid"])
            snap = gate.inspect_home_processes(avibe_home)
            return svc_pid, list(snap.ui_pids)
        time.sleep(0.05)
    lock_state = gate.inspect_service_lock(avibe_home)
    out = err = ""
    if start_proc is not None and start_proc.poll() is not None:
        out = (start_proc.stdout.read() if start_proc.stdout else "")[-300:]
        err = (start_proc.stderr.read() if start_proc.stderr else "")[-300:]
    raise BenchError(
        f"service_ready_timeout:port={ui_port}:http={_http_health_ok(ui_port)}:"
        f"sock={sock_path.exists()}:uds={_uds_health_ok(sock_path)}:lock={lock_state}:"
        f"rc={start_proc.poll() if start_proc else None}:out={out}:err={err}"
    )


def _send_sigterm_and_time_exit(
    *,
    avibe_home: Path,
    service_pid: int,
    timeout: float = 35.0,
    stack_dump_path: Path | None = None,
    dump_at_s: tuple[float, ...] = (),
) -> dict[str, Any]:
    """Send SIGTERM directly to the service process and time its exit + lock release.

    `vibe start` spawns `vibe-ui` as a sibling process that `vibe stop` stops
    separately; once `service_pid` exits and releases `service.lock`, we stop
    any remaining `ui_pids` so the next cycle starts from a clean slate.
    """
    t0 = time.monotonic()
    try:
        os.kill(service_pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + timeout
    svc_exit_s: float | None = None
    lock_free_s: float | None = None
    pending_dumps = sorted(float(s) for s in dump_at_s)
    dumps_captured: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        now = time.monotonic()
        elapsed = now - t0
        if stack_dump_path is not None and pending_dumps and elapsed >= pending_dumps[0] and svc_exit_s is None:
            mark_s = pending_dumps.pop(0)
            prev_len = stack_dump_path.stat().st_size if stack_dump_path.is_file() else 0
            try:
                os.kill(service_pid, signal.SIGUSR1)
            except ProcessLookupError:
                pass
            time.sleep(0.35)
            chunk = ""
            if stack_dump_path.is_file():
                raw_dump = stack_dump_path.read_text(encoding="utf-8", errors="replace")
                chunk = raw_dump[prev_len:]
            dumps_captured.append({"at_s": round(elapsed, 2), "mark_s": mark_s, "stacks": chunk})
        if svc_exit_s is None:
            try:
                p = psutil.Process(service_pid)
                if p.status() == psutil.STATUS_ZOMBIE:
                    svc_exit_s = round(now - t0, 3)
            except psutil.NoSuchProcess:
                svc_exit_s = round(now - t0, 3)
        snap = gate.inspect_home_processes(avibe_home)
        lock_state = gate.inspect_service_lock(avibe_home)
        if (
            svc_exit_s is not None
            and not snap.service_pids
            and not snap.supervisor_pids
            and not snap.zombie_pids
            and not lock_state.get("locked")
        ):
            lock_free_s = round(now - t0, 3)
            # Cleanly stop sibling UI process(es) so the next cycle starts fresh.
            for upid in snap.ui_pids:
                try:
                    os.kill(upid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            ui_dl = time.monotonic() + 10.0
            while time.monotonic() < ui_dl:
                if not gate.inspect_home_processes(avibe_home).ui_pids:
                    break
                time.sleep(0.05)
            for upid in gate.inspect_home_processes(avibe_home).ui_pids:
                try:
                    os.kill(upid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return {
                "ok": True,
                "service_exit_s": svc_exit_s,
                "all_exit_s": lock_free_s,
                "leftover_service_pids": [],
                "leftover_supervisor_pids": [],
                "lock_still_locked": False,
                **({"stack_dumps": dumps_captured} if dumps_captured else {}),
            }
        time.sleep(0.02)

    snap = gate.inspect_home_processes(avibe_home)
    lock_state = gate.inspect_service_lock(avibe_home)
    return {
        "ok": False,
        "service_exit_s": svc_exit_s,
        "all_exit_s": lock_free_s,
        "timeout_s": timeout,
        "leftover_service_pids": list(snap.service_pids),
        "leftover_ui_pids": list(snap.ui_pids),
        "leftover_supervisor_pids": list(snap.supervisor_pids),
        "lock_still_locked": bool(lock_state.get("locked")),
        **({"stack_dumps": dumps_captured} if dumps_captured else {}),
    }


def _start_vibe(
    *,
    python_exe: Path,
    repo_root: Path,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None,
    extra_env: dict[str, str] | None = None,
    prepend_pythonpath: Path | None = None,
) -> subprocess.Popen[str]:
    env = gate.build_isolated_env(
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
    )
    if prepend_pythonpath is not None:
        env["PYTHONPATH"] = f"{prepend_pythonpath}{os.pathsep}{env['PYTHONPATH']}"
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [str(python_exe), "-m", "vibe", "start"],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _write_pool_hold_sitecustomize(hook_dir: Path) -> None:
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "sitecustomize.py").write_text(
        textwrap.dedent(
            """\
            import faulthandler, json, os, signal, sys, threading, time
            from pathlib import Path

            _MODE = os.environ.get("AVIBE_BENCH_POOL_MODE", "")
            _TRIGGER = os.environ.get("AVIBE_BENCH_POOL_TRIGGER", "")
            _READY = os.environ.get("AVIBE_BENCH_POOL_READY", "")
            _SOCK = os.environ.get("AVIBE_BENCH_SOCK_PATH", "")
            _STACK_DUMP = os.environ.get("AVIBE_BENCH_STACK_DUMP", "")
            _HELD = []
            _STACK_FH = None

            def _is_service_proc() -> bool:
                joined = " ".join(sys.argv)
                return (
                    "vibe.service_main" in joined
                    or "/main.py" in joined
                    or " main.py" in joined
                    or (len(sys.argv) >= 1 and os.path.basename(sys.argv[0]) == "main.py")
                )

            if _STACK_DUMP and _is_service_proc():
                try:
                    _STACK_FH = open(_STACK_DUMP, "a", encoding="utf-8", buffering=1)
                    faulthandler.register(signal.SIGUSR1, file=_STACK_FH, all_threads=True, chain=False)
                except Exception:
                    pass

            def _hold_all() -> None:
                from storage.db import get_cached_sqlite_engine
                eng = get_cached_sqlite_engine()
                total = int(eng.pool.size()) + max(0, int(getattr(eng.pool, "_max_overflow", 0)))
                for _ in range(total):
                    _HELD.append(eng.connect())
                payload = {
                    "pid": os.getpid(),
                    "mode": _MODE,
                    "checkedout": int(eng.pool.checkedout()),
                    "total": total,
                    "ts": time.time(),
                }
                tmp = Path(_READY + ".tmp")
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp, _READY)

            if _MODE and _READY and _is_service_proc():
                def _watcher() -> None:
                    if _MODE == "steady":
                        while not os.path.exists(_TRIGGER):
                            time.sleep(0.02)
                        _hold_all()
                    elif _MODE == "startup":
                        # Hold right as dispatch.sock appears (exact window restore_task wakes up).
                        while not os.path.exists(_SOCK):
                            time.sleep(0.005)
                        _hold_all()
                threading.Thread(target=_watcher, name="bench-pool-holder", daemon=True).start()
            """
        ),
        encoding="utf-8",
    )


def _setup_case(
    *,
    work_root: Path,
    case_name: str,
    python_exe: Path,
    repo_root: Path,
    avault_bin: Path,
    manifest_path: str,
) -> tuple[Path, Path, Path, Path, int]:
    # Keep path short so AF_UNIX dispatch.sock stays well under macOS 104-byte limit.
    base = Path(tempfile.mkdtemp(prefix=f"b6887-{case_name}-", dir=str(work_root)))
    avibe_home = base / "ah"
    runner_home = base / "rh"
    avault_store = runner_home / "avault-store"
    tmp_dir = base / "t"
    for d in (avibe_home, runner_home, avault_store, tmp_dir):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged_avault = gate.stage_avault_binary(avault_bin=avault_bin, runner_home=runner_home)
    gate.seed_engine_archive_cache(avibe_home=avibe_home, manifest_path=Path(manifest_path))
    ui_port = gate.allocate_loopback_port()
    gate.seed_home_config(
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        ui_port=ui_port,
        manifest_path=manifest_path,
        avault_path=staged_avault,
    )
    return base, avibe_home, runner_home, tmp_dir, ui_port


def _cleanup_case(
    *,
    base: Path,
    avibe_home: Path,
    python_exe: Path,
    repo_root: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str,
) -> None:
    try:
        gate.cleanup_home_processes(
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
        )
    finally:
        shutil.rmtree(base, ignore_errors=True)


def run_voice_off_suite(args: argparse.Namespace) -> dict[str, Any]:
    repo_root = Path(args.repo_root).resolve()
    python_exe = gate.normalize_python_path(args.python)
    avault_bin = Path(args.avault_bin).resolve()
    manifest_path = os.environ["VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"]
    work_root = Path(args.work_root).resolve() if args.work_root else Path(tempfile.gettempdir())
    work_root.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {
        "schema_version": 1,
        "mode": "voice_off",
        "label": args.label,
        "platform": sys.platform,
        "arch": platform.machine(),
        "ok": False,
        "error": None,
        "start_stop_cycles": [],
        "start_to_ready_summary": {},
        "stop_signal_to_exit_summary": {},
        "stop_full_pool_steady": None,
        "stop_full_pool_startup": None,
        "stop_sqlite_write_storm": None,
        "stop_sqlite_held_exclusive": None,
    }

    base, avibe_home, runner_home, tmp_dir, ui_port = _setup_case(
        work_root=work_root,
        case_name=f"voff-{args.label[:4]}",
        python_exe=python_exe,
        repo_root=repo_root,
        avault_bin=avault_bin,
        manifest_path=manifest_path,
    )
    try:
        # Warmup once so DB migrations & model-hub engine extraction aren't counted in cycle 1.
        print(f"[{args.label}] warmup start/stop (Voice OFF)...", flush=True)
        p_warm = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, start_proc=p_warm, timeout=90.0)
        p_warm.wait(timeout=30.0)
        warm_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=35.0)
        if not warm_stop["ok"]:
            raise BenchError(f"warmup_stop_failed:{warm_stop}")

        # 1a: N cycles of start -> ready and SIGTERM -> process exit (Voice OFF)
        start_vals: list[float] = []
        stop_vals: list[float] = []
        for idx in range(1, args.cycles + 1):
            t_start = time.monotonic()
            proc = _start_vibe(
                python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )
            svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=60.0)
            start_s = round(time.monotonic() - t_start, 3)
            try:
                proc.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
            # Let startup restore_task (on candidate) settle or run cleanly; test immediate stop on odd cycles, settled on even.
            if idx % 2 == 0:
                time.sleep(0.25)
            stop_res = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=35.0)
            if not stop_res["ok"]:
                raise BenchError(f"cycle_{idx}_stop_failed:{stop_res}")
            start_vals.append(start_s)
            stop_vals.append(float(stop_res["service_exit_s"]))
            result["start_stop_cycles"].append({
                "cycle": idx,
                "start_to_ready_s": start_s,
                "service_exit_s": stop_res["service_exit_s"],
                "all_exit_s": stop_res["all_exit_s"],
            })
            print(
                f"[{args.label}] voice-off {idx}/{args.cycles}: start={start_s:.3f}s "
                f"sigterm_to_exit={stop_res['service_exit_s']:.3f}s (all={stop_res['all_exit_s']:.3f}s)",
                flush=True,
            )
        result["start_to_ready_summary"] = _summarize(start_vals)
        result["stop_signal_to_exit_summary"] = _summarize(stop_vals)

        # 1b-steady: Stop while DB connection pool is held 100% full (steady state)
        hook_dir = base / "pool_hook"
        _write_pool_hold_sitecustomize(hook_dir)
        trig_steady = base / "hold-steady.trigger"
        ready_steady = base / "hold-steady.ready"
        p_st = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            prepend_pythonpath=hook_dir,
            extra_env={
                "AVIBE_BENCH_POOL_MODE": "steady",
                "AVIBE_BENCH_POOL_TRIGGER": str(trig_steady),
                "AVIBE_BENCH_POOL_READY": str(ready_steady),
            },
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=60.0)
        p_st.wait(timeout=15.0)
        trig_steady.write_text("go", encoding="utf-8")
        dl = time.monotonic() + 15.0
        while not ready_steady.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        if not ready_steady.exists():
            raise BenchError("full_pool_steady_hook_did_not_arm")
        pool_info = json.loads(ready_steady.read_text(encoding="utf-8"))
        st_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=45.0)
        result["stop_full_pool_steady"] = {"pool": pool_info, **st_stop}
        print(
            f"[{args.label}] stop_full_pool_steady: ok={st_stop['ok']} "
            f"checkedout={pool_info['checkedout']}/{pool_info['total']} "
            f"exit={st_stop['service_exit_s']}s",
            flush=True,
        )
        if not st_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        # 1b-startup: Stop while DB pool is held 100% full RIGHT AT STARTUP (blocking #6887 restore_task!)
        ready_startup = base / "hold-startup.ready"
        sock_path = avibe_home / "state" / "dispatch.sock"
        p_su = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            prepend_pythonpath=hook_dir,
            extra_env={
                "AVIBE_BENCH_POOL_MODE": "startup",
                "AVIBE_BENCH_POOL_READY": str(ready_startup),
                "AVIBE_BENCH_SOCK_PATH": str(sock_path),
            },
        )
        dl = time.monotonic() + 45.0
        while not ready_startup.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        if not ready_startup.exists():
            raise BenchError("full_pool_startup_hook_did_not_arm")
        pool_su_info = json.loads(ready_startup.read_text(encoding="utf-8"))
        # Brief 150ms pause so restore_task actually enters engine.connect() behind the saturated pool!
        time.sleep(0.15)
        svc_pid_su = int(pool_su_info["pid"])
        su_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid_su, timeout=45.0)
        try:
            p_su.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            p_su.kill()
            p_su.wait(timeout=5.0)
        result["stop_full_pool_startup"] = {"pool": pool_su_info, **su_stop}
        print(
            f"[{args.label}] stop_full_pool_startup: ok={su_stop['ok']} "
            f"checkedout={pool_su_info['checkedout']}/{pool_su_info['total']} "
            f"exit={su_stop['service_exit_s']}s",
            flush=True,
        )
        if not su_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        # 1c-storm: Stop while SQLite is under continuous external write storm
        db_path = avibe_home / "state" / "vibe.sqlite"
        if not db_path.is_file():
            raise BenchError(f"sqlite_db_missing:{db_path}")
        p_ws = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=60.0)
        p_ws.wait(timeout=15.0)
        storm_code = textwrap.dedent(
            """\
            import sqlite3, sys, time
            db = sqlite3.connect(sys.argv[1], timeout=30.0)
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("CREATE TABLE IF NOT EXISTS _bench_storm (k TEXT PRIMARY KEY, v TEXT)")
            db.commit()
            print("STORM_READY", flush=True)
            i = 0
            while True:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("INSERT OR REPLACE INTO _bench_storm(k, v) VALUES ('k', ?)", (f"{i}-" + "x"*2048,))
                    db.commit()
                    i += 1
                except sqlite3.OperationalError:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    time.sleep(0.005)
            """
        )
        storm_proc = subprocess.Popen(
            [str(python_exe), "-c", storm_code, str(db_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            line = storm_proc.stdout.readline().strip() if storm_proc.stdout else ""
            if line != "STORM_READY":
                raise BenchError(f"storm_writer_failed:{line}")
            time.sleep(0.2)
            ws_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=35.0)
        finally:
            storm_proc.terminate()
            try:
                storm_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                storm_proc.kill()
                storm_proc.wait(timeout=5.0)
        result["stop_sqlite_write_storm"] = ws_stop
        print(
            f"[{args.label}] stop_sqlite_write_storm: ok={ws_stop['ok']} exit={ws_stop['service_exit_s']}s",
            flush=True,
        )
        if not ws_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        # 1c-held-writer: Stop while an external SQLite process holds an open BEGIN IMMEDIATE writer lock!
        p_hw = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, start_proc=p_hw, timeout=60.0)
        p_hw.wait(timeout=15.0)
        hold_writer_code = textwrap.dedent(
            """\
            import sqlite3, sys
            db = sqlite3.connect(sys.argv[1], timeout=30.0)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO _bench_storm(k, v) VALUES ('held', 'locked')")
            print("WRITER_HELD", flush=True)
            sys.stdin.read()
            db.rollback()
            """
        )
        hw_proc = subprocess.Popen(
            [str(python_exe), "-c", hold_writer_code, str(db_path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            line = hw_proc.stdout.readline().strip() if hw_proc.stdout else ""
            if line != "WRITER_HELD":
                raise BenchError(f"held_writer_failed:{line}")
            hw_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=45.0)
        finally:
            try:
                hw_proc.communicate(input="done\n", timeout=5.0)
            except Exception:
                hw_proc.kill()
                hw_proc.wait(timeout=5.0)
        result["stop_sqlite_held_exclusive"] = hw_stop
        print(
            f"[{args.label}] stop_sqlite_held_exclusive: ok={hw_stop['ok']} exit={hw_stop['service_exit_s']}s",
            flush=True,
        )
        if not hw_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        result["ok"] = True
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}:{str(exc)[:300]}"
        raise
    finally:
        if args.evidence_path:
            out = Path(args.evidence_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _cleanup_case(
            base=base, avibe_home=avibe_home, python_exe=python_exe,
            repo_root=repo_root, runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )


def _write_stubborn_voice_plugin(plugin_dir: Path, *, mode: str, marker_path: Path, repo_root: Path) -> None:
    """Create a stand-in avibe_device plugin that spawns a REAL OS child ignoring SIGTERM."""
    pkg = plugin_dir / "avibe_device"
    pkg.mkdir(parents=True, exist_ok=True)
    child_script = plugin_dir / "stubborn_child.py"
    child_script.write_text(
        textwrap.dedent(
            """\
            import fcntl, json, os, signal, socket, sys, time
            from pathlib import Path

            # Explicitly ignore SIGTERM to test whether Avibe stops promptly and leaves no child behind.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

            mode = sys.argv[1]
            root = Path(sys.argv[2])
            startup_fd = int(sys.argv[3])
            marker_path = Path(sys.argv[4])
            repo_root = sys.argv[5]
            sys.path.insert(0, repo_root)

            root.mkdir(parents=True, exist_ok=True)
            gate_sock = socket.fromfd(startup_fd, socket.AF_UNIX, socket.SOCK_STREAM)
            os.close(startup_fd)
            gate_sock.settimeout(5.0)
            go = gate_sock.recv(1)
            if go != b"S":
                sys.exit(2)

            if mode == "precommit_stubborn":
                # Record PID and intentionally stall BEFORE committing (ignoring SIGTERM AND EOF!).
                marker_path.write_text(json.dumps({"pid": os.getpid(), "mode": mode, "committed": False}), encoding="utf-8")
                while True:
                    time.sleep(0.5)

            elif mode == "committed_stubborn":
                from vibe.runtime import process_start_token
                lock_fh = open(root / "serve.lock", "a+")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                nonce = "bench-nonce-6887"
                token = process_start_token(os.getpid())
                (root / "listener.json").write_text(
                    json.dumps({"pid": os.getpid(), "start_token": token, "nonce": nonce}),
                    encoding="utf-8",
                )
                # Wait for commit byte 'C', reply 'A', then ignore SIGTERM forever.
                commit = gate_sock.recv(1)
                if commit != b"C":
                    sys.exit(3)
                gate_sock.sendall(b"A")
                gate_sock.close()
                marker_path.write_text(json.dumps({"pid": os.getpid(), "mode": mode, "committed": True}), encoding="utf-8")
                while True:
                    time.sleep(0.5)
            """
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "v2_server.py").write_text(
        textwrap.dedent(
            """\
            import fcntl, json
            from pathlib import Path
            import psutil

            def lease_held(root: Path) -> bool:
                p = Path(root) / "serve.lock"
                if not p.exists():
                    return False
                try:
                    with open(p, "a+") as fh:
                        try:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                            return False
                        except BlockingIOError:
                            return True
                except OSError:
                    return False

            def verified_listener(root: Path, allow_legacy: bool = False):
                p = Path(root) / "listener.json"
                if not p.is_file():
                    return None
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    pid = int(data["pid"])
                    if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                        return None
                    return data
                except Exception:
                    return None

            def cooperative_stop_v2(root: Path, *, source: str = "service", timeout: float = 8.0,
                                    deadline=None, cancelled=None) -> None:
                return None
            """
        ),
        encoding="utf-8",
    )
    (pkg / "v2_service.py").write_text(
        textwrap.dedent(
            f"""\
            import subprocess, sys
            from pathlib import Path

            API_VERSION = 2
            SESSION_BINDING_VERSION = 1
            OPERATIONS = ("status", "start", "stop", "bind", "target", "unpair", "reset")

            def status(root: Path, *, deadline=None, cancelled=None):
                return {{"state": "ready", "paired": True, "binding": {{"confirmed_at": "2026-12-29T00:00:00Z"}}, "listener": None}}

            def launch(root: Path, *, bind: str, port: int, source: str = "runtime",
                       deadline=None, cancelled=None, startup_fd: int | None = None):
                return subprocess.Popen(
                    [sys.executable, {str(child_script)!r}, {mode!r}, str(root), str(startup_fd),
                     {str(marker_path)!r}, {str(repo_root)!r}],
                    pass_fds=(startup_fd,) if startup_fd is not None else (),
                    start_new_session=True,
                )
            """
        ),
        encoding="utf-8",
    )
    # Also ensure lan_address() returns 127.0.0.1 if runner lacks RFC1918 NIC.
    (plugin_dir / "sitecustomize.py").write_text(
        textwrap.dedent(
            """\
            try:
                from vibe import voicebox_settings as _vs
                _orig_lan = _vs.lan_address
                def _lan_or_loopback():
                    return _orig_lan() or "127.0.0.1"
                _vs.lan_address = _lan_or_loopback
            except Exception:
                pass
            """
        ),
        encoding="utf-8",
    )


def _run_one_stubborn_voice_case(
    *,
    work_root: Path,
    case_mode: str,
    python_exe: Path,
    repo_root: Path,
    avault_bin: Path,
    manifest_path: str,
) -> dict[str, Any]:
    base, avibe_home, runner_home, tmp_dir, ui_port = _setup_case(
        work_root=work_root,
        case_name=f"von-{case_mode[:6]}",
        python_exe=python_exe,
        repo_root=repo_root,
        avault_bin=avault_bin,
        manifest_path=manifest_path,
    )
    child_pid: int | None = None
    try:
        # Step 1: initial start/stop so DB + schema exist cleanly.
        p0 = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )
        svc_pid0, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=90.0)
        p0.wait(timeout=30.0)
        s0 = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid0, timeout=35.0)
        if not s0["ok"]:
            raise BenchError(f"voice_on_seed_stop_failed:{s0}")

        # Step 2: Enable Voice ON + desired_running=True + codec current.json inside isolated AVIBE_HOME.
        env_seed = gate.build_isolated_env(
            avibe_home=avibe_home, runner_home=runner_home, tmp_dir=tmp_dir,
            repo_root=repo_root, manifest_path=manifest_path,
        )
        seed_code = textwrap.dedent(
            """\
            from core import voice_codec_runtime
            from storage import voice_hardware_setting as intent
            from storage.db import get_cached_sqlite_engine
            from vibe.voicebox_settings import DEFAULT_MODEL
            with get_cached_sqlite_engine().begin() as conn:
                intent.set_enabled(conn, True)
                intent.set_desired_running(conn, DEFAULT_MODEL, True)
            rt_dir = voice_codec_runtime.manager().runtime_dir
            rt_dir.mkdir(parents=True, exist_ok=True)
            (rt_dir / "current.json").write_text('{"stub": true}', encoding="utf-8")
            """
        )
        cp = subprocess.run(
            [str(python_exe), "-c", seed_code],
            cwd=str(repo_root), env=env_seed, capture_output=True, text=True, timeout=30.0,
        )
        if cp.returncode != 0:
            raise BenchError(f"voice_on_seed_failed:{cp.stderr[-300:]}")

        # Step 3: Stage stand-in avibe_device plugin spawning stubborn SIGTERM-ignoring child.
        plugin_dir = base / "stub_plugin"
        marker_path = base / "child_marker.json"
        _write_stubborn_voice_plugin(plugin_dir, mode=case_mode, marker_path=marker_path, repo_root=repo_root)

        p1 = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            prepend_pythonpath=plugin_dir,
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=60.0)
        try:
            p1.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            p1.kill()
            p1.wait(timeout=5.0)

        # Wait until our stubborn stand-in child is actually spawned (and committed in 3b).
        dl = time.monotonic() + 15.0
        while not marker_path.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        if not marker_path.exists():
            # Include tail of service log for diagnosis!
            log_tail = ""
            log_file = avibe_home / "logs" / "vibe.log"
            if log_file.is_file():
                log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-800:]
            raise BenchError(f"stubborn_child_not_spawned:{case_mode}:{log_tail}")
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        child_pid = int(marker["pid"])
        child_alive_before = psutil.pid_exists(child_pid) and psutil.Process(child_pid).status() != psutil.STATUS_ZOMBIE
        if case_mode == "committed_stubborn":
            # Give parent commit registration 200ms to finish cleanly.
            time.sleep(0.2)

        # Step 4: Send SIGTERM to vibe service and observe BOTH service exit AND stubborn child fate!
        t_sig = time.monotonic()
        stop_res = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=35.0)
        child_alive_immediately = psutil.pid_exists(child_pid) and psutil.Process(child_pid).status() != psutil.STATUS_ZOMBIE

        # Wait up to 3.0s to see if child exits on its own or remains an orphan.
        child_exit_s: float | None = None
        if not child_alive_immediately:
            child_exit_s = stop_res["service_exit_s"]
        else:
            dl_c = time.monotonic() + 3.0
            while time.monotonic() < dl_c:
                if not psutil.pid_exists(child_pid) or psutil.Process(child_pid).status() == psutil.STATUS_ZOMBIE:
                    child_exit_s = round(time.monotonic() - t_sig, 3)
                    break
                time.sleep(0.05)
        child_alive_after_3s = psutil.pid_exists(child_pid) and psutil.Process(child_pid).status() != psutil.STATUS_ZOMBIE

        return {
            "case": case_mode,
            "child_pid": child_pid,
            "child_committed": bool(marker.get("committed")),
            "child_alive_before_stop": child_alive_before,
            "service_stop_ok": bool(stop_res["ok"]),
            "service_exit_s": stop_res["service_exit_s"],
            "all_home_exit_s": stop_res["all_exit_s"],
            "child_alive_immediately_after_service_exit": child_alive_immediately,
            "child_alive_after_3s": child_alive_after_3s,
            "child_exit_s": child_exit_s,
            "orphan_left_behind": child_alive_after_3s,
        }
    finally:
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        _cleanup_case(
            base=base, avibe_home=avibe_home, python_exe=python_exe,
            repo_root=repo_root, runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )


def run_voice_on_stubborn_suite(args: argparse.Namespace) -> dict[str, Any]:
    repo_root = Path(args.repo_root).resolve()
    python_exe = gate.normalize_python_path(args.python)
    avault_bin = Path(args.avault_bin).resolve()
    manifest_path = os.environ["VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"]
    work_root = Path(args.work_root).resolve() if args.work_root else Path(tempfile.gettempdir())
    work_root.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {
        "schema_version": 1,
        "mode": "voice_on_stubborn",
        "label": args.label,
        "platform": sys.platform,
        "arch": platform.machine(),
        "ok": False,
        "error": None,
        "case_3a_precommit_stubborn": None,
        "case_3b_committed_stubborn": None,
    }
    try:
        c3a = _run_one_stubborn_voice_case(
            work_root=work_root, case_mode="precommit_stubborn",
            python_exe=python_exe, repo_root=repo_root, avault_bin=avault_bin, manifest_path=manifest_path,
        )
        result["case_3a_precommit_stubborn"] = c3a
        print(f"[{args.label}] case_3a_precommit_stubborn: {json.dumps(c3a)}", flush=True)

        c3b = _run_one_stubborn_voice_case(
            work_root=work_root, case_mode="committed_stubborn",
            python_exe=python_exe, repo_root=repo_root, avault_bin=avault_bin, manifest_path=manifest_path,
        )
        result["case_3b_committed_stubborn"] = c3b
        print(f"[{args.label}] case_3b_committed_stubborn: {json.dumps(c3b)}", flush=True)

        # Record factual result without masking an orphan in 3a (service must exit cleanly AND 3a must not leak!).
        result["ok"] = bool(
            c3a["service_stop_ok"]
            and not c3a["orphan_left_behind"]
            and c3b["service_stop_ok"]
        )
        if not result["ok"]:
            result["error"] = (
                f"stubborn_child_check_failed:3a_stop={c3a['service_stop_ok']}:"
                f"3a_orphan={c3a['orphan_left_behind']}:3b_stop={c3b['service_stop_ok']}"
            )
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}:{str(exc)[:300]}"
        raise
    finally:
        if args.evidence_path:
            out = Path(args.evidence_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_full_pool_stacks_suite(args: argparse.Namespace) -> dict[str, Any]:
    """Capture 30s & 65s C-level faulthandler thread stacks for full-pool SIGTERM shutdown."""
    repo_root = Path(args.repo_root).resolve()
    python_exe = gate.normalize_python_path(args.python)
    avault_bin = Path(args.avault_bin).resolve()
    manifest_path = os.environ["VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"]
    work_root = Path(args.work_root).resolve() if args.work_root else Path(tempfile.gettempdir())
    work_root.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {
        "schema_version": 1,
        "mode": "full_pool_stacks",
        "label": args.label,
        "platform": sys.platform,
        "arch": platform.machine(),
        "ok": False,
        "error": None,
        "stop_full_pool_steady": None,
        "stop_full_pool_startup": None,
    }
    base, avibe_home, runner_home, tmp_dir, ui_port = _setup_case(
        work_root=work_root,
        case_name=f"fps-{args.label[:4]}",
        python_exe=python_exe,
        repo_root=repo_root,
        avault_bin=avault_bin,
        manifest_path=manifest_path,
    )
    try:
        # Warmup once so DB & engine exist cleanly.
        p_warm = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, start_proc=p_warm, timeout=90.0)
        p_warm.wait(timeout=30.0)
        warm_stop = _send_sigterm_and_time_exit(avibe_home=avibe_home, service_pid=svc_pid, timeout=35.0)
        if not warm_stop["ok"]:
            raise BenchError(f"warmup_stop_failed:{warm_stop}")

        hook_dir = base / "pool_hook"
        _write_pool_hold_sitecustomize(hook_dir)

        def _read_log_tail(max_lines: int = 80) -> str:
            lp = avibe_home / "logs" / "vibe_remote.log"
            if not lp.is_file():
                return ""
            return "\n".join(lp.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:])

        # 1. Steady-state full pool (20/20 permanently held) — wait up to 75s, dump stacks at 30s & 65s.
        trig_steady = base / "hold-steady.trigger"
        ready_steady = base / "hold-steady.ready"
        dump_steady = base / "stacks-steady.txt"
        p_st = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            prepend_pythonpath=hook_dir,
            extra_env={
                "AVIBE_BENCH_POOL_MODE": "steady",
                "AVIBE_BENCH_POOL_TRIGGER": str(trig_steady),
                "AVIBE_BENCH_POOL_READY": str(ready_steady),
                "AVIBE_BENCH_STACK_DUMP": str(dump_steady),
            },
        )
        svc_pid, _ = _wait_for_service_ready(avibe_home=avibe_home, ui_port=ui_port, timeout=60.0)
        p_st.wait(timeout=15.0)
        trig_steady.write_text("go", encoding="utf-8")
        dl = time.monotonic() + 15.0
        while not ready_steady.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        if not ready_steady.exists():
            raise BenchError("full_pool_steady_hook_did_not_arm")
        pool_info = json.loads(ready_steady.read_text(encoding="utf-8"))
        st_stop = _send_sigterm_and_time_exit(
            avibe_home=avibe_home,
            service_pid=svc_pid,
            timeout=75.0,
            stack_dump_path=dump_steady,
            dump_at_s=(30.0, 65.0),
        )
        result["stop_full_pool_steady"] = {
            "pool": pool_info,
            **st_stop,
            "vibe_remote_log_tail": _read_log_tail(80),
        }
        print(
            f"[{args.label}] full_pool_steady: ok={st_stop['ok']} exit={st_stop['service_exit_s']}s "
            f"dumps={len(st_stop.get('stack_dumps') or [])}",
            flush=True,
        )
        if not st_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        # 2. Startup full pool (20/20 held as dispatch.sock appears) — wait up to 75s, dump stacks at 30s & 65s.
        ready_startup = base / "hold-startup.ready"
        dump_startup = base / "stacks-startup.txt"
        sock_path = avibe_home / "state" / "dispatch.sock"
        p_su = _start_vibe(
            python_exe=python_exe, repo_root=repo_root, avibe_home=avibe_home,
            runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            prepend_pythonpath=hook_dir,
            extra_env={
                "AVIBE_BENCH_POOL_MODE": "startup",
                "AVIBE_BENCH_POOL_READY": str(ready_startup),
                "AVIBE_BENCH_SOCK_PATH": str(sock_path),
                "AVIBE_BENCH_STACK_DUMP": str(dump_startup),
            },
        )
        dl = time.monotonic() + 45.0
        while not ready_startup.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        if not ready_startup.exists():
            raise BenchError("full_pool_startup_hook_did_not_arm")
        pool_su_info = json.loads(ready_startup.read_text(encoding="utf-8"))
        time.sleep(0.15)
        svc_pid_su = int(pool_su_info["pid"])
        su_stop = _send_sigterm_and_time_exit(
            avibe_home=avibe_home,
            service_pid=svc_pid_su,
            timeout=75.0,
            stack_dump_path=dump_startup,
            dump_at_s=(30.0, 65.0),
        )
        try:
            p_su.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            p_su.kill()
            p_su.wait(timeout=5.0)
        result["stop_full_pool_startup"] = {
            "pool": pool_su_info,
            **su_stop,
            "vibe_remote_log_tail": _read_log_tail(80),
        }
        print(
            f"[{args.label}] full_pool_startup: ok={su_stop['ok']} exit={su_stop['service_exit_s']}s "
            f"dumps={len(su_stop.get('stack_dumps') or [])}",
            flush=True,
        )
        if not su_stop["ok"]:
            gate.cleanup_home_processes(
                avibe_home=avibe_home, python_exe=python_exe, repo_root=repo_root,
                runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
            )

        result["ok"] = True
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}:{str(exc)[:300]}"
        raise
    finally:
        if args.evidence_path:
            out = Path(args.evidence_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _cleanup_case(
            base=base, avibe_home=avibe_home, python_exe=python_exe,
            repo_root=repo_root, runner_home=runner_home, tmp_dir=tmp_dir, manifest_path=manifest_path,
        )


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=("voice-off", "voice-on-stubborn", "full-pool-stacks"), required=True)
    p.add_argument("--repo-root", required=True)
    p.add_argument("--python", required=True)
    p.add_argument("--avault-bin", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--cycles", type=int, default=10)
    p.add_argument("--work-root", default=None)
    p.add_argument("--evidence-path", required=True)
    args = p.parse_args()

    try:
        if args.mode == "voice-off":
            res = run_voice_off_suite(args)
        elif args.mode == "full-pool-stacks":
            res = run_full_pool_stacks_suite(args)
        else:
            res = run_voice_on_stubborn_suite(args)
        return 0 if res.get("ok") else 2
    except Exception as exc:
        print(f"BENCH_6887_FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
