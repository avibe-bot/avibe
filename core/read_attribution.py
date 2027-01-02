"""Process-local I/O diagnostics. Only fixed names and numbers leave here.

Legacy read_bytes is inclusive; exclusive_read_bytes counts whole spans that
never overlapped. The partition instead charges each interval to the *previous*
active set, including intervals inside unfinished spans. Neither measure can
separate an uninstrumented thread's I/O from the process delta.
"""

from __future__ import annotations

import logging
import math
import os
import sys
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import RLock, local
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


# Synchronous worker spans can hand ownership to a nested worker on the
# same thread. Never do this for spans across awaits or copied task contexts.
_WORKERS = frozenset({
    "request_artifact_io", "transcript_mutate", "turn_history", "person_input", "cli_admit",
    "delivery_tx", "terminal_tx", "run_output_tx", "mirror_tx", "watch_snapshot", "definition_compare",
    "tool_edit_io", "tool_write_io", "job_output", "prompt_save", "model_catalog_read", "hub_state_io", "db_commit",
    "fts_maintenance", "wal_checkpoint", "tool_result_compaction", "sqlite_slimming",
    "agent_events_retention", "folder_monitor_in_use",
})
_worker = local()
_OPS = _WORKERS | frozenset({
    "managed_runtime_verify", "running_agents", "sessions_load_state",
    "watch_store_reload", "task_store_reload",
    "job_watch_precheck", "job_watch_locked_check", "scheduler_enqueue", "scheduler_tick",
    "watch_cycle", "watch_reconcile", "transcript_load", "carry_projection",
    "controller_job_pruning", "controller_watch_cursor_pruning",
    "session_runs_list", "session_runs_count", "who_snapshot",
    "recovery_reconcile", "ui_inbox_list", "ui_sessions_list", "ui_messages_tail",
    "ui_turn_summaries", "ui_runs_list", "ui_sse_enrichment", "ui_logs_read",
    "runtime_work_item", "transcript_tool_settle", "tool_read_file", "prompt_snapshot_load",
})
# Synchronous lookup windows subdivide only time outside the named operations.
# These are fixed entry points, never SQL text, arguments or caller-provided keys.
_OUTSIDE_FAMILIES = frozenset({
    "message_get", "message_list", "unread", "event_list", "turn_get", "delivery_get",
    "queue_list", "session_get", "run_get", "skill_scan",
})
# Lower priority than specific lookups. These describe pool checkout windows,
# not the file, query or thread that caused a process-wide read.
_DB_OWNERS = frozenset({
    "db_turns", "db_background", "db_sessions", "db_transcript", "db_vibey",
    "db_notifications", "db_agents", "db_ui", "db_core", "db_storage", "db_other",
})
_LANE_FIELDS = ("scans", "occupied_placeholders", "skipped_backoff", "release_race_rewinds", "immediate_wakes",
                "timer_wakes", "zero_delay_wakes", "workers_started", "backoffs", "cursor_only")
_WATCH_FIELDS = ("reload_calls", "actual_reloads", "resident_rows", "lock_wait_ms", "reload", "fence",
                 "mark_start", "mark_result", "snapshot_persist", "state_flush_retries")
_LOGICAL_FIELDS = {
    "ui_inbox_list": ("counts_only", "targeted", "feed"),
    "request_artifact_io": ("written_bytes", "begins", "removed", "retained"),
    "hub_state_io": ("written_bytes", "read_bytes", "flushes", "event_appends"),
    "model_catalog_read": ("read_bytes", "cache_hits", "cache_misses"),
    "definition_compare": ("compares", "matches", "mismatches", "self_patched"),
    "db_commit": ("commits", "main_db_mtime_changes"),
    "tool_read_file": ("consumed_bytes", "eof_tail_bytes"),
    "prompt_snapshot_load": ("consumed_bytes",),
    "wal_checkpoint": ("busy", "log_frames", "checkpointed_frames"),
}
_Bytes = tuple[int, int]


def _process_reader() -> Callable[[], _Bytes | None]:
    if sys.platform == "darwin":
        import ctypes

        try:
            rusage = ctypes.CDLL("/usr/lib/libSystem.B.dylib").proc_pid_rusage
        except (OSError, AttributeError):
            return lambda: None
        rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        rusage.restype = ctypes.c_int
        # macOS SDK sys/resource.h, rusage_info_v4: 16-byte UUID then 16
        # uint64s before ri_diskio_bytesread and ri_diskio_byteswritten.
        buffer_type = ctypes.c_uint64 * 37

        def darwin() -> _Bytes | None:
            buf = buffer_type()
            return (buf[18], buf[19]) if rusage(os.getpid(), 4, ctypes.byref(buf)) == 0 else None

        return darwin
    if sys.platform.startswith("linux"):
        def linux() -> _Bytes | None:
            with open("/proc/self/io", "rb") as stream:
                fields = dict(line.split() for line in stream)
            if b"read_bytes:" in fields and b"write_bytes:" in fields:
                return int(fields[b"read_bytes:"]), int(fields[b"write_bytes:"])
            return None

        return linux
    return lambda: None


_reader = _process_reader()


def _sample_io() -> _Bytes | None:
    try:
        value = _reader()
        return (value, 0) if isinstance(value, int) else value
    except (OSError, ValueError):
        return None


def _sample() -> int | None:
    value = _sample_io()
    return value[0] if value is not None else None


@dataclass
class _Bucket:
    read_bytes: int = 0
    write_bytes: int = 0


@dataclass
class _Partition:
    watermark: _Bytes | None = None
    startup: _Bytes = (0, 0)
    outside: _Bucket = field(default_factory=_Bucket)
    families: Counter[str] = field(default_factory=Counter)
    db_owners: Counter[str] = field(default_factory=Counter)
    outside_by_family: dict[str, _Bucket] = field(default_factory=dict)
    single: dict[str, _Bucket] = field(default_factory=dict)
    overlap_same: dict[str, _Bucket] = field(default_factory=dict)
    overlap_multi: _Bucket = field(default_factory=_Bucket)
    active: Counter[str] = field(default_factory=Counter)
    sampling: bool = False

    def advance(self) -> _Bytes | None:
        # A pool finalizer can run during allocation, including while we're
        # assigning this delta. Close its window but don't sample recursively.
        if self.sampling:
            return None
        self.sampling = True
        try:
            return self._advance()
        finally:
            self.sampling = False

    def _advance(self) -> _Bytes | None:
        current = _sample_io()
        if current is None:
            return None
        if self.watermark is None:
            self.startup = self.watermark = current
            return current
        before = self.watermark
        current = max(before[0], current[0]), max(before[1], current[1])
        if not self.active:
            bucket = self.outside
            if self.families:
                family = next(iter(self.families)) if len(self.families) == 1 else "mixed"
            else:
                family = next(iter(self.db_owners), "other") if len(self.db_owners) < 2 else "db_mixed"
            detail = self.outside_by_family.setdefault(family, _Bucket())
            detail.read_bytes += current[0] - before[0]
            detail.write_bytes += current[1] - before[1]
        elif len(self.active) == 1:
            op, count = next(iter(self.active.items()))
            group = self.single if count == 1 else self.overlap_same
            bucket = group.setdefault(op, _Bucket())
        else:
            bucket = self.overlap_multi
        bucket.read_bytes += current[0] - before[0]
        bucket.write_bytes += current[1] - before[1]
        self.watermark = current
        return current

    def snapshot(self) -> dict:
        return {
            "outside": vars(self.outside).copy(), "overlap_multi": vars(self.overlap_multi).copy(),
            "outside_by_family": {key: vars(value).copy() for key, value in self.outside_by_family.items()},
            "single": {key: vars(value).copy() for key, value in self.single.items()},
            "overlap_same": {key: vars(value).copy() for key, value in self.overlap_same.items()},
            "active": dict(self.active), "in_flight": sum(self.active.values()),
        }


_started = monotonic()
# SQLAlchemy can return a leaked connection from a GC callback while the
# collecting thread itself holds the diagnostics lock.
_lock = RLock()
_stats: dict[str, _Stats] = {}
_partition = _Partition()
_partition.advance()
_sequence = 0
_lanes: dict[str, dict[str, int]] = {}
_watch = dict.fromkeys(_WATCH_FIELDS, 0)
_logical = {key: dict.fromkeys(fields, 0) for key, fields in _LOGICAL_FIELDS.items()}


def db_checkout(owner: str) -> Callable[[], None]:
    """Return a closer for this particular checkout, independent of thread."""
    if type(owner) is not str or owner not in _DB_OWNERS:
        owner = "db_other"
    with _lock:
        part = _partition
        if not part.active and not part.families and not part.db_owners[owner]:
            part.advance()
        part.db_owners[owner] += 1

    def close() -> None:
        with _lock:
            if part.db_owners[owner] == 1:
                try:
                    if not part.active and not part.families:
                        part.advance()
                finally:
                    del part.db_owners[owner]
            else:
                part.db_owners[owner] -= 1

    return close


@contextmanager
def outside_read_family(name: str) -> Iterator[None]:
    """Split the outside bucket without changing operation overlap or exclusivity.

    A named span can start or end on another thread during a lookup. Remember
    the family even inside it, but only sample transitions in uncovered time.
    """
    if type(name) is not str or name not in _OUTSIDE_FAMILIES:
        yield
        return
    with _lock:
        if not _partition.active and not _partition.families[name]:
            _partition.advance()
        _partition.families[name] += 1
    try:
        yield
    finally:
        with _lock:
            if not _partition.active and _partition.families[name] == 1:
                _partition.advance()
            _partition.families[name] -= 1
            if not _partition.families[name]:
                del _partition.families[name]


def count_runtime(lane, key: str) -> None:
    from core.runtime_work import RuntimeWorkLane

    if type(lane) is RuntimeWorkLane and key in _LANE_FIELDS:
        with _lock:
            if lane.value not in _lanes:
                _lanes[lane.value] = dict.fromkeys(_LANE_FIELDS, 0)
            _lanes[lane.value][key] += 1


def count_watch(key: str, value: float = 1) -> None:
    if key in _watch and type(value) in (int, float) and value >= 0 and math.isfinite(value):
        with _lock:
            _watch[key] += value


def count_logical(op: str, **counts: int) -> None:
    if type(op) is str and op in _logical:
        with _lock:
            counters = _logical[op]
            for key, value in counts.items():
                if key in counters and type(value) is int and value > 0:
                    counters[key] += value


@dataclass(slots=True)
class _Span:
    write_delta: int = field(default=0, init=False)
    rows: int = 0
    consumed_bytes: int = 0
    eof_tail_bytes: int = 0
    busy: int = 0
    log_frames: int = 0
    checkpointed_frames: int = 0
    closed: bool = False


_RELOAD_OWNER = {"watch_cycle": "watch_store_reload", "watch_reconcile": "watch_store_reload",
                 "scheduler_tick": "task_store_reload"}
_reload_owner: ContextVar[tuple[str, _Span] | None] = ContextVar("reload_owner", default=None)


@contextmanager
def track_read_op(op_name: str, *, rows: int = 0) -> Iterator[_Span]:
    """Time one outer operation. Safe across awaits; as a decorator use on sync functions only."""
    global _sequence
    span = _Span(rows)
    if type(op_name) is not str or op_name not in _OPS:
        yield span
        return
    # Suppress only a nested mirror load, never an unrelated concurrent one.
    # Copied task contexts may outlive the operation that spawned them.
    owner = _reload_owner.get()
    # An async scheduler owner can span a copied worker context. Do not
    # suspend another thread's span: leave that comparison with its owner.
    if owner and not owner[1].closed and (
        owner[0] == op_name or (op_name == "definition_compare" and not getattr(_worker, "op", None))
    ):
        yield span
        return
    token = _reload_owner.set((_RELOAD_OWNER[op_name], span)) if op_name in _RELOAD_OWNER else None
    previous = getattr(_worker, "op", None)
    worker = op_name in _WORKERS or op_name == "transcript_tool_settle"
    if worker and previous == op_name:
        yield span
        return
    # watch_reconcile can suspend; only its ContextVar follows that coroutine.
    parent = previous if worker else None
    sync_owner = worker or op_name == "watch_cycle"
    if sync_owner:
        _worker.op = op_name
    with _lock:
        before = _partition.advance()
        if parent:
            _partition.active[parent] -= 1
            if not _partition.active[parent]:
                del _partition.active[parent]
        start = monotonic()
        _sequence += 1
        ticket = _sequence if not _partition.active else None
        _partition.active[op_name] += 1
    try:
        yield span
    finally:
        if sync_owner:
            _worker.op = previous
        if token is not None:
            span.closed = True
            _reload_owner.reset(token)
        with _lock:
            end = monotonic()
            after = _partition.advance()
            _partition.active[op_name] -= 1
            if not _partition.active[op_name]:
                del _partition.active[op_name]
            if parent:
                _partition.active[parent] += 1
            if before is not None and after is not None:
                span.write_delta = after[1] - before[1]
            elapsed = (end - start) * 1000
            delta = after[0] - before[0] if before is not None and after is not None else 0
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
            for key in _LOGICAL_FIELDS.get(op_name, ()):
                value = getattr(span, key, 0)
                if type(value) is int and value > 0:
                    _logical[op_name][key] += value


def read_stats_snapshot() -> dict:
    """Return detached counters. Uptime is since instrumentation loaded, bytes since process start."""
    with _lock:
        sample = _partition.advance()
        # Keep a reentrant pool return from advancing only half of the copy.
        _partition.sampling = True
        try:
            partition = _partition.snapshot()
            reads, writes = _partition.watermark or (0, 0)
        finally:
            _partition.sampling = False
        exclusive = sum(op.exclusive_read_bytes for op in _stats.values())
        return {
            "uptime_s": monotonic() - _started,
            "active_count": sum(_partition.active.values()),
            "counter_available": int(sample is not None),
            "total_process_read_bytes": reads,
            "unattributed_read_bytes": max(0, reads - exclusive),
            "operations": {name: vars(op).copy() for name, op in _stats.items()},
            "total_process_write_bytes": writes,
            "startup_read_bytes": _partition.startup[0], "startup_write_bytes": _partition.startup[1],
            "partition": partition,
            "runtime_work": {lane: values.copy() for lane, values in _lanes.items()},
            "watch_store": _watch.copy(),
            "logical": {op: values.copy() for op, values in _logical.items()},
        }


def requested_read_stats() -> dict:
    """Compact top five on explicit local requests only; no timer or per-call logs."""
    snapshot = read_stats_snapshot()
    ranked = sorted(snapshot["operations"].items(), key=lambda item: -item[1]["exclusive_read_bytes"])
    top = [f"{name}={op['exclusive_read_bytes']}" for name, op in ranked[:5] if op["exclusive_read_bytes"]]
    if top:
        logging.getLogger(__name__).info("Read stats exclusive bytes: %s", " ".join(top))
    return snapshot
