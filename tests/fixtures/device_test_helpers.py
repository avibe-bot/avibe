"""Shared timing, R6 budget-exhaustion retry, process-reaping, and lock-diagnostic helpers.

Rules implemented here:
- R1: Time ``vibe.device_cutover_handoff.prepare_device_storage`` itself against
  ``handoff._BUDGET + RUNNER_SCHEDULING_MARGIN_SECONDS`` (imported from the
  product, never copied as a literal) rather than timing the enclosing
  ``main._shipping_preparation()`` start. Log overshoot whenever positive.
- R3: Name every wait timeout explicitly as a failure detector sized for a
  loaded 2-core hosted runner on Python 3.15, never as a product expectation.
- R4: Reap every child process (bounded stdin close, terminate, kill, wait,
  close pipes) and wait for any lingering ``device-storage-start`` reaper
  thread before opening databases or ending a test.
- R6: On an unblocked home that expects ``READY``, distinguish a runner-stalled
  budget exhaustion (``WAITING`` after consuming the boundary budget -> log,
  reap worker, assert WAITING product promises, start again up to 3 total
  starts) from an early spurious ``WAITING`` before the budget (fail at once
  with full diagnostics, never retry).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Sequence

import psutil

from vibe import device_cutover_handoff as handoff
from vibe.device_storage_state import UNUSABLE_KEY

# Scheduling headroom above ``handoff._BUDGET`` for wall-clock observation on a
# loaded hosted runner. The product bounds its own waits by an absolute deadline
# (``_BUDGET - 0.1``); this margin accounts only for OS scheduling and process
# teardown overhead around that deadline. Exceeding ``_BUDGET + margin`` is a
# real finding to investigate, not a threshold to widen.
RUNNER_SCHEDULING_MARGIN_SECONDS = 5.0

# Tolerance below ``handoff._BUDGET`` for classifying a ``WAITING`` reply as
# budget-exhausted (the product sets ``deadline = monotonic() + _BUDGET - 0.1``).
BUDGET_EXHAUSTION_TOLERANCE_SECONDS = 0.5

# Maximum total starts allowed by R6 when the runner stalls and exhausts the
# device boundary's budget on an unblocked home.
MAX_BUDGET_EXHAUSTED_STARTS = 3

# Failure-detector timeouts sized for a loaded 2-core hosted runner on Python 3.15.
# These are never product latency expectations; they bound hung-test detection only.
CHILD_READY_TIMEOUT_SECONDS = 30.0
CHILD_STOP_GRACE_SECONDS = 5.0
CHILD_KILL_WAIT_SECONDS = 10.0
WORKER_REAP_TIMEOUT_SECONDS = 15.0
ASYNC_WAIT_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class BoundaryTimingRecord:
    label: str
    state: str
    boundary_elapsed: float
    budget: float
    whole_elapsed: float

    @property
    def overshoot(self) -> float:
        return max(0.0, self.boundary_elapsed - self.budget)


_RECORDED_TIMINGS: list[BoundaryTimingRecord] = []


def recorded_boundary_timings() -> list[BoundaryTimingRecord]:
    return list(_RECORDED_TIMINGS)


def record_boundary_timing(
    *,
    label: str,
    state: str,
    boundary_elapsed: float,
    budget: float,
    whole_elapsed: float,
) -> BoundaryTimingRecord:
    entry = BoundaryTimingRecord(
        label=label,
        state=state,
        boundary_elapsed=boundary_elapsed,
        budget=budget,
        whole_elapsed=whole_elapsed,
    )
    _RECORDED_TIMINGS.append(entry)
    overshoot_part = f" overshoot_s={entry.overshoot:.3f}" if entry.overshoot > 0.0 else ""
    print(
        f"DEVICE_BOUNDARY_TIMING label={label} state={state} "
        f"boundary_s={boundary_elapsed:.3f} budget_s={budget:.3f}{overshoot_part} "
        f"whole_start_s={whole_elapsed:.3f}",
        flush=True,
    )
    return entry


def assert_boundary_within_budget(
    boundary_elapsed: float,
    *,
    budget: float | None = None,
    margin: float = RUNNER_SCHEDULING_MARGIN_SECONDS,
    whole_elapsed: float | None = None,
    state: Any = None,
    context: str = "",
) -> None:
    effective_budget = handoff._BUDGET if budget is None else budget
    limit = effective_budget + margin
    overshoot = boundary_elapsed - effective_budget
    if overshoot > 0.0:
        detail = f" ({context})" if context else ""
        print(
            f"DEVICE_BOUNDARY_OVERSHOOT{detail} boundary_s={boundary_elapsed:.3f} "
            f"budget_s={effective_budget:.3f} overshoot_s={overshoot:.3f} limit_s={limit:.3f}",
            flush=True,
        )
    if boundary_elapsed >= limit:
        detail = f" ({context})" if context else ""
        whole_part = f", whole_start={whole_elapsed:.3f}s" if whole_elapsed is not None else ""
        raise AssertionError(
            f"device boundary took {boundary_elapsed:.3f}s >= {limit:.3f}s "
            f"(budget={effective_budget:.3f}s + margin={margin:.3f}s, "
            f"overshoot={overshoot:.3f}s{whole_part}, state={state!r}){detail}"
        )


def is_budget_exhausted_waiting(
    state_name: str,
    boundary_elapsed: float,
    budget: float | None = None,
) -> bool:
    effective_budget = handoff._BUDGET if budget is None else budget
    return (
        state_name == "waiting"
        and boundary_elapsed >= effective_budget - BUDGET_EXHAUSTION_TOLERANCE_SECONDS
    )


def reap_child(
    proc: subprocess.Popen[Any] | None,
    *,
    close_stdin: bool = True,
    grace: float = CHILD_STOP_GRACE_SECONDS,
    kill_wait: float = CHILD_KILL_WAIT_SECONDS,
) -> int | None:
    """Bounded teardown of a test-owned subprocess: EOF -> terminate -> kill -> wait -> close pipes."""
    if proc is None:
        return None
    try:
        if close_stdin and proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=kill_wait)
        return proc.returncode
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def _wait_psutil_gone_or_zombie(proc: psutil.Process, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def reap_psutil_process(
    proc: psutil.Process,
    *,
    grace: float = CHILD_STOP_GRACE_SECONDS,
    kill_wait: float = CHILD_KILL_WAIT_SECONDS,
    allow_zombie: bool = False,
) -> None:
    """Bounded teardown of a verified test-owned psutil.Process.

    Set ``allow_zombie=True`` for a grandchild whose parent is deliberately kept
    alive by the test: this process cannot reap it, so reaching ``STATUS_ZOMBIE``
    completes termination and leaves reaping to its parent.
    """
    try:
        proc.terminate()
    except psutil.NoSuchProcess:
        return
    if allow_zombie:
        if _wait_psutil_gone_or_zombie(proc, grace):
            return
    else:
        try:
            proc.wait(timeout=grace)
            return
        except psutil.NoSuchProcess:
            return
        except psutil.TimeoutExpired:
            pass
    try:
        proc.kill()
    except psutil.NoSuchProcess:
        return
    if allow_zombie:
        if not _wait_psutil_gone_or_zombie(proc, kill_wait):
            raise psutil.TimeoutExpired(kill_wait, pid=proc.pid)
        return
    try:
        proc.wait(timeout=kill_wait)
    except psutil.NoSuchProcess:
        return


def _reap_handoff_workers(
    threads: Sequence[threading.Thread],
    workers: Sequence[subprocess.Popen[Any]],
    *,
    timeout: float = WORKER_REAP_TIMEOUT_SECONDS,
) -> bool:
    """Ensure timed-out device-storage-start threads and worker children have fully exited."""
    needed_wait = False
    deadline = time.monotonic() + timeout
    for thread in threads:
        if thread.is_alive():
            needed_wait = True
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
    for proc in workers:
        if proc.poll() is None:
            needed_wait = True
            reap_child(proc, close_stdin=True)
    return needed_wait


@dataclass
class BoundaryMeasurement:
    budget: float = handoff._BUDGET
    boundary_elapsed: float | None = None
    whole_elapsed: float | None = None
    state: Any = None
    boundary_calls: list[float] = field(default_factory=list)
    worker_pids: list[int] = field(default_factory=list)
    reaped_after_return: bool = False

    @property
    def state_name(self) -> str:
        return getattr(self.state, "state", str(self.state))

    @property
    def overshoot(self) -> float:
        if self.boundary_elapsed is None:
            return 0.0
        return max(0.0, self.boundary_elapsed - self.budget)

    def assert_within_budget(
        self,
        *,
        margin: float = RUNNER_SCHEDULING_MARGIN_SECONDS,
        context: str = "",
    ) -> None:
        assert self.boundary_elapsed is not None, "prepare_device_storage() was not called"
        assert_boundary_within_budget(
            self.boundary_elapsed,
            budget=self.budget,
            margin=margin,
            whole_elapsed=self.whole_elapsed,
            state=self.state,
            context=context,
        )


@contextmanager
def measure_device_boundary(
    *,
    label: str = "",
    record: bool | None = None,
) -> Iterator[BoundaryMeasurement]:
    """Spy on the real ``prepare_device_storage`` call, time it alone, and reap timed-out workers."""
    should_record = bool(label) if record is None else record
    measurement = BoundaryMeasurement(budget=handoff._BUDGET)
    real_prepare = handoff.prepare_device_storage
    real_popen = handoff.subprocess.Popen
    spawned_workers: list[subprocess.Popen[Any]] = []
    started_threads: list[threading.Thread] = []

    def observed_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        spawned_workers.append(proc)
        measurement.worker_pids.append(proc.pid)
        return proc

    def observed_prepare(*args: Any, **kwargs: Any) -> Any:
        measurement.budget = handoff._BUDGET
        before_threads = {
            t for t in threading.enumerate() if t.name == "device-storage-start"
        }
        t0 = time.monotonic()
        try:
            result = real_prepare(*args, **kwargs)
        finally:
            elapsed = time.monotonic() - t0
            measurement.boundary_elapsed = elapsed
            measurement.boundary_calls.append(elapsed)
            after_threads = [
                t
                for t in threading.enumerate()
                if t.name == "device-storage-start" and t not in before_threads
            ]
            started_threads.extend(after_threads)
            if _reap_handoff_workers(after_threads, spawned_workers):
                measurement.reaped_after_return = True
        measurement.state = result
        return result

    handoff.subprocess.Popen = observed_popen  # type: ignore[assignment]
    handoff.prepare_device_storage = observed_prepare  # type: ignore[assignment]
    whole_start = time.monotonic()
    try:
        yield measurement
    finally:
        measurement.whole_elapsed = time.monotonic() - whole_start
        handoff.prepare_device_storage = real_prepare  # type: ignore[assignment]
        handoff.subprocess.Popen = real_popen  # type: ignore[assignment]
        if _reap_handoff_workers(started_threads, spawned_workers):
            measurement.reaped_after_return = True
        if should_record and measurement.boundary_elapsed is not None:
            record_boundary_timing(
                label=label or "start",
                state=measurement.state_name,
                boundary_elapsed=measurement.boundary_elapsed,
                budget=measurement.budget,
                whole_elapsed=measurement.whole_elapsed,
            )


def _verify_waiting_storage_promises(
    registry: Path | None,
    private_path: Path | None,
) -> None:
    """Verify product guarantees after a budget-exhausted WAITING reply (R6)."""
    if registry is not None and registry.is_file():
        with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True)) as db:
            has_meta = db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='state_meta'"
            ).fetchone()
            if has_meta:
                assert (
                    db.execute(
                        "SELECT 1 FROM state_meta WHERE key=?", (UNUSABLE_KEY,)
                    ).fetchone()
                    is None
                ), "budget-exhausted WAITING must not write UNUSABLE_KEY"
    if private_path is not None and private_path.is_file() and private_path.stat().st_size > 0:
        with closing(sqlite3.connect(private_path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA quick_check(1)").fetchone() == (
                "ok",
            ), f"private store {private_path} inconsistent after budget-exhausted WAITING"


def start_until_ready(
    run_once: Callable[[int], tuple[Any, BoundaryMeasurement]],
    *,
    label: str,
    registry: Path | None = None,
    private_path: Path | None = None,
    max_starts: int = MAX_BUDGET_EXHAUSTED_STARTS,
    on_budget_exhausted: Callable[[Any, BoundaryMeasurement, int], None] | None = None,
) -> tuple[Any, BoundaryMeasurement]:
    """Run an unblocked start expecting READY under R6.

    - ``READY``: returns immediately.
    - ``WAITING`` after consuming the boundary budget: prints the exhaustion line,
      verifies WAITING product promises (no UNUSABLE marker, consistent Health DB,
      plus optional ``on_budget_exhausted``), and starts again up to ``max_starts``.
    - ``WAITING`` before the budget (or any other state): fails immediately with
      lock/worker diagnostics; never retried.
    """
    last_result: Any = None
    last_timing: BoundaryMeasurement | None = None
    for attempt in range(1, max_starts + 1):
        result, timing = run_once(attempt)
        last_result, last_timing = result, timing
        timing.assert_within_budget(context=f"{label} attempt {attempt}/{max_starts}")
        if timing.state_name == "ready":
            return result, timing
        if timing.boundary_elapsed is not None and is_budget_exhausted_waiting(
            timing.state_name, timing.boundary_elapsed, timing.budget
        ):
            print(
                f"DEVICE_BOUNDARY_BUDGET_EXHAUSTED label={label} attempt={attempt}/{max_starts} "
                f"boundary_s={timing.boundary_elapsed:.3f} budget_s={timing.budget:.3f} "
                f"overshoot_s={timing.overshoot:.3f} whole_start_s={(timing.whole_elapsed or 0.0):.3f}",
                flush=True,
            )
            _verify_waiting_storage_promises(registry, private_path)
            if on_budget_exhausted is not None:
                on_budget_exhausted(result, timing, attempt)
            if attempt < max_starts:
                continue
            diag = (
                format_private_lock_diagnostics(
                    private_path,
                    worker_pids=timing.worker_pids,
                    measurement=timing,
                    extra=f"{label} exhausted budget on all {max_starts} starts",
                )
                if private_path is not None
                else f"boundary={timing!r}"
            )
            raise AssertionError(
                f"{label}: device boundary stayed WAITING (budget exhausted) across {max_starts} starts\n{diag}"
            )
        diag = (
            format_private_lock_diagnostics(
                private_path,
                worker_pids=timing.worker_pids,
                measurement=timing,
                extra=f"{label} returned {timing.state_name!r} before budget on unblocked home",
            )
            if private_path is not None
            else f"boundary={timing!r}"
        )
        raise AssertionError(
            f"{label}: expected READY on unblocked home, got {timing.state_name!r} "
            f"in {timing.boundary_elapsed:.3f}s (budget={timing.budget:.3f}s; not budget-exhausted)\n{diag}"
            if timing.boundary_elapsed is not None
            else f"{label}: expected READY on unblocked home, got {timing.state_name!r}\n{diag}"
        )
    raise AssertionError(f"{label}: exhausted {max_starts} starts ({last_result!r}, {last_timing!r})")


def _same_file_path(candidate: str, target_resolved: Path, target_stat: os.stat_result | None) -> bool:
    try:
        cand_path = Path(candidate)
        if cand_path.resolve() == target_resolved:
            return True
        if target_stat is not None:
            st = cand_path.stat()
            return (st.st_dev, st.st_ino) == (target_stat.st_dev, target_stat.st_ino)
    except OSError:
        return False
    return False


def format_private_lock_diagnostics(
    private_path: Path,
    *,
    worker_pids: Sequence[int] = (),
    measurement: BoundaryMeasurement | None = None,
    extra: str = "",
) -> str:
    """Describe which processes hold ``private_path`` open and the tracked worker state."""
    lines = [f"private_lock_diagnostics path={private_path}"]
    if extra:
        lines.append(f"  context: {extra}")
    if measurement is not None:
        lines.append(
            f"  boundary: state={measurement.state!r} "
            f"boundary_s={measurement.boundary_elapsed} budget_s={measurement.budget} "
            f"overshoot_s={measurement.overshoot:.3f} "
            f"whole_s={measurement.whole_elapsed} worker_pids={measurement.worker_pids} "
            f"reaped_after_return={measurement.reaped_after_return}"
        )
    target_resolved = private_path.resolve(strict=False)
    try:
        target_stat: os.stat_result | None = private_path.lstat()
    except OSError:
        target_stat = None
    live_threads = [
        f"{t.name}(ident={t.ident},alive={t.is_alive()})"
        for t in threading.enumerate()
        if t.name == "device-storage-start"
    ]
    lines.append(f"  device_storage_start_threads={live_threads}")

    tracked_info: list[str] = []
    for pid in worker_pids:
        try:
            proc = psutil.Process(pid)
            tracked_info.append(f"pid={pid} status={proc.status()} cmd={proc.cmdline()[:4]!r}")
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            tracked_info.append(f"pid={pid} ({type(exc).__name__})")
    lines.append(f"  tracked_workers={tracked_info}")

    holders: list[str] = []
    for proc in psutil.process_iter(["pid", "name", "status"]):
        try:
            opened = proc.open_files()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        matched = [
            f.path for f in opened if _same_file_path(f.path, target_resolved, target_stat)
        ]
        if matched:
            try:
                cmd = proc.cmdline()[:4]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                cmd = []
            holders.append(
                f"pid={proc.pid} name={proc.info.get('name')!r} "
                f"status={proc.info.get('status')!r} cmd={cmd!r} files={matched!r}"
            )
    lines.append(f"  open_file_holders={holders}")
    return "\n".join(lines)


def is_sqlite_locked_error(exc: BaseException) -> bool:
    """Return True if ``exc`` or its cause chain contains a SQLite busy/locked OperationalError."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, sqlite3.OperationalError) and "locked" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def emit_recorded_timings(write_line: Any = None) -> None:
    """Emit per-file max summary of recorded device boundary timings for CI logs."""
    if not _RECORDED_TIMINGS:
        return
    writer = write_line or (lambda line: print(line, file=sys.stderr, flush=True))
    max_boundary = max(_RECORDED_TIMINGS, key=lambda r: r.boundary_elapsed)
    max_whole = max(_RECORDED_TIMINGS, key=lambda r: r.whole_elapsed)
    max_overshoot = max(_RECORDED_TIMINGS, key=lambda r: r.overshoot)
    writer(
        f"DEVICE_BOUNDARY_SUMMARY count={len(_RECORDED_TIMINGS)} "
        f"max_boundary_s={max_boundary.boundary_elapsed:.3f} ({max_boundary.label}, state={max_boundary.state}) "
        f"max_overshoot_s={max_overshoot.overshoot:.3f} ({max_overshoot.label}, budget_s={max_overshoot.budget:.3f}) "
        f"max_whole_start_s={max_whole.whole_elapsed:.3f} ({max_whole.label}, state={max_whole.state})"
    )
    for rec in _RECORDED_TIMINGS:
        overshoot_part = f" overshoot_s={rec.overshoot:.3f}" if rec.overshoot > 0.0 else ""
        writer(
            f"  DEVICE_BOUNDARY_TIMING label={rec.label} state={rec.state} "
            f"boundary_s={rec.boundary_elapsed:.3f} budget_s={rec.budget:.3f}{overshoot_part} "
            f"whole_start_s={rec.whole_elapsed:.3f}"
        )
