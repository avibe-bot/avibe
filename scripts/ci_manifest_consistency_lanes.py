"""Run manifest-consistency pytest contract files across a parallel worker pool.

The hosted ``ubuntu-latest`` runner supplies four vCPUs, while the 15
``manifest-consistency`` contract pytest files are independent read-only or
tmp_path-isolated test modules that previously ran serially in one process
(~125s). Running one isolated pytest subprocess per target across a bounded
work-stealing pool ordered longest-first (LPT) cuts wall-clock time ~3.5x while
preserving every test, ``-k`` filter, and fail-closed guarantee.

Every target is fail-closed:
- missing or duplicate targets fail before execution;
- non-zero pytest exit code (including exit code 5 for no tests collected) fails
  the run;
- a target reporting zero passing tests fails the run;
- optional ``--fail-on-skip`` fails if any target reports skipped tests;
- each target runs with its own isolated ``TMPDIR``, ``--basetemp``, disabled
  ``cacheprovider`` (avoiding ``.pytest_cache`` write races), and unique
  ``--junitxml`` path when ``AVIBE_CI_JUNIT_DIR`` is set;
- ``SIGINT``/``SIGTERM`` cancels pending work and terminates active child
  process groups cleanly before cleanup.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SUMMARY_LINE_RE = re.compile(r"\bin\s+[0-9]+(?:\.[0-9]+)?s(?:\s+\([0-9:]+\))?\s*$")
PASSED_COUNT_RE = re.compile(r"(?:^|\s|,)([0-9]+) passed\b")
SKIPPED_COUNT_RE = re.compile(r"(?:^|\s|,)([0-9]+) skipped\b")
DESELECTED_COUNT_RE = re.compile(r"(?:^|\s|,)([0-9]+) deselected\b")

DEFAULT_TIMINGS_PATH = Path("scripts/ci_unit_test_timings.json")
WORKERS_ENV = "AVIBE_MANIFEST_CONSISTENCY_WORKERS"
STOP_GRACE_SECONDS = 3.0


@dataclass(frozen=True)
class _TargetUnit:
    index: int
    target: str
    weight: float


@dataclass(frozen=True)
class _UnitResult:
    unit: _TargetUnit
    exit_code: int
    duration_seconds: float
    passed_count: int
    skipped_count: int
    deselected_count: int
    failure_reason: str | None
    output: str


def _default_workers() -> int:
    raw = os.environ.get(WORKERS_ENV, "").strip()
    if raw:
        if not raw.isdigit() or int(raw) < 1:
            raise ValueError(f"{WORKERS_ENV} must be a positive integer, got: {raw!r}")
        return int(raw)
    return min(4, max(1, os.cpu_count() or 1))


def load_timing_weights(path: Path = DEFAULT_TIMINGS_PATH) -> dict[str, float]:
    """Load optional per-file duration hints for LPT scheduling order."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    durations = payload.get("durations_seconds", payload) if isinstance(payload, dict) else {}
    if not isinstance(durations, dict):
        return {}
    weights: dict[str, float] = {}
    for key, value in durations.items():
        if not isinstance(key, str) or isinstance(value, bool):
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric >= 0:
            weights[key] = numeric
    return weights


def _target_file_part(target: str) -> str:
    return target.split("::", 1)[0]


def plan_target_units(
    targets: list[str],
    *,
    weights: dict[str, float] | None = None,
    cwd: Path | None = None,
) -> list[_TargetUnit]:
    """Validate targets and order them longest-first (LPT) with deterministic tie-breaking."""
    if not targets:
        raise ValueError("At least one pytest target is required")
    seen: set[str] = set()
    base = cwd or Path.cwd()
    timing_map = weights or {}
    units: list[_TargetUnit] = []
    for index, raw_target in enumerate(targets):
        target = raw_target.strip()
        if not target:
            raise ValueError("Empty pytest target is not allowed")
        if target in seen:
            raise ValueError(f"Duplicate pytest target: {target}")
        seen.add(target)
        file_part = _target_file_part(target)
        if not (base / file_part).exists():
            raise ValueError(f"Pytest target does not exist: {target}")
        weight = timing_map.get(target, timing_map.get(file_part, 1.0))
        units.append(_TargetUnit(index=index, target=target, weight=weight))
    return sorted(units, key=lambda unit: (-unit.weight, unit.index))


def parse_pytest_counts(output: str) -> tuple[int, int, int]:
    """Extract ``(passed, skipped, deselected)`` from the pytest summary line."""
    clean = ANSI_ESCAPE.sub("", output)
    summary_line = ""
    for line in reversed(clean.splitlines()):
        stripped = line.strip().strip("=").strip()
        if stripped and SUMMARY_LINE_RE.search(stripped):
            summary_line = stripped
            break
    if not summary_line:
        return 0, 0, 0
    passed_match = PASSED_COUNT_RE.search(summary_line)
    skipped_match = SKIPPED_COUNT_RE.search(summary_line)
    deselected_match = DESELECTED_COUNT_RE.search(summary_line)
    passed = int(passed_match.group(1)) if passed_match else 0
    skipped = int(skipped_match.group(1)) if skipped_match else 0
    deselected = int(deselected_match.group(1)) if deselected_match else 0
    return passed, skipped, deselected


def _signal_process_group(proc: subprocess.Popen[bytes], *, hard: bool) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
        elif hard:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def _run_one_target(
    unit: _TargetUnit,
    *,
    python_exe: str,
    k_expr: str | None,
    fail_on_skip: bool,
    junit_dir: Path | None,
    active_procs: set[subprocess.Popen[bytes]],
    procs_lock: threading.Lock,
    cancel_event: threading.Event,
) -> _UnitResult:
    started = time.monotonic()
    unit_root = Path(tempfile.mkdtemp(prefix=f"avibe-manifest-lane-{unit.index}-"))
    unit_tmp = unit_root / "tmp"
    unit_basetemp = unit_root / "pytest"
    unit_tmp.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [
            python_exe,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={unit_basetemp}",
            unit.target,
        ]
        if k_expr:
            cmd.extend(["-k", k_expr])
        if junit_dir is not None:
            junit_dir.mkdir(parents=True, exist_ok=True)
            junit_file = junit_dir / f"manifest-lane-{unit.index}-{os.getpid()}-{time.monotonic_ns()}.xml"
            cmd.extend(["--junitxml", str(junit_file)])

        env = os.environ.copy()
        env["TMPDIR"] = str(unit_tmp)
        env["TEMP"] = str(unit_tmp)
        env["TMP"] = str(unit_tmp)

        popen_kwargs: dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        with procs_lock:
            if cancel_event.is_set():
                return _UnitResult(
                    unit=unit,
                    exit_code=130,
                    duration_seconds=time.monotonic() - started,
                    passed_count=0,
                    skipped_count=0,
                    deselected_count=0,
                    failure_reason="cancelled before start",
                    output="",
                )
            proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
            active_procs.add(proc)

        raw_out = b""
        try:
            # Drain stdout before removing from active_procs and reaping so
            # cancellation signals can never target a reused PID/PGID.
            if proc.stdout is not None:
                raw_out = proc.stdout.read()
                proc.stdout.close()
        finally:
            with procs_lock:
                active_procs.discard(proc)
            proc.wait()

        duration = time.monotonic() - started
        output = raw_out.decode("utf-8", errors="replace") if raw_out else ""
        code = proc.returncode if proc.returncode is not None else 1
        passed, skipped, deselected = parse_pytest_counts(output)

        reason: str | None = None
        if code != 0:
            reason = f"pytest exited with code {code}"
        elif passed < 1:
            reason = "no passing tests reported"
        elif fail_on_skip and skipped > 0:
            reason = f"disallowed skip detected ({skipped} skipped)"

        return _UnitResult(
            unit=unit,
            exit_code=code,
            duration_seconds=duration,
            passed_count=passed,
            skipped_count=skipped,
            deselected_count=deselected,
            failure_reason=reason,
            output=output,
        )
    finally:
        shutil.rmtree(unit_root, ignore_errors=True)


def run_manifest_lanes(
    targets: list[str],
    *,
    workers: int,
    k_expr: str | None = None,
    fail_on_skip: bool = False,
    timings_path: Path = DEFAULT_TIMINGS_PATH,
    python_exe: str = sys.executable,
) -> int:
    if workers < 1:
        print(f"manifest-consistency-lanes: workers must be >= 1, got {workers}", file=sys.stderr)
        return 2
    try:
        weights = load_timing_weights(timings_path)
        units = plan_target_units(targets, weights=weights)
    except ValueError as exc:
        print(f"manifest-consistency-lanes: {exc}", file=sys.stderr)
        return 2

    junit_raw = os.environ.get("AVIBE_CI_JUNIT_DIR", "").strip()
    junit_dir = Path(junit_raw) if junit_raw else None

    pool_size = min(workers, len(units))
    queue: deque[_TargetUnit] = deque(units)
    queue_lock = threading.Lock()
    print_lock = threading.Lock()
    procs_lock = threading.Lock()
    active_procs: set[subprocess.Popen[bytes]] = set()
    cancel_event = threading.Event()
    received_signal: list[int] = []
    results: list[_UnitResult] = []
    results_lock = threading.Lock()

    def _on_signal(signum: int, _frame: object) -> None:
        if not received_signal:
            received_signal.append(signum)
        cancel_event.set()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)

    def _watcher() -> None:
        cancel_event.wait()
        with procs_lock:
            for proc in active_procs:
                _signal_process_group(proc, hard=False)
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        while time.monotonic() < deadline:
            with procs_lock:
                if not active_procs:
                    return
            time.sleep(0.05)
        with procs_lock:
            for proc in active_procs:
                _signal_process_group(proc, hard=True)

    watcher_thread = threading.Thread(target=_watcher, daemon=True)
    watcher_thread.start()

    def _worker() -> None:
        while not cancel_event.is_set():
            with queue_lock:
                if not queue:
                    return
                unit = queue.popleft()
            result = _run_one_target(
                unit,
                python_exe=python_exe,
                k_expr=k_expr,
                fail_on_skip=fail_on_skip,
                junit_dir=junit_dir,
                active_procs=active_procs,
                procs_lock=procs_lock,
                cancel_event=cancel_event,
            )
            with results_lock:
                results.append(result)
            with print_lock:
                if result.failure_reason is None:
                    extras = []
                    if result.skipped_count:
                        extras.append(f"{result.skipped_count} skipped")
                    if result.deselected_count:
                        extras.append(f"{result.deselected_count} deselected")
                    extra_str = f", {', '.join(extras)}" if extras else ""
                    print(
                        f"[manifest-consistency] PASS {unit.target} "
                        f"({result.passed_count} passed{extra_str} in {result.duration_seconds:.1f}s)",
                        flush=True,
                    )
                else:
                    print(
                        f"[manifest-consistency] FAIL {unit.target} "
                        f"({result.failure_reason} in {result.duration_seconds:.1f}s)",
                        flush=True,
                    )
                    if result.output.strip():
                        print(result.output.rstrip(), flush=True)

    started_all = time.monotonic()
    threads = [threading.Thread(target=_worker) for _ in range(pool_size)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=0.2)
    finally:
        cancel_event.set()
        watcher_thread.join(timeout=STOP_GRACE_SECONDS + 1.0)
        if in_main_thread:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    elapsed_all = time.monotonic() - started_all
    if received_signal:
        return 128 + received_signal[0]

    failed = [res for res in results if res.failure_reason is not None]
    total_passed = sum(res.passed_count for res in results)
    total_skipped = sum(res.skipped_count for res in results)
    total_deselected = sum(res.deselected_count for res in results)
    ok_count = len(results) - len(failed)

    if len(results) != len(units):
        print(
            f"[manifest-consistency] FAIL incomplete execution: ran {len(results)}/{len(units)} target(s).",
            file=sys.stderr,
            flush=True,
        )
        return 1

    status_label = "PASS" if not failed else "FAIL"
    print(
        f"[manifest-consistency] {status_label} {ok_count}/{len(units)} target(s) in {elapsed_all:.1f}s "
        f"across {pool_size} worker(s) "
        f"({total_passed} passed, {total_skipped} skipped, {total_deselected} deselected).",
        flush=True,
    )
    if failed:
        print("FAILED targets:", file=sys.stderr, flush=True)
        for res in sorted(failed, key=lambda item: item.unit.index):
            print(f"  {res.unit.target}: {res.failure_reason}", file=sys.stderr, flush=True)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run manifest-consistency pytest targets across parallel workers.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of concurrent pytest worker processes (default: min(4, cpu_count)).",
    )
    parser.add_argument(
        "-k",
        "--k",
        dest="k_expr",
        default=None,
        help="Pytest -k filter expression forwarded to every worker.",
    )
    parser.add_argument(
        "--fail-on-skip",
        action="store_true",
        help="Fail closed if any worker reports skipped tests.",
    )
    parser.add_argument(
        "--timings",
        type=Path,
        default=DEFAULT_TIMINGS_PATH,
        help="Optional timing JSON used to schedule heaviest targets first.",
    )
    parser.add_argument(
        "targets",
        nargs="+",
        help="Pytest test file or node targets to execute in parallel.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        workers = args.workers if args.workers is not None else _default_workers()
    except ValueError as exc:
        print(f"manifest-consistency-lanes: {exc}", file=sys.stderr)
        return 2
    return run_manifest_lanes(
        args.targets,
        workers=workers,
        k_expr=args.k_expr,
        fail_on_skip=args.fail_on_skip,
        timings_path=args.timings,
    )


if __name__ == "__main__":
    raise SystemExit(main())
