"""Process-local read diagnostics. Only fixed operation names and numbers leave here.

read_bytes is inclusive: do not sum it. exclusive_read_bytes counts only whole
spans with no other tracked operation active at any point (including nesting).
Uninstrumented threads can still contribute to a process delta. Unattributed
includes startup, overlap, in-flight spans and reads outside any tracked span.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Callable, Iterator


@dataclass
class _Stats:
    calls: int = 0
    overlap_calls: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0
    read_bytes: int = 0
    exclusive_read_bytes: int = 0
    max_read_bytes: int = 0
    rows_returned: int = 0
    last_at_monotonic: float = 0.0


_OPS = frozenset({
    "job_watch_precheck", "job_watch_locked_check", "scheduler_enqueue", "scheduler_tick",
    "watch_cycle", "watch_reconcile", "transcript_load", "carry_projection",
    "controller_job_pruning", "session_runs_list", "session_runs_count", "who_snapshot",
    "recovery_reconcile", "ui_inbox_list", "ui_sessions_list", "ui_messages_tail",
    "ui_turn_summaries", "ui_runs_list", "ui_sse_enrichment", "ui_logs_read",
})


def _process_reader() -> Callable[[], int | None]:
    if sys.platform == "darwin":
        import ctypes

        try:
            rusage = ctypes.CDLL("/usr/lib/libSystem.B.dylib").proc_pid_rusage
        except (OSError, AttributeError):
            return lambda: None
        rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        rusage.restype = ctypes.c_int
        # macOS SDK sys/resource.h, rusage_info_v4: 16-byte UUID then 16
        # uint64s before ri_diskio_bytesread. Reserve the entire V4 output.
        buffer_type = ctypes.c_uint64 * 37

        def darwin() -> int | None:
            buf = buffer_type()
            return buf[18] if rusage(os.getpid(), 4, ctypes.byref(buf)) == 0 else None

        return darwin
    if sys.platform.startswith("linux"):
        def linux() -> int | None:
            with open("/proc/self/io", "rb") as stream:
                for line in stream:
                    if line.startswith(b"read_bytes:"):
                        return int(line.partition(b":")[2])
            return None

        return linux
    return lambda: None


_reader = _process_reader()


def _sample() -> int | None:
    try:
        return _reader()
    except (OSError, ValueError):
        return None


_started = monotonic()
_lock = Lock()
_stats: dict[str, _Stats] = {}
_active = 0
_sequence = 0


@dataclass(slots=True)
class _Span:
    rows: int = 0


@contextmanager
def track_read_op(op_name: str, *, rows: int = 0) -> Iterator[_Span]:
    """Time one outer operation. Safe across awaits; as a decorator use on sync functions only."""
    global _active, _sequence
    span = _Span(rows)
    if type(op_name) is not str or op_name not in _OPS:
        yield span
        return
    # Serialize just the boundaries, including each sample. A later entry
    # changes the sequence even if that entire span finishes before we exit.
    with _lock:
        before = _sample()
        start = monotonic()
        _sequence += 1
        ticket = _sequence if not _active else None
        _active += 1
    try:
        yield span
    finally:
        with _lock:
            end = monotonic()
            after = _sample()
            _active -= 1
            elapsed = (end - start) * 1000
            delta = max(0, after - before) if before is not None and after is not None else 0
            if op_name not in _stats:
                _stats[op_name] = _Stats()
            stats = _stats[op_name]
            stats.calls += 1
            if ticket != _sequence:
                stats.overlap_calls += 1
            else:
                stats.exclusive_read_bytes += delta
            stats.read_bytes += delta
            stats.max_read_bytes = max(stats.max_read_bytes, delta)
            stats.total_ms += elapsed
            stats.max_ms = max(stats.max_ms, elapsed)
            stats.last_at_monotonic = end
            if type(span.rows) is int and span.rows > 0:
                stats.rows_returned += span.rows


def read_stats_snapshot() -> dict:
    """Return detached counters. Uptime is since instrumentation loaded, bytes since process start."""
    with _lock:
        sample = _sample()
        exclusive = sum(op.exclusive_read_bytes for op in _stats.values())
        return {
            "uptime_s": monotonic() - _started,
            "active_count": _active,
            "counter_available": int(sample is not None),
            "total_process_read_bytes": sample or 0,
            "unattributed_read_bytes": max(0, (sample or 0) - exclusive),
            "operations": {name: vars(op).copy() for name, op in _stats.items()},
        }


def requested_read_stats() -> dict:
    """Compact top five on explicit local requests only; no timer or per-call logs."""
    snapshot = read_stats_snapshot()
    ranked = sorted(snapshot["operations"].items(), key=lambda item: -item[1]["exclusive_read_bytes"])
    top = [f"{name}={op['exclusive_read_bytes']}" for name, op in ranked[:5] if op["exclusive_read_bytes"]]
    if top:
        logging.getLogger(__name__).info("Read stats exclusive bytes: %s", " ".join(top))
    return snapshot
