"""Run one CI unit-test shard as concurrent lanes on the same runner.

A hosted Linux runner has four vCPUs, while the one-interpreter-per-file suite
is single-threaded and CPU-bound: about 86% of each file's wall time is its own
process CPU (``CI_TEST_METRICS``), and repeated cold interpreter/library startup
across 1,000+ files adds ~13-20% overhead.

On Linux (or when ``CI_UNIT_TEST_PREFORK=1`` is set), this launcher runs a
single-threaded prefork coordinator that:
- runs ``scripts/ci_unit_test_shards.py`` once for ``(shard_index, shard_total)``;
- pre-imports only verified stub-free third-party packages (``pytest``,
  ``pydantic``, ``sqlalchemy``, ``alembic``, ``fastapi``, ``httpx``,
  ``jsonschema``, ``yaml``, ``pytest_asyncio``, ``scripts.ci_pytest_metrics``)
  while keeping every repository module (``core``, ``modules``, ``vibe``,
  ``storage``, ``config``, ``tests``) and optional platform dependency
  unimported;
- freezes GC generations for Copy-on-Write sharing and forks one fresh OS
  process per test file across up to ``LANES`` concurrent dynamic-queue slots
  (longest-file-first);
- on Linux, places each forked child's ephemeral ``TMPDIR`` / ``--basetemp`` on
  RAM-backed ``/dev/shm`` (when writable, executable, with at least 2 GiB free,
  and not disabled via ``CI_UNIT_TEST_NO_TMPFS=1``) and removes each child's
  temp dir immediately on reap so SQLite WAL/``fsync()`` I/O stays off virtual
  disk while bounding memory use; files depending on disk filesystem semantics
  (``user.*`` extended attributes or ext4 ``relatime`` ``st_atime_ns``) stay on
  the default disk ``TMPDIR``.

Every test file still executes in its own isolated OS process with its own
``sys.modules``, per-file ``faulthandler`` watchdog, ``FileMetrics``, JUnit XML
output, and default ``SIGINT`` disposition. When prefork is unavailable or
disabled (``CI_UNIT_TEST_NO_PREFORK=1``), it falls back to spawning ``LANES``
``scripts/ci_unit_tests.sh`` child processes.
"""

from __future__ import annotations

from collections import deque
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import faulthandler
import gc
import json
import logging
import math
import os
from pathlib import Path
import random
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

LANE_RUNNER = Path(__file__).with_name("ci_unit_tests.sh")
SQLITE_TEMPLATE_BUILDER = Path(__file__).with_name("ci_sqlite_templates.py")
DEFAULT_TMPFS_DIR = "/dev/shm"
MIN_TMPFS_FREE_BYTES = 2 * 1024**3
DEFAULT_SPLIT_THRESHOLD_SECONDS = 90.0
DEFAULT_SPLIT_TARGET_SECONDS = 50.0
DEFAULT_SPLIT_SATURATED_RATIO = 0.42
DEFAULT_SPLIT_MAX_THRESHOLD_SECONDS = 180.0
_SHARED_SQLITE_TEMPLATE_ENV_VARS = (
    "AVIBE_CI_SQLITE_STATE_TEMPLATE",
    "AVIBE_CI_SQLITE_SCHEMA_TEMPLATE",
    "AVIBE_CI_SQLITE_PRECUT_TEMPLATE",
    "AVIBE_CI_SQLITE_TEMPLATE_SCRIPT_LOCATION",
    "AVIBE_CI_SQLITE_TEMPLATE_HEADS",
)
RELEASED_SEED_CACHE_ENV = "AVIBE_CI_RELEASED_SEED_CACHE_DIR"
MAX_FAILURE_LOG_LINES = 200
MAX_FAILURE_LOG_LINE_CHARS = 4000
_MAX_RAW_BUFFERED_LINE_CHARS = 65536
# Test files that depend on default disk filesystem semantics (user.* xattr
# support and ext4 relatime st_atime_ns preservation; Linux 6.x /dev/shm tmpfs
# alters st_atime_ns on reads even when user.* xattrs are supported).
DISK_TMP_REQUIRED_TEST_FILES = frozenset({"tests/test_mobile_health.py"})
# Test files that must run whole in a single process rather than concurrent
# sub-file batches:
# - test_catalog_citations.py: primary cost is a process-wide repository scan
#   repeated in every interpreter.
# - test_ios_design_frames_workflow.py: exercises the workflow capture step
#   which binds hardcoded 127.0.0.1:8765, so concurrent batches collide on that
#   loopback port.
UNSPLITTABLE_TEST_FILES = frozenset({
    "tests/scenarios/test_catalog_citations.py",
    "tests/test_ios_design_frames_workflow.py",
})

# Verified stub-free third-party packages pre-imported once before os.fork().
# Repository modules (core, modules, vibe, storage, config, tests) and optional
# platform dependencies mutated in sys.modules by tests (aiohttp, slack_sdk,
# psutil, py_vapid, pywebpush) are intentionally excluded so every forked child
# starts with an unpolluted repository import slate.
PREFORK_SAFE_MODULES = (
    "pytest",
    "pydantic",
    "sqlalchemy",
    "alembic",
    "fastapi",
    "httpx",
    "httpcore",
    "h11",
    "urllib3",
    "requests",
    "jwt",
    "cryptography",
    "cryptography.x509",
    "cryptography.hazmat.primitives.asymmetric.ed25519",
    "cryptography.hazmat.primitives.asymmetric.x25519",
    "cryptography.hazmat.primitives.ciphers.aead",
    "uvicorn",
    "starlette",
    "starlette.testclient",
    "dateutil.parser",
    "dotenv",
    "markdown_it",
    "prometheus_client",
    "ijson",
    "jsonschema",
    "yaml",
    "pytest_asyncio",
)
_PRECOMPILE_REPO_DIRS = ("config", "core", "storage", "vibe", "modules")


@dataclass
class _PlannedFile:
    path: str
    budget: int
    baseline: str
    weight: float = 1.0
    batch_index: int | None = None
    batch_count: int = 1

    @property
    def display_name(self) -> str:
        if self.batch_count > 1 and self.batch_index is not None:
            return f"{self.path} [batch {self.batch_index + 1}/{self.batch_count}]"
        return self.path


@dataclass
class _RunningChild:
    slot: int
    pid: int
    item: _PlannedFile
    started_at: float
    stdout_fd: int
    stderr_fd: int
    tmp_dir: Path | None = None
    stdout_buf: bytearray = field(default_factory=bytearray)
    stderr_buf: bytearray = field(default_factory=bytearray)


def _file_timeout_floor() -> int:
    raw = os.environ.get("CI_TEST_FILE_TIMEOUT_SECONDS", "300")
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"CI_TEST_FILE_TIMEOUT_SECONDS must be a positive integer, got: {raw}")
    return int(raw)


def _plan_shard_files(shard_index: int, shard_total: int, floor: int) -> list[_PlannedFile]:
    planner = Path("scripts/ci_unit_test_shards.py")
    proc = subprocess.run(
        [sys.executable, str(planner), f"--budget-floor={floor}", str(shard_index), str(shard_total)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        print("Unit file planning failed", file=sys.stderr)
        raise SystemExit(1)
    planned: list[_PlannedFile] = []
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t")
        path = parts[0]
        if not path:
            continue
        raw_budget = parts[1] if len(parts) > 1 else ""
        budget = int(raw_budget) if raw_budget.isdigit() and int(raw_budget) > 0 else floor
        baseline = parts[2] if len(parts) > 2 else ""
        planned.append(_PlannedFile(path=path, budget=budget, baseline=baseline))
    if not planned:
        print("Empty unit file plan", file=sys.stderr)
        raise SystemExit(1)
    return planned


def _split_threshold_seconds() -> float:
    if os.environ.get("CI_UNIT_TEST_NO_SPLIT") == "1":
        return 0.0
    raw = os.environ.get("CI_UNIT_TEST_SPLIT_THRESHOLD_SECONDS", str(int(DEFAULT_SPLIT_THRESHOLD_SECONDS))).strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SPLIT_THRESHOLD_SECONDS
    return max(0.0, value)


def _split_target_seconds() -> float:
    raw = os.environ.get("CI_UNIT_TEST_SPLIT_TARGET_SECONDS", str(int(DEFAULT_SPLIT_TARGET_SECONDS))).strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SPLIT_TARGET_SECONDS
    return max(1.0, value)


def _planning_weights(planned: list[_PlannedFile]) -> tuple[dict[str, float], dict[str, float]]:
    """Return ``(ordering_weights, measured_durations)`` for planned files.

    ``ordering_weights`` includes structural fallbacks for unmeasured files so LPT
    ordering still works; ``measured_durations`` contains only real recorded
    durations in seconds so sub-file splitting never mistakes a unitless
    structural weight for wall seconds.
    """
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    weights: dict[str, float] = {}
    measured: dict[str, float] = {}
    try:
        from scripts.ci_unit_test_shards import (
            DEFAULT_PLANNING_WEIGHTS_PATH,
            expected_seconds,
            load_timings,
        )

        timings = load_timings()
        planning = timings
        if (
            os.environ.get("CI_UNIT_SHARD_WEIGHTS") == "true"
            or os.environ.get("CI_PR_SHARD_WEIGHTS") == "true"
        ):
            planning_overrides = load_timings(DEFAULT_PLANNING_WEIGHTS_PATH)
            if planning_overrides:
                planning = {**timings, **planning_overrides}
        measured = dict(planning)
        paths = [Path(item.path) for item in planned if Path(item.path).is_file()]
        if paths:
            weights = expected_seconds(paths, planning)
    except Exception:
        weights = {}
        measured = {}
    return weights, measured


def _item_weight(item: _PlannedFile, weights: dict[str, float]) -> float:
    if item.path in weights:
        return weights[item.path]
    try:
        if item.baseline:
            return float(item.baseline)
    except ValueError:
        pass
    return 1.0


def _item_measured_seconds(item: _PlannedFile, measured: dict[str, float]) -> float | None:
    if item.path in measured:
        return measured[item.path]
    try:
        if item.baseline:
            return float(item.baseline)
    except ValueError:
        pass
    return None


def _order_planned_descending(planned: list[_PlannedFile]) -> list[_PlannedFile]:
    """Order planned files heaviest-first (LPT) so dynamic slots minimize tail time.

    ``scripts/ci_unit_test_shards.py`` sorts each shard's output alphabetically;
    restoring descending planning weights ensures long files start immediately
    and short files backfill idle slots at the end.
    """
    weights, _measured = _planning_weights(planned)
    return sorted(planned, key=lambda item: (-_item_weight(item, weights), item.path))


def _expand_and_order_tasks(planned: list[_PlannedFile], lanes: int) -> list[_PlannedFile]:
    """Split straggler mega-slow files into parallel sub-file batches and sort heaviest-first (LPT).

    Splitting adds per-batch module import and collection overhead, so it only
    triggers when a file's measured duration exceeds both the base threshold and
    ``per_lane_avg * DEFAULT_SPLIT_SATURATED_RATIO`` -- keeping balanced files
    whole on saturated shards while splitting genuine mega-files (e.g. >165s on
    a ~395s/lane full shard) into 2 batches and narrow TIA stragglers into up to
    ``lanes`` batches so no single file creates a straggler tail.
    """
    weights, measured = _planning_weights(planned)
    threshold = _split_threshold_seconds() if lanes > 1 else 0.0
    target = _split_target_seconds()
    total_weight = sum(_item_weight(item, weights) for item in planned)
    per_lane_avg = total_weight / lanes if lanes > 0 else total_weight
    effective_threshold = (
        min(
            max(threshold, per_lane_avg * DEFAULT_SPLIT_SATURATED_RATIO),
            max(threshold, DEFAULT_SPLIT_MAX_THRESHOLD_SECONDS),
        )
        if threshold > 0.0
        else 0.0
    )
    effective_target = max(target, per_lane_avg * 0.5)
    tasks: list[_PlannedFile] = []
    for item in planned:
        weight = _item_weight(item, weights)
        measured_secs = _item_measured_seconds(item, measured)
        normalized = _normalize_test_relpath(item.path)
        if (
            effective_threshold > 0.0
            and normalized not in UNSPLITTABLE_TEST_FILES
            and measured_secs is not None
            and measured_secs >= effective_threshold
        ):
            batch_count = min(lanes, max(2, math.ceil(measured_secs / effective_target)))
            batch_weight = weight / batch_count
            for batch_index in range(batch_count):
                tasks.append(
                    _PlannedFile(
                        path=item.path,
                        budget=item.budget,
                        baseline=item.baseline,
                        weight=batch_weight,
                        batch_index=batch_index,
                        batch_count=batch_count,
                    )
                )
        else:
            tasks.append(
                _PlannedFile(
                    path=item.path,
                    budget=item.budget,
                    baseline=item.baseline,
                    weight=weight,
                )
            )
    return sorted(tasks, key=lambda task: (-task.weight, task.path, task.batch_index or 0))


def _post_exit_drain_seconds() -> float:
    raw = os.environ.get("CI_UNIT_TEST_POST_EXIT_DRAIN_SECONDS", "0.25")
    try:
        value = float(raw)
        return max(0.01, value)
    except ValueError:
        return 0.25


def _should_use_prefork() -> bool:
    if os.environ.get("CI_UNIT_TEST_NO_PREFORK") == "1":
        return False
    if not hasattr(os, "fork"):
        return False
    if os.environ.get("CI_UNIT_TEST_PREFORK") == "1":
        return True
    return sys.platform.startswith("linux")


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


def _normalize_test_relpath(path: str) -> str:
    return Path(path).as_posix().removeprefix("./")


def _use_tmpfs_for_file(path: str, *, tmpfs_root: Path | None) -> bool:
    if tmpfs_root is None:
        return False
    return _normalize_test_relpath(path) not in DISK_TMP_REQUIRED_TEST_FILES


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


def _preimport_safe_modules() -> bool:
    """Import stub-free dependencies once before forking.

    Returns False if pre-importing cannot keep the parent single-threaded or if
    pytest / FileMetrics are unavailable, allowing a safe subprocess fallback.
    """
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        import pytest as _pytest  # noqa: F401
        from scripts.ci_pytest_metrics import FileMetrics as _FileMetrics  # noqa: F401
    except Exception:
        return False
    if not os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        for mod_name in PREFORK_SAFE_MODULES:
            try:
                __import__(mod_name)
            except Exception:
                pass
    if threading.active_count() != 1:
        return False
    gc.collect()
    if hasattr(gc, "freeze"):
        gc.freeze()
    return True


def _precompile_repo_bytecode(lanes: int) -> None:
    """Compile repo .py files to .pyc once before forking so lanes avoid 4-way cold compiles."""
    if sys.dont_write_bytecode or os.environ.get("CI_UNIT_TEST_NO_PRECOMPILE") == "1":
        return
    cwd = Path.cwd()
    targets = [str(cwd / name) for name in _PRECOMPILE_REPO_DIRS if (cwd / name).is_dir()]
    if not targets:
        return
    workers = max(1, min(lanes, 4))
    try:
        subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "-j", str(workers), *targets],
            cwd=cwd,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass


def _make_single_file_collect_plugin(file_path: str):
    """Prevent pytest Package.collect() from scanning all sibling test files for a single-file run."""
    abs_target = Path(file_path).absolute()
    res_target = abs_target.resolve()
    targets = frozenset({abs_target, res_target})
    ancestors = frozenset(abs_target.parents) | frozenset(res_target.parents)

    class _SingleFileCollectPlugin:
        def pytest_ignore_collect(self, collection_path: Path, config):
            if collection_path in targets or collection_path in ancestors:
                return None
            if collection_path.name in ("__init__.py", "conftest.py") and collection_path.parent in ancestors:
                return None
            return True

    return _SingleFileCollectPlugin()


def _utc_timestamp(epoch_seconds: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if epoch_seconds is None else epoch_seconds, tz=timezone.utc)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{dt.microsecond // 1000:03d}Z"


def _redact_failure_log_text(text: str) -> str:
    """Apply Avibe's provider/diagnostic redaction to rendered failure logs on failure only."""
    repo_root = str(Path(__file__).resolve().parents[1])
    added_root = repo_root not in sys.path
    if added_root:
        sys.path.append(repo_root)
    try:
        from core.agent_core.ai.errors import redact_provider_text

        return redact_provider_text(text)
    except Exception:
        return text
    finally:
        if added_root:
            try:
                sys.path.remove(repo_root)
            except ValueError:
                pass


class _BoundedFailureLogHandler(logging.Handler):
    """Capture INFO+ log records in a bounded ring buffer for failed tests."""

    def __init__(self, max_lines: int = MAX_FAILURE_LOG_LINES) -> None:
        super().__init__(level=logging.INFO)
        self._max_lines = max(1, max_lines)
        self._lines: deque[str] = deque(maxlen=self._max_lines)
        self._total_lines = 0

    def _format_record(self, record: logging.LogRecord) -> str:
        ts = _utc_timestamp(record.created)
        msg = record.getMessage()
        if record.exc_info and (not isinstance(record.exc_info, tuple) or record.exc_info[0] is not None):
            exc_text = record.exc_text or logging.Formatter().formatException(record.exc_info)
            if exc_text:
                msg = f"{msg}\n{exc_text}" if msg else exc_text
        if record.stack_info:
            msg = f"{msg}\n{record.stack_info}" if msg else record.stack_info
        return f"{ts} {record.levelname} {record.name}: {msg}"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = self._format_record(record)
        except Exception:
            return
        for raw_line in formatted.splitlines() or [""]:
            if len(raw_line) > _MAX_RAW_BUFFERED_LINE_CHARS:
                raw_line = raw_line[: _MAX_RAW_BUFFERED_LINE_CHARS - 3] + "..."
            self._total_lines += 1
            self._lines.append(raw_line)

    def reset(self) -> None:
        self.acquire()
        try:
            self._lines.clear()
            self._total_lines = 0
        finally:
            self.release()

    def drain_bounded(self) -> str:
        self.acquire()
        try:
            if not self._lines:
                return ""
            if self._total_lines <= self._max_lines:
                lines = list(self._lines)
            else:
                keep = max(0, self._max_lines - 1)
                kept = list(self._lines)[-keep:] if keep else []
                omitted = self._total_lines - len(kept)
                lines = [
                    f"... ({omitted} earlier log line(s) omitted; showing last {len(kept)} of {self._total_lines}) ...",
                    *kept,
                ]
            self._lines.clear()
            self._total_lines = 0
        finally:
            self.release()
        redacted = _redact_failure_log_text("\n".join(lines))
        bounded = [
            line[: MAX_FAILURE_LOG_LINE_CHARS - 3] + "..." if len(line) > MAX_FAILURE_LOG_LINE_CHARS else line
            for line in redacted.splitlines()
        ]
        return "\n".join(bounded[: self._max_lines])


def _inherits_root_threshold(logger: logging.Logger) -> bool:
    """Return True iff ``logger`` has no explicit level override and propagates to root."""
    cur: logging.Logger | None = logger
    while cur is not None:
        if cur.parent is None:
            return True
        if cur.level != logging.NOTSET or not cur.propagate:
            return False
        cur = cur.parent
    return False


def _reaches_root(logger: logging.Logger) -> bool:
    """Return True iff records emitted by ``logger`` propagate to the root logger."""
    cur: logging.Logger | None = logger
    while cur is not None:
        if cur.parent is None:
            return True
        if not cur.propagate:
            return False
        cur = cur.parent
    return False


def _make_failure_info_log_plugin(max_lines: int = MAX_FAILURE_LOG_LINES):
    """Build a pytest plugin that attaches bounded INFO+ logs only to failed test reports.

    Instead of mutating ``root.level`` or existing handlers (which perturbs
    ``caplog`` defaults, logger-scoped ``caplog.at_level(...)`` contexts, and
    root-level snapshots), observe ``INFO+`` logs passively at ``logging.Logger``:
    - records that are already enabled are mirrored at ``callHandlers``;
    - ``INFO+`` records that would be dropped only because a propagating logger
      inherits a stricter root threshold are recorded directly into the bounded
      failure-only buffer without entering ``caplog`` or other handlers.
    """
    import pytest

    class _FailureInfoLogPlugin:
        def __init__(self) -> None:
            self._handler = _BoundedFailureLogHandler(max_lines=max_lines)
            self._active = False
            self._installed: tuple | None = None

        def _record_dropped(
            self,
            logger: logging.Logger,
            level: int,
            msg,
            args: tuple,
            kwargs: dict,
        ) -> None:
            if (
                not self._active
                or logger.disabled
                or logger.manager.disable >= level
                or not _inherits_root_threshold(logger)
            ):
                return
            try:
                exc_info = kwargs.get("exc_info")
                if exc_info:
                    if isinstance(exc_info, BaseException):
                        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
                    elif not isinstance(exc_info, tuple):
                        exc_info = sys.exc_info()
                sinfo = None
                if kwargs.get("stack_info"):
                    try:
                        stacklevel = kwargs.get("stacklevel", 1)
                        effective_stacklevel = (
                            max(1, stacklevel) + 2
                            if isinstance(stacklevel, int) and not isinstance(stacklevel, bool)
                            else 3
                        )
                        _, _, _, sinfo = logger.findCaller(True, effective_stacklevel)
                    except Exception:
                        sinfo = None
                record = logger.makeRecord(
                    logger.name,
                    level,
                    "(captured)",
                    0,
                    msg,
                    args,
                    exc_info,
                    "(captured)",
                    kwargs.get("extra"),
                    sinfo,
                )
                cur: logging.Logger | None = logger
                while cur is not None:
                    if not cur.filter(record):
                        return
                    cur = cur.parent if cur.propagate else None
                self._handler.handle(record)
            except Exception:
                return

        def pytest_configure(self, config) -> None:
            if self._installed is not None:
                return
            plugin = self
            orig_info = logging.Logger.info
            orig_log = logging.Logger.log
            orig_call_handlers = logging.Logger.callHandlers

            def _bump_stacklevel(kwargs: dict) -> dict:
                stacklevel = kwargs.get("stacklevel", 1)
                if isinstance(stacklevel, int) and not isinstance(stacklevel, bool):
                    return {**kwargs, "stacklevel": max(1, stacklevel) + 1}
                return kwargs

            def _wrapped_info(logger: logging.Logger, msg, *args, **kwargs) -> None:
                if logger.isEnabledFor(logging.INFO):
                    orig_info(logger, msg, *args, **_bump_stacklevel(kwargs))
                    return
                plugin._record_dropped(logger, logging.INFO, msg, args, kwargs)

            def _wrapped_log(logger: logging.Logger, level, msg, *args, **kwargs) -> None:
                if isinstance(level, int) and level >= logging.INFO and not logger.isEnabledFor(level):
                    plugin._record_dropped(logger, level, msg, args, kwargs)
                    return
                orig_log(logger, level, msg, *args, **_bump_stacklevel(kwargs))

            def _wrapped_call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
                if plugin._active and record.levelno >= logging.INFO and _reaches_root(logger):
                    plugin._handler.handle(record)
                orig_call_handlers(logger, record)

            logging.Logger.info = _wrapped_info
            logging.Logger.log = _wrapped_log
            logging.Logger.callHandlers = _wrapped_call_handlers
            self._installed = (
                orig_info,
                orig_log,
                orig_call_handlers,
                _wrapped_info,
                _wrapped_log,
                _wrapped_call_handlers,
            )

        def pytest_unconfigure(self, config) -> None:
            self._active = False
            if self._installed is None:
                return
            (
                orig_info,
                orig_log,
                orig_call_handlers,
                wrapped_info,
                wrapped_log,
                wrapped_call_handlers,
            ) = self._installed
            if logging.Logger.info is wrapped_info:
                logging.Logger.info = orig_info
            if logging.Logger.log is wrapped_log:
                logging.Logger.log = orig_log
            if logging.Logger.callHandlers is wrapped_call_handlers:
                logging.Logger.callHandlers = orig_call_handlers
            self._installed = None

        @contextlib.contextmanager
        def _capture_phase(self, *, is_setup: bool = False):
            if is_setup:
                self._handler.reset()
            prev_active = self._active
            self._active = True
            try:
                yield
            finally:
                self._active = prev_active

        @pytest.hookimpl(wrapper=True, trylast=True)
        def pytest_runtest_setup(self, item):
            with self._capture_phase(is_setup=True):
                return (yield)

        @pytest.hookimpl(wrapper=True, trylast=True)
        def pytest_runtest_call(self, item):
            with self._capture_phase():
                return (yield)

        @pytest.hookimpl(wrapper=True, trylast=True)
        def pytest_runtest_teardown(self, item):
            with self._capture_phase():
                return (yield)

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_makereport(self, item, call):
            report = yield
            if report.failed:
                section = self._handler.drain_bounded()
                if section:
                    report.sections.append((f"Captured INFO log {report.when}", section))
            if call.when == "teardown":
                self._handler.reset()
            return report

    return _FailureInfoLogPlugin()


def _make_subfile_slice_plugin(batch_index: int, batch_count: int):
    """Build a deterministic pytest collection slicer for one batch of a split file.

    Runs ``trylast=True`` (after ``_pytest.mark`` evaluates ``-m "not integration"``),
    partitioning collected items round-robin across ``batch_count`` independent child
    processes so every test item executes in exactly one batch.
    """
    import pytest

    class _SubfileSlicePlugin:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config, items) -> None:
            if not items:
                return
            selected = [item for idx, item in enumerate(items) if idx % batch_count == batch_index]
            deselected = [item for idx, item in enumerate(items) if idx % batch_count != batch_index]
            if deselected:
                config.hook.pytest_deselected(items=deselected)
            items[:] = selected

    return _SubfileSlicePlugin()


def _prepare_shard_sqlite_templates(
    tmpfs_root: Path | None,
) -> tuple[dict[str, str], Path | None]:
    """Build read-only SQLite templates once per shard via a short-lived subprocess.

    Running the builder in a child interpreter keeps ``storage``, ``config``,
    ``core``, and ``vibe`` completely absent from the prefork coordinator's
    ``sys.modules``. Returns ``(env_updates, owned_dir_to_cleanup)``.
    """
    if os.environ.get("CI_UNIT_TEST_NO_SQLITE_TEMPLATES") == "1":
        return {}, None
    if not (
        SQLITE_TEMPLATE_BUILDER.is_file()
        and Path("storage/migrations.py").is_file()
        and Path("storage/importer.py").is_file()
    ):
        return {}, None

    owned_dir: Path | None = None
    if tmpfs_root is not None:
        template_dir = tmpfs_root / "sqlite-templates"
        try:
            template_dir.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return {}, None
    else:
        try:
            template_dir = Path(tempfile.mkdtemp(prefix=f"avibe-ci-sqlite-templates-{os.getpid()}-"))
            owned_dir = template_dir
        except OSError:
            return {}, None

    builder_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            *_SHARED_SQLITE_TEMPLATE_ENV_VARS,
            "CI_TEST_METRICS_MODULES",
            "CI_TEST_METRICS_FILE",
            "AVIBE_CI_CHILD_MODULES_DIR",
            "AVIBE_CI_JUNIT_DIR",
            "CI_UNIT_TEST_SELECTED_FILES",
        }
    }
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(SQLITE_TEMPLATE_BUILDER), str(template_dir)],
            cwd=Path.cwd(),
            env=builder_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Warning: shard SQLite template build skipped ({exc}).", file=sys.stderr, flush=True)
        if owned_dir is not None:
            _rmtree_best_effort(owned_dir)
        return {}, None

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:]
        suffix = f": {detail[0]}" if detail else ""
        print(
            f"Warning: shard SQLite template build exited {proc.returncode}; falling back to per-file templates{suffix}.",
            file=sys.stderr,
            flush=True,
        )
        if owned_dir is not None:
            _rmtree_best_effort(owned_dir)
        return {}, None

    try:
        manifest = json.loads((template_dir / "manifest.json").read_text(encoding="utf-8"))
        script_location = manifest.get("script_location")
        heads = manifest.get("heads")
        if (
            not isinstance(script_location, str)
            or not script_location
            or not isinstance(heads, list)
            or not heads
            or not all(isinstance(h, str) and h for h in heads)
        ):
            raise ValueError("incomplete template manifest")
        env_updates: dict[str, str] = {
            "AVIBE_CI_SQLITE_TEMPLATE_SCRIPT_LOCATION": script_location,
            "AVIBE_CI_SQLITE_TEMPLATE_HEADS": ",".join(heads),
        }
        built_names: list[str] = []
        for field_name, env_var, label in (
            ("state_template", "AVIBE_CI_SQLITE_STATE_TEMPLATE", "state"),
            ("schema_template", "AVIBE_CI_SQLITE_SCHEMA_TEMPLATE", "schema"),
            ("precut_template", "AVIBE_CI_SQLITE_PRECUT_TEMPLATE", "precut"),
        ):
            value = manifest.get(field_name)
            if isinstance(value, str) and value and Path(value).is_file():
                env_updates[env_var] = value
                built_names.append(label)
        if not built_names:
            raise ValueError("no SQLite template files produced")
    except Exception as exc:
        print(f"Warning: ignoring invalid shard SQLite template manifest ({exc}).", file=sys.stderr, flush=True)
        if owned_dir is not None:
            _rmtree_best_effort(owned_dir)
        return {}, None

    elapsed = time.monotonic() - started
    print(
        f"Prepared shard read-only SQLite templates ({', '.join(built_names)}) in {elapsed:.2f}s at {template_dir}.",
        flush=True,
    )
    return env_updates, owned_dir


def _prepare_released_seed_cache_dir(tmpfs_root: Path | None) -> tuple[dict[str, str], Path | None]:
    """Create a shard-local directory for caching immutable pre-move released seeds."""
    if os.environ.get("CI_UNIT_TEST_NO_RELEASED_SEED_CACHE") == "1":
        return {}, None
    if not Path("tests/fixtures/device_moved_home.py").is_file():
        return {}, None
    if tmpfs_root is not None:
        cache_dir = tmpfs_root / "released-seeds"
        try:
            cache_dir.mkdir(mode=0o700, exist_ok=True)
            return {RELEASED_SEED_CACHE_ENV: str(cache_dir)}, None
        except OSError:
            return {}, None
    try:
        cache_dir = Path(tempfile.mkdtemp(prefix=f"avibe-ci-released-seeds-{os.getpid()}-"))
        return {RELEASED_SEED_CACHE_ENV: str(cache_dir)}, cache_dir
    except OSError:
        return {}, None


def _run_child_test_file(
    item: _PlannedFile,
    stdout_w: int,
    stderr_w: int,
    close_fds: list[int],
    *,
    child_tmp: Path | None = None,
    manage_child_hook: bool = True,
    shared_env: dict[str, str] | None = None,
) -> None:
    """Execute one test file (or split sub-file batch) inside a freshly forked OS process and exit."""
    for fd in close_fds:
        try:
            os.close(fd)
        except OSError:
            pass
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    os.dup2(stdout_w, 1)
    os.dup2(stderr_w, 2)
    os.close(stdout_w)
    os.close(stderr_w)

    # Restore standard Python SIGINT handling and default SIGTERM in the child.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    random.seed()
    # Prevent an outer TIA selection from leaking into tests that spawn nested
    # unit-test shard/lane runners against miniature fixture repositories.
    os.environ.pop("CI_UNIT_TEST_SELECTED_FILES", None)
    if shared_env:
        os.environ.update(shared_env)

    if child_tmp is not None:
        child_tmp_str = str(child_tmp)
        os.environ["TMPDIR"] = child_tmp_str
        os.environ["TEMP"] = child_tmp_str
        os.environ["TMP"] = child_tmp_str
        tempfile.tempdir = None

    started_at = time.perf_counter()
    diagnostics = os.fdopen(os.dup(2), "w", encoding="utf-8", errors="replace")
    faulthandler.enable(file=diagnostics)
    faulthandler.dump_traceback_later(item.budget, file=diagnostics, exit=True)

    import pytest
    from scripts.ci_pytest_metrics import FileMetrics

    argv = [
        item.path,
        "-m", "not integration",
        "-p", "no:randomly",
        "-p", "no:faulthandler",
        "-o", "addopts=",
        "-v",
    ]
    if child_tmp is not None:
        # A long file can fill the shared tmpfs with successful cases' SQLite
        # copies before the parent can reap even one child. Keep failed cases
        # and module/session templates until the normal child cleanup.
        argv.extend([f"--basetemp={child_tmp / 'pytest'}", "-o", "tmp_path_retention_policy=failed"])
    sys.argv = ["pytest", *argv]
    split_batch = (
        (item.batch_index, item.batch_count)
        if item.batch_count > 1 and item.batch_index is not None
        else None
    )
    with FileMetrics(
        item.path,
        started_at,
        manage_child_hook=manage_child_hook,
        split_batch=split_batch,
    ) as metrics:
        failure_logs = _make_failure_info_log_plugin()
        plugins = [metrics, failure_logs, _make_single_file_collect_plugin(item.path)]
        if split_batch is not None:
            plugins.append(_make_subfile_slice_plugin(split_batch[0], split_batch[1]))
        exit_code = int(pytest.main(argv, plugins=plugins))
        metrics.emit(diagnostics, exit_code)
    try:
        diagnostics.flush()
    except OSError:
        pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except OSError:
        pass
    # Use sys.exit (not os._exit) so leaked non-daemon threads still trigger
    # the per-file shutdown watchdog, matching scripts/ci_unit_tests.sh.
    sys.exit(exit_code)


def _write_lane_line(out_buf, slot: int, raw_line: bytes) -> None:
    out_buf.write(f"[lane {slot}] ".encode() + raw_line)
    out_buf.flush()


def _drain_fd(fd: int, buf: bytearray) -> tuple[list[bytes], bool]:
    """Read available non-blocking bytes and return (complete_lines, eof)."""
    eof = False
    while True:
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            break
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                break
            eof = True
            break
        if not chunk:
            eof = True
            break
        buf.extend(chunk)
    lines: list[bytes] = []
    while True:
        nl = buf.find(b"\n")
        if nl == -1:
            break
        lines.append(bytes(buf[: nl + 1]))
        del buf[: nl + 1]
    if eof and buf:
        lines.append(bytes(buf) + b"\n")
        buf.clear()
    return lines, eof


def _decode_wait_status(status: int) -> int:
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1


def _run_prefork_lanes(shard_index: int, shard_total: int, lanes: int) -> int:
    floor = _file_timeout_floor()
    planned_files = _plan_shard_files(shard_index, shard_total, floor)
    planned = _expand_and_order_tasks(planned_files, lanes)
    effective_lanes = max(1, min(lanes, len(planned)))
    post_exit_drain = _post_exit_drain_seconds()
    _precompile_repo_bytecode(effective_lanes)
    if not _preimport_safe_modules():
        return _run_subprocess_lanes(shard_index, shard_total, max(1, min(lanes, len(planned_files))))
    os.environ.pop("CI_UNIT_TEST_SELECTED_FILES", None)
    # Never inherit an outer shard's template or seed cache paths into nested runs.
    for var in (*_SHARED_SQLITE_TEMPLATE_ENV_VARS, RELEASED_SEED_CACHE_ENV):
        os.environ.pop(var, None)

    out_buf = sys.stdout.buffer
    err_buf = sys.stderr.buffer
    pending = deque(planned)
    free_slots: deque[int] = deque(range(effective_lanes))
    active: dict[int, _RunningChild] = {}
    selector = selectors.DefaultSelector()

    slot_passed = [0] * effective_lanes
    slot_empty: list[list[str]] = [[] for _ in range(effective_lanes)]
    slot_failed: list[list[tuple[str, int]]] = [[] for _ in range(effective_lanes)]
    file_outcomes: dict[str, list[tuple[int, int, str]]] = {}
    selected = 0
    cancelled_signal: int | None = None

    def _forward_signal(signum: int, _frame) -> None:
        nonlocal cancelled_signal
        if cancelled_signal is None:
            cancelled_signal = signum
        pending.clear()
        for child in list(active.values()):
            try:
                os.kill(child.pid, signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    def _relay_output(child: _RunningChild, fd: int, is_stderr: bool) -> bool:
        buf = child.stderr_buf if is_stderr else child.stdout_buf
        lines, eof = _drain_fd(fd, buf)
        for line in lines:
            if is_stderr:
                err_buf.write(line)
                err_buf.flush()
            else:
                _write_lane_line(out_buf, child.slot, line)
        if eof:
            try:
                selector.unregister(fd)
            except (KeyError, ValueError):
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            if is_stderr:
                child.stderr_fd = -1
            else:
                child.stdout_fd = -1
        return eof

    coordinator_pid = os.getpid()
    tmpfs_root: Path | None = None
    owned_template_dir: Path | None = None
    owned_seed_cache_dir: Path | None = None
    shared_env: dict[str, str] = {}
    child_pth: Path | None = None
    remove_child_pth = None
    metrics_modules_enabled = os.environ.get("CI_TEST_METRICS_MODULES") == "1"
    metrics_file_raw = os.environ.get("CI_TEST_METRICS_FILE", "").strip()
    metrics_file = Path(os.path.abspath(metrics_file_raw)) if metrics_file_raw else None
    try:
        tmpfs_root = _create_tmpfs_root("avibe-ci-unit")
        if tmpfs_root is not None:
            print(
                f"Using tmpfs TMPDIR root {tmpfs_root} ({len(DISK_TMP_REQUIRED_TEST_FILES)} file(s) pinned to default disk TMPDIR).",
                flush=True,
            )
        template_env, owned_template_dir = _prepare_shard_sqlite_templates(tmpfs_root)
        seed_cache_env, owned_seed_cache_dir = _prepare_released_seed_cache_dir(tmpfs_root)
        shared_env = {**template_env, **seed_cache_env}
        split_files = sorted({t.path for t in planned if t.batch_count > 1})
        if split_files:
            print(
                f"Splitting {len(split_files)} slow test file(s) across up to {effective_lanes} parallel lane(s): "
                + ", ".join(split_files),
                flush=True,
            )

        if metrics_file is not None or metrics_modules_enabled:
            from scripts.ci_pytest_metrics import (
                emit_prefork_baseline,
                initialize_metrics_file,
                install_child_telemetry_pth,
                loaded_repo_modules,
                remove_child_telemetry_pth,
            )

            remove_child_pth = remove_child_telemetry_pth
            if metrics_file is not None:
                initialize_metrics_file(metrics_file)
            if metrics_modules_enabled:
                emit_prefork_baseline(sys.stderr, loaded_repo_modules(), metrics_file=metrics_file)
                child_pth = install_child_telemetry_pth()
        while (not cancelled_signal and pending) or active:
            while not cancelled_signal and free_slots and pending:
                slot = free_slots.popleft()
                item = pending.popleft()
                selected += 1

                child_tmp: Path | None = None
                if _use_tmpfs_for_file(item.path, tmpfs_root=tmpfs_root):
                    assert tmpfs_root is not None
                    candidate_tmp = tmpfs_root / f"slot-{slot}-{selected}"
                    try:
                        candidate_tmp.mkdir(mode=0o700)
                        child_tmp = candidate_tmp
                    except OSError:
                        child_tmp = None

                stdout_r, stdout_w = os.pipe()
                stderr_r, stderr_w = os.pipe()
                other_fds = [stdout_r, stderr_r]
                for existing in active.values():
                    if existing.stdout_fd >= 0:
                        other_fds.append(existing.stdout_fd)
                    if existing.stderr_fd >= 0:
                        other_fds.append(existing.stderr_fd)

                sys.stdout.flush()
                sys.stderr.flush()
                started_wall = _utc_timestamp()
                started_at = time.monotonic()
                pid = os.fork()
                if pid == 0:
                    _run_child_test_file(
                        item,
                        stdout_w,
                        stderr_w,
                        other_fds,
                        child_tmp=child_tmp,
                        manage_child_hook=False,
                        shared_env=shared_env,
                    )
                    os._exit(1)

                os.close(stdout_w)
                os.close(stderr_w)
                os.set_blocking(stdout_r, False)
                os.set_blocking(stderr_r, False)
                if item.baseline:
                    start_msg = (
                        f"Starting {item.display_name} "
                        f"(slot={slot}, pid={pid}, started={started_wall}, timeout {item.budget}s, "
                        f"budgeted from its recorded {item.baseline}s).\n"
                    )
                else:
                    start_msg = (
                        f"Starting {item.display_name} "
                        f"(slot={slot}, pid={pid}, started={started_wall}, timeout {item.budget}s).\n"
                    )
                _write_lane_line(out_buf, slot, start_msg.encode())
                child = _RunningChild(
                    slot=slot,
                    pid=pid,
                    item=item,
                    started_at=started_at,
                    stdout_fd=stdout_r,
                    stderr_fd=stderr_r,
                    tmp_dir=child_tmp,
                )
                active[pid] = child
                selector.register(stdout_r, selectors.EVENT_READ, (child, False))
                selector.register(stderr_r, selectors.EVENT_READ, (child, True))

            events = selector.select(timeout=0.05)
            for key, _mask in events:
                child, is_stderr = key.data
                _relay_output(child, key.fileobj, is_stderr)

            while active:
                try:
                    pid, status = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if pid == 0:
                    break
                child = active.pop(pid, None)
                if child is None:
                    continue
                # Drain any remaining pipe output without blocking indefinitely if a
                # leaked descendant process still holds stdout/stderr open.
                drain_deadline = time.monotonic() + post_exit_drain
                drain_sel = selectors.DefaultSelector()
                try:
                    for fd, is_stderr in ((child.stdout_fd, False), (child.stderr_fd, True)):
                        if fd >= 0:
                            if not _relay_output(child, fd, is_stderr):
                                drain_sel.register(fd, selectors.EVENT_READ, is_stderr)
                    while drain_sel.get_map():
                        remaining = drain_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        ready = drain_sel.select(timeout=remaining)
                        if not ready:
                            break
                        for key, _mask in ready:
                            fd = key.fileobj
                            is_stderr = key.data
                            if _relay_output(child, fd, is_stderr):
                                drain_sel.unregister(fd)
                finally:
                    drain_sel.close()
                # Force-close any still-open pipe FDs (leaked descendant) and flush partial buffers.
                for fd, is_stderr in ((child.stdout_fd, False), (child.stderr_fd, True)):
                    if fd >= 0:
                        buf = child.stderr_buf if is_stderr else child.stdout_buf
                        if buf:
                            raw_tail = bytes(buf) + b"\n"
                            buf.clear()
                            if is_stderr:
                                err_buf.write(raw_tail)
                                err_buf.flush()
                            else:
                                _write_lane_line(out_buf, child.slot, raw_tail)
                        try:
                            selector.unregister(fd)
                        except (KeyError, ValueError):
                            pass
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        if is_stderr:
                            child.stderr_fd = -1
                        else:
                            child.stdout_fd = -1
                rc = _decode_wait_status(status)
                elapsed = int(time.monotonic() - child.started_at)
                _write_lane_line(
                    out_buf,
                    child.slot,
                    f"Finished {child.item.display_name} in {elapsed}s with exit code {rc}.\n".encode(),
                )
                if rc != 0 and elapsed >= child.item.budget:
                    _write_lane_line(
                        out_buf,
                        child.slot,
                        f"  ^ {child.item.display_name} hit its {child.item.budget}s watchdog.\n".encode(),
                    )
                    if child.item.baseline:
                        _write_lane_line(
                            out_buf,
                            child.slot,
                            f"    That budget is a multiple of this file's own recorded {child.item.baseline}s, so being the slowest file is not enough to reach it.\n".encode(),
                        )
                    else:
                        _write_lane_line(
                            out_buf,
                            child.slot,
                            f"    No recorded duration for this file, so it ran on the {floor}s floor; refresh scripts/ci_unit_test_timings.json to give it a budget of its own.\n".encode(),
                        )
                    _write_lane_line(
                        out_buf,
                        child.slot,
                        b"    The traceback above is where the main thread stood when the budget expired, not necessarily where it stalled.\n",
                    )
                if child.tmp_dir is not None:
                    _rmtree_best_effort(child.tmp_dir)
                file_outcomes.setdefault(child.item.path, []).append((rc, child.slot, child.item.display_name))
                if rc == 0:
                    slot_passed[child.slot] += 1
                elif rc == 5:
                    if child.item.batch_count == 1:
                        slot_empty[child.slot].append(child.item.path)
                else:
                    slot_failed[child.slot].append((child.item.display_name, child.pid))
                free_slots.append(child.slot)
    finally:
        if os.getpid() == coordinator_pid:
            selector.close()
            if child_pth is not None and remove_child_pth is not None:
                remove_child_pth(child_pth)
            if owned_template_dir is not None:
                _rmtree_best_effort(owned_template_dir)
            if owned_seed_cache_dir is not None:
                _rmtree_best_effort(owned_seed_cache_dir)
            if tmpfs_root is not None:
                _rmtree_best_effort(tmpfs_root)

    # Record a split file as empty/skipped only if ALL of its batches collected zero tests.
    for path, outcomes in file_outcomes.items():
        if len(outcomes) > 1 and all(rc == 5 for rc, _slot, _name in outcomes):
            slot_empty[outcomes[0][1]].append(path)

    if cancelled_signal is not None:
        print(
            f"Shard {shard_index}/{shard_total}: cancelled by signal {cancelled_signal} after starting {selected}/{len(planned)} file(s).",
            flush=True,
        )
        return 128 + cancelled_signal

    if selected != len(planned):
        print("Incomplete unit file plan execution", file=sys.stderr)
        return 1

    discovered = sum(
        1 for p in Path("tests").rglob("test_*.py") if "tests/e2e/" not in p.as_posix()
    )
    total_passed = sum(slot_passed)
    codes = [0] * effective_lanes
    for slot in range(effective_lanes):
        _write_lane_line(out_buf, slot, b"========================================\n")
        _write_lane_line(out_buf, slot, f"Discovered {discovered} unit test file(s).\n".encode())
        ran_in_slot = slot_passed[slot] + len(slot_empty[slot]) + len(slot_failed[slot])
        _write_lane_line(
            out_buf,
            slot,
            f"Ran {ran_in_slot} unit test file(s), one process each, for shard {shard_index}/{shard_total} lane {slot}/{effective_lanes}.\n".encode(),
        )
        if slot_empty[slot]:
            _write_lane_line(out_buf, slot, b"No unit tests collected (skipped):\n")
            for f in slot_empty[slot]:
                _write_lane_line(out_buf, slot, f"  {f}\n".encode())
        if slot_failed[slot]:
            _write_lane_line(out_buf, slot, b"FAILED files:\n")
            for f, _pid in slot_failed[slot]:
                _write_lane_line(out_buf, slot, f"  {f}\n".encode())
            codes[slot] = 1
        elif ran_in_slot > 0 and slot_passed[slot] > 0:
            _write_lane_line(out_buf, slot, b"All unit test files passed.\n")

    failed_entries = [
        (slot, path, pid)
        for slot in range(effective_lanes)
        for path, pid in slot_failed[slot]
    ]
    if total_passed == 0:
        if failed_entries:
            print("FAILED files:", flush=True)
            for slot, path, pid in failed_entries:
                print(f"  slot={slot} file={path} pid={pid}", flush=True)
        print("No unit file passed in this shard", file=sys.stderr)
        return 1

    failed = [slot for slot, code in enumerate(codes) if code != 0]
    print(
        f"Shard {shard_index}/{shard_total}: {effective_lanes} lane(s) finished with exit codes {codes}.",
        flush=True,
    )
    if failed:
        print(f"Failed lane(s): {failed}.", flush=True)
        print("FAILED files:", flush=True)
        for slot, path, pid in failed_entries:
            print(f"  slot={slot} file={path} pid={pid}", flush=True)
        return 1
    return 0


def _run_subprocess_lanes(shard_index: int, shard_total: int, lanes: int) -> int:
    for var in (*_SHARED_SQLITE_TEMPLATE_ENV_VARS, RELEASED_SEED_CACHE_ENV):
        os.environ.pop(var, None)
    effective_lanes = lanes
    raw_selected = os.environ.get("CI_UNIT_TEST_SELECTED_FILES", "").strip()
    if raw_selected and shard_total == 1:
        try:
            parsed = json.loads(raw_selected)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and parsed:
            effective_lanes = max(1, min(lanes, len(parsed)))
    metrics_modules_enabled = os.environ.get("CI_TEST_METRICS_MODULES") == "1"
    metrics_file_raw = os.environ.get("CI_TEST_METRICS_FILE", "").strip()
    metrics_file = Path(os.path.abspath(metrics_file_raw)) if metrics_file_raw else None
    if metrics_file is not None or metrics_modules_enabled:
        cwd = str(Path.cwd())
        if cwd not in sys.path:
            sys.path.insert(0, cwd)
        from scripts.ci_pytest_metrics import emit_prefork_baseline, initialize_metrics_file

        if metrics_file is not None:
            initialize_metrics_file(metrics_file)
        if metrics_modules_enabled:
            emit_prefork_baseline(sys.stderr, [], metrics_file=metrics_file)
    output = sys.stdout.buffer
    output_lock = threading.Lock()
    processes = [
        subprocess.Popen(
            ["bash", str(LANE_RUNNER), str(shard_index * effective_lanes + lane), str(shard_total * effective_lanes)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for lane in range(effective_lanes)
    ]

    def stop_lanes(signum, _frame) -> None:
        for process in processes:
            if process.poll() is None:
                process.send_signal(signum)

    signal.signal(signal.SIGTERM, stop_lanes)
    signal.signal(signal.SIGINT, stop_lanes)

    def relay(lane: int, process: subprocess.Popen) -> None:
        prefix = f"[lane {lane}] ".encode()
        assert process.stdout is not None
        for line in process.stdout:
            with output_lock:
                output.write(prefix + line)
                output.flush()

    relays = [
        threading.Thread(target=relay, args=(lane, process), daemon=True)
        for lane, process in enumerate(processes)
    ]
    for thread in relays:
        thread.start()
    codes = [process.wait() for process in processes]
    for thread in relays:
        thread.join()

    failed = [lane for lane, code in enumerate(codes) if code != 0]
    print(
        f"Shard {shard_index}/{shard_total}: {effective_lanes} lane(s) finished with exit codes {codes}.",
        flush=True,
    )
    if failed:
        print(f"Failed lane(s): {failed}.", flush=True)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if len(args) != 3 or any(not value.isdigit() for value in args):
        print("Usage: ci_unit_test_lanes.py SHARD_INDEX SHARD_TOTAL LANES", file=sys.stderr)
        return 2
    shard_index, shard_total, lanes = (int(value) for value in args)
    if shard_total < 1 or lanes < 1 or shard_index >= shard_total:
        print("Shard index must be less than a positive shard total, with at least one lane.", file=sys.stderr)
        return 2

    if _should_use_prefork():
        return _run_prefork_lanes(shard_index, shard_total, lanes)
    return _run_subprocess_lanes(shard_index, shard_total, lanes)


if __name__ == "__main__":
    raise SystemExit(main())
