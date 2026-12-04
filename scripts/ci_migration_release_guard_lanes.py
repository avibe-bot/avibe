"""Run migration-release-guard pytest targets across concurrent lanes on one runner.

The hosted ``ubuntu-latest`` runner supplies four vCPUs while the release-guard
pytest suite is single-process and CPU/subprocess-bound across independent
test files. Splitting the exact workflow target list into balanced concurrent
pytest processes keeps every test isolated in its own process, home, and JUnit
file while holding the whole job well within the ten-minute budget.

Every lane is fail-closed:
- non-zero pytest exit code fails the job;
- any skipped test (``N skipped`` or ``SKIPPED``) fails the job;
- a lane that reports no passing tests fails the job;
- SIGTERM/SIGINT cancellation is forwarded to every owned lane process group
  with bounded escalation and reaping.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SKIP_PATTERN = re.compile(r"(?:^|\s)[0-9]+ skipped|SKIPPED")
PASSED_PATTERN = re.compile(r"(?:^|\s)[1-9][0-9]* passed\b")
STOP_GRACE_SECONDS = 5.0


def _parse_args(argv: list[str] | None = None) -> list[list[str]]:
    parser = argparse.ArgumentParser(
        description="Run migration-release-guard pytest lanes concurrently with fail-closed skip and pass checks."
    )
    parser.add_argument(
        "--lane",
        action="append",
        nargs="+",
        dest="lanes",
        metavar="TARGET",
        help="Pytest target(s) to execute in one lane. Repeat --lane for each concurrent lane.",
    )
    args = parser.parse_args(argv)
    lanes = args.lanes or []
    if not lanes:
        parser.error("at least one --lane with at least one pytest target is required")
    seen: set[str] = set()
    duplicates: list[str] = []
    for lane in lanes:
        for target in lane:
            if not target.strip():
                parser.error("lane targets must be non-empty")
            if target in seen:
                duplicates.append(target)
            seen.add(target)
    if duplicates:
        parser.error(f"duplicate pytest target(s) across lanes: {', '.join(sorted(set(duplicates)))}")
    return lanes


def _lane_failure_reason(code: int, output: str) -> str | None:
    if code != 0:
        return f"pytest exited with code {code}"
    plain = ANSI_ESCAPE.sub("", output)
    if SKIP_PATTERN.search(plain):
        return "detected skipped test(s); the migration release guard must not skip"
    if not PASSED_PATTERN.search(plain):
        return "no passing tests reported in pytest summary"
    return None


def _signal_lane_group(process: subprocess.Popen[bytes], signum: int) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signum)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    if process.poll() is None:
        try:
            process.send_signal(signum)
        except ProcessLookupError:
            pass


def _stop_and_reap(processes: list[subprocess.Popen[bytes]], signum: int) -> None:
    for process in processes:
        _signal_lane_group(process, signum)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    for process in processes:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            pass
    kill_signal = signal.SIGKILL if os.name == "posix" else signum
    for process in processes:
        if process.poll() is None:
            _signal_lane_group(process, kill_signal)
        elif os.name == "posix":
            # Reap any lingering grandchildren in the owned lane session even if the leader exited.
            _signal_lane_group(process, kill_signal)
    for process in processes:
        try:
            process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass


def main(argv: list[str] | None = None) -> int:
    lanes = _parse_args(argv)

    out_stream = sys.stdout.buffer
    output_lock = threading.Lock()
    state_lock = threading.Lock()
    captured: list[list[str]] = [[] for _ in lanes]
    durations: list[float] = [0.0 for _ in lanes]
    codes: list[int] = [1 for _ in lanes]
    start_times: list[float] = []
    processes: list[subprocess.Popen[bytes]] = []
    cancelled_signal: list[int] = []

    def handle_cancel(signum: int, _frame: object) -> None:
        with state_lock:
            if not cancelled_signal:
                cancelled_signal.append(signum)
            owned = list(processes)
        for process in owned:
            _signal_lane_group(process, signum)

    # Install cancellation handlers before spawning any child process.
    signal.signal(signal.SIGTERM, handle_cancel)
    signal.signal(signal.SIGINT, handle_cancel)

    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    try:
        for lane_targets in lanes:
            with state_lock:
                if cancelled_signal:
                    break
            start_times.append(time.monotonic())
            process = subprocess.Popen(
                [sys.executable, "-m", "pytest", *lane_targets, "-ra", "--color=no"],
                **popen_kwargs,
            )
            with state_lock:
                processes.append(process)
                cancel_now = cancelled_signal[0] if cancelled_signal else None
            if cancel_now is not None:
                _signal_lane_group(process, cancel_now)
                break
    except Exception:
        with state_lock:
            owned = list(processes)
        _stop_and_reap(owned, signal.SIGTERM)
        raise

    def run_lane(lane_index: int, process: subprocess.Popen[bytes]) -> None:
        prefix = f"[lane {lane_index}] ".encode()
        assert process.stdout is not None
        for raw_line in process.stdout:
            captured[lane_index].append(raw_line.decode("utf-8", errors="replace"))
            with output_lock:
                out_stream.write(prefix + raw_line)
                out_stream.flush()
        codes[lane_index] = process.wait()
        durations[lane_index] = time.monotonic() - start_times[lane_index]

    threads = [
        threading.Thread(target=run_lane, args=(index, process), daemon=True)
        for index, process in enumerate(processes)
    ]
    for thread in threads:
        thread.start()

    while any(thread.is_alive() for thread in threads):
        with state_lock:
            cancel_now = cancelled_signal[0] if cancelled_signal else None
            owned = list(processes)
        if cancel_now is not None:
            _stop_and_reap(owned, cancel_now)
            break
        for thread in threads:
            thread.join(timeout=0.1)

    for thread in threads:
        thread.join(timeout=5.0)

    if cancelled_signal:
        print(f"Migration release guard cancelled by signal {cancelled_signal[0]}.", file=sys.stderr, flush=True)
        return 128 + cancelled_signal[0]

    failures: list[str] = []
    print(f"\nMigration release guard lane summary ({len(lanes)} lane(s)):", flush=True)
    for index, targets in enumerate(lanes):
        reason = _lane_failure_reason(codes[index], "".join(captured[index]))
        status = "PASS" if reason is None else f"FAIL ({reason})"
        print(
            f"  lane {index}: {status} in {durations[index]:.1f}s ({len(targets)} target(s): {', '.join(targets)})",
            flush=True,
        )
        if reason is not None:
            failures.append(f"lane {index}: {reason}")

    if failures:
        print("Migration release guard failed:\n  - " + "\n  - ".join(failures), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
