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
- SIGTERM/SIGINT cancellation is recorded lock-free in the signal handler and
  escalated across every still-pinned lane process group before any leader PID
  is reaped, preventing both signal-handler deadlock and PGID-reuse hazards;
- on Linux, each lane uses an isolated ``TMPDIR`` / ``--basetemp`` under
  ``/dev/shm`` when writable with at least 2 GiB free (unless disabled via
  ``CI_UNIT_TEST_NO_TMPFS=1``) and removes it in ``finally:`` after all lanes
  have been reaped.
"""

from __future__ import annotations

import argparse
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
SKIP_PATTERN = re.compile(r"(?:^|\s)[0-9]+ skipped|SKIPPED")
PASSED_PATTERN = re.compile(r"(?:^|\s)[1-9][0-9]* passed\b")
STOP_GRACE_SECONDS = 3.0
DEFAULT_TMPFS_DIR = "/dev/shm"
MIN_TMPFS_FREE_BYTES = 2 * 1024**3


def _select_tmpfs_base_dir() -> Path | None:
    """Return a writable, executable tmpfs base dir with >= 2 GiB free, or None to use default TMPDIR."""
    if os.environ.get("CI_UNIT_TEST_NO_TMPFS") == "1":
        return None
    override = os.environ.get("CI_UNIT_TEST_TMPFS_DIR", "").strip()
    if override:
        candidate = Path(override)
    else:
        if not sys.platform.startswith("linux"):
            return None
        candidate = Path(DEFAULT_TMPFS_DIR)
    try:
        resolved = candidate.resolve()
        if not resolved.is_dir() or not os.access(resolved, os.W_OK | os.X_OK):
            return None
        st_noexec = getattr(os, "ST_NOEXEC", 0)
        if st_noexec and hasattr(os, "statvfs"):
            if os.statvfs(resolved).f_flag & st_noexec:
                return None
        if shutil.disk_usage(resolved).free < MIN_TMPFS_FREE_BYTES:
            return None
    except OSError:
        return None
    return resolved


def _supports_exec(directory: Path) -> bool:
    """Probe whether executable files inside ``directory`` can actually execute."""
    probe = directory / f".exec-probe-{os.getpid()}.sh"
    try:
        probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        probe.chmod(0o700)
        result = subprocess.run(
            [str(probe)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def _create_tmpfs_root(prefix: str) -> Path | None:
    base = _select_tmpfs_base_dir()
    if base is None:
        return None
    try:
        root = Path(tempfile.mkdtemp(prefix=f"{prefix}-{os.getpid()}-", dir=str(base)))
    except OSError:
        return None
    if not _supports_exec(root):
        _rmtree_best_effort(root)
        return None
    return root


def _rmtree_best_effort(path: Path) -> None:
    """Remove a temporary directory tree, making owned read-only entries writable if needed."""
    root = os.path.abspath(path)

    def _make_writable(target: str) -> bool:
        try:
            if not os.path.islink(target):
                mode = os.stat(target).st_mode
                if (mode & 0o700) != 0o700:
                    os.chmod(target, mode | 0o700)
                    return True
        except OSError:
            pass
        return False

    for _ in range(8):
        if not path.exists():
            return
        repaired = False

        def _handle_exc(_func, target: str, exc: BaseException) -> None:
            nonlocal repaired
            if not isinstance(exc, PermissionError):
                return
            abs_target = os.path.abspath(target)
            parent = os.path.dirname(abs_target)
            if parent and (parent == root or parent.startswith(root + os.sep)):
                repaired = _make_writable(parent) or repaired
            if abs_target == root or abs_target.startswith(root + os.sep):
                repaired = _make_writable(abs_target) or repaired

        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_handle_exc)
            else:
                shutil.rmtree(path, onerror=lambda f, t, ei: _handle_exc(f, t, ei[1]))
        except OSError:
            pass
        if not repaired:
            break
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run migration-release-guard pytest lanes concurrently with fail-closed skip and pass checks."
    )
    parser.add_argument("--list", action="store_true", help="Print the validated lane targets without running pytest.")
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
    return args


def _lane_failure_reason(code: int, output: str) -> str | None:
    if code != 0:
        return f"pytest exited with code {code}"
    plain = ANSI_ESCAPE.sub("", output)
    if SKIP_PATTERN.search(plain):
        return "detected skipped test(s); the migration release guard must not skip"
    if not PASSED_PATTERN.search(plain):
        return "no passing tests reported in pytest summary"
    return None


def _signal_pinned_group(process: subprocess.Popen[bytes], signum: int) -> None:
    """Signal an owned, unreaped lane process group (PID/PGID cannot be reused while unreaped)."""
    if process.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signum)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    try:
        process.send_signal(signum)
    except ProcessLookupError:
        pass


def _stop_and_reap(
    processes: list[subprocess.Popen[bytes]],
    threads: list[threading.Thread],
    signum: int,
) -> None:
    """Signal every owned unreaped lane group, escalate to SIGKILL before reaping, then reap all leaders."""
    for process in processes:
        _signal_pinned_group(process, signum)

    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while any(thread.is_alive() for thread in threads) and time.monotonic() < deadline:
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0.0:
                break
            thread.join(timeout=min(0.05, remaining))

    # Escalate while every leader PID is still unreaped, so every PGID remains kernel-pinned to us
    # and any grandchild that ignored SIGTERM or closed stdout/stderr is terminated too.
    kill_signal = signal.SIGKILL if os.name == "posix" else signum
    for process in processes:
        _signal_pinned_group(process, kill_signal)

    for thread in threads:
        thread.join(timeout=5.0)
    for process in processes:
        if process.returncode is None:
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    lanes = args.lanes
    if args.list:
        for index, lane in enumerate(lanes):
            for target in lane:
                print(f"[lane {index}] {target}")
        return 0

    out_stream = sys.stdout.buffer
    output_lock = threading.Lock()
    captured: list[list[str]] = [[] for _ in lanes]
    durations: list[float] = [0.0 for _ in lanes]
    start_times: list[float] = []
    processes: list[subprocess.Popen[bytes]] = []
    threads: list[threading.Thread] = []
    cancelled_signal: list[int] = []

    def handle_cancel(signum: int, _frame: object) -> None:
        # Lock-free and reentrant: only record cancellation; signaling and reaping happen on the main thread.
        if not cancelled_signal:
            cancelled_signal.append(signum)

    # Install cancellation handlers before spawning any child process.
    signal.signal(signal.SIGTERM, handle_cancel)
    signal.signal(signal.SIGINT, handle_cancel)

    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    tmpfs_root: Path | None = None
    try:
        tmpfs_root = _create_tmpfs_root("avibe-ci-mg")
        if tmpfs_root is not None:
            print(f"Using tmpfs TMPDIR root {tmpfs_root}.", flush=True)

        try:
            for index, lane_targets in enumerate(lanes):
                if cancelled_signal:
                    break
                lane_cmd = [sys.executable, "-m", "pytest", *lane_targets, "-ra", "--color=no"]
                spawn_kwargs = dict(popen_kwargs)
                if tmpfs_root is not None:
                    lane_tmp: Path | None = tmpfs_root / f"lane-{index}"
                    try:
                        lane_tmp.mkdir(mode=0o700)
                    except OSError:
                        lane_tmp = None
                    if lane_tmp is not None:
                        lane_tmp_str = str(lane_tmp)
                        spawn_kwargs["env"] = {
                            **os.environ,
                            "TMPDIR": lane_tmp_str,
                            "TEMP": lane_tmp_str,
                            "TMP": lane_tmp_str,
                        }
                        lane_cmd.append(f"--basetemp={lane_tmp / 'pytest'}")
                start_times.append(time.monotonic())
                processes.append(subprocess.Popen(lane_cmd, **spawn_kwargs))
                if cancelled_signal:
                    break
        except Exception:
            _stop_and_reap(processes, threads, signal.SIGTERM)
            raise

        def relay_output(lane_index: int, process: subprocess.Popen[bytes]) -> None:
            # Drain stdout without reaping the leader PID; main() holds every leader unreaped
            # until all lanes finish or cancel so no owned PGID can be recycled early.
            prefix = f"[lane {lane_index}] ".encode()
            assert process.stdout is not None
            for raw_line in process.stdout:
                captured[lane_index].append(raw_line.decode("utf-8", errors="replace"))
                with output_lock:
                    out_stream.write(prefix + raw_line)
                    out_stream.flush()
            durations[lane_index] = time.monotonic() - start_times[lane_index]

        if not cancelled_signal:
            threads = [
                threading.Thread(target=relay_output, args=(index, process), daemon=True)
                for index, process in enumerate(processes)
            ]
            for thread in threads:
                thread.start()

            while any(thread.is_alive() for thread in threads):
                if cancelled_signal:
                    break
                for thread in threads:
                    thread.join(timeout=0.05)

        # Always run cancellation cleanup unconditionally, even if every relay thread already saw EOF.
        if cancelled_signal:
            _stop_and_reap(processes, threads, cancelled_signal[0])
            print(f"Migration release guard cancelled by signal {cancelled_signal[0]}.", file=sys.stderr, flush=True)
            return 128 + cancelled_signal[0]

        for thread in threads:
            thread.join(timeout=5.0)

        # Keep observing cancellation while waiting for leaders that closed stdio before exiting.
        while any(process.returncode is None for process in processes):
            if cancelled_signal:
                break
            for process in processes:
                if cancelled_signal:
                    break
                if process.returncode is None:
                    try:
                        process.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass

        if cancelled_signal:
            _stop_and_reap(processes, threads, cancelled_signal[0])
            print(f"Migration release guard cancelled by signal {cancelled_signal[0]}.", file=sys.stderr, flush=True)
            return 128 + cancelled_signal[0]

        codes = [process.wait() for process in processes]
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
    finally:
        if any(process.returncode is None for process in processes):
            _stop_and_reap(processes, threads, signal.SIGTERM)
        if tmpfs_root is not None:
            _rmtree_best_effort(tmpfs_root)


if __name__ == "__main__":
    raise SystemExit(main())
