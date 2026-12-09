"""Run migration-release-guard pytest targets across a dynamic work-stealing pool.

The hosted ``ubuntu-latest`` runner supplies four vCPUs while the release-guard
pytest suite mixes one multi-worker migration sweep with several heavy
single-process device compatibility files. Expanding heavy single-file and
multi-target lanes into balanced work units over a slot-aware dynamic pool
eliminates serial stragglers while keeping every test isolated in its own
process, home, ``TMPDIR``, and JUnit file.

Every work unit is fail-closed:
- non-zero pytest exit code fails the job;
- any skipped test (``N skipped`` or ``SKIPPED``) fails the job;
- a work unit that reports no passing tests fails the job;
- SIGTERM/SIGINT cancellation is recorded lock-free in the signal handler and
  escalated across every still-pinned active process group (including
  preparation subprocesses) before any leader PID is reaped, preventing both
  signal-handler deadlock and PGID-reuse hazards;
- on Linux, each unit uses an isolated ``TMPDIR`` / ``--basetemp`` under
  ``/dev/shm`` when writable with at least 1 GiB free (unless disabled via
  ``CI_UNIT_TEST_NO_TMPFS=1``), shares ``AVIBE_CI_RELEASED_SEED_CACHE_DIR`` and
  SQLite schema templates across all units in the job, and removes all owned
  directories in ``finally:`` after all children have been reaped.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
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
SKIP_PATTERN = re.compile(r"(?:^|\s)[0-9]+ skipped|SKIPPED")
PASSED_PATTERN = re.compile(r"(?:^|\s)[1-9][0-9]* passed\b")
STOP_GRACE_SECONDS = 3.0
DEFAULT_TMPFS_DIR = "/dev/shm"
MIN_TMPFS_FREE_BYTES = 1 * 1024**3

RELEASED_SEED_CACHE_ENV = "AVIBE_CI_RELEASED_SEED_CACHE_DIR"
NO_RELEASED_SEED_CACHE_ENV = "CI_UNIT_TEST_NO_RELEASED_SEED_CACHE"
NO_SQLITE_TEMPLATE_ENV = "CI_UNIT_TEST_NO_SQLITE_TEMPLATE"
NO_SPLIT_ENV = "AVIBE_MIGRATION_GUARD_NO_SPLIT"
POOL_WORKERS_ENV = "AVIBE_MIGRATION_GUARD_POOL_WORKERS"
MIGRATION_GUARD_WORKERS_ENV = "AVIBE_MIGRATION_GUARD_WORKERS"
SQLITE_TEMPLATE_BUILDER = Path(__file__).with_name("ci_sqlite_templates.py")
_SHARED_SQLITE_TEMPLATE_ENV_VARS = (
    "AVIBE_CI_SQLITE_STATE_TEMPLATE",
    "AVIBE_CI_SQLITE_SCHEMA_TEMPLATE",
    "AVIBE_CI_SQLITE_PRECUT_TEMPLATE",
    "AVIBE_CI_SQLITE_TEMPLATE_SCRIPT_LOCATION",
    "AVIBE_CI_SQLITE_TEMPLATE_HEADS",
)

MIGRATION_GUARD_FILE = "tests/test_migration_release_guard.py"
MIGRATION_GUARD_SWEEP_TEST = "test_supported_releases_reach_head_over_populated_databases"

# Heavy single-file targets whose collected node IDs can be safely partitioned
# across concurrent worker slots. Each entry maps a repo-relative test file to:
#   (solo_test_name_prefixes, rest_batch_count, solo_priority, rest_priority)
SPLITTABLE_NODE_FILES: dict[str, tuple[tuple[str, ...], int, int, int]] = {
    "tests/test_device_cutover_released.py": (
        ("test_released_callers_across_the_two_seals",),
        2,
        500,
        300,
    ),
    "tests/test_device_health_release_compat.py": (
        (),
        3,
        450,
        450,
    ),
    "tests/test_device_sealed_health_upgrade.py": (
        (),
        2,
        400,
        400,
    ),
}

# Known fast tail targets that can share one pytest process per lane to avoid
# unnecessary interpreter startup overhead while keeping tail duration small.
FAST_BATCHABLE_FILES = frozenset({
    "tests/test_device_legacy_notice.py",
    "tests/test_github_read_retry.py",
    "tests/release_vault_measurement.py",
    "tests/test_epoch3_low_space.py",
    "tests/test_device_guarded_restart.py",
})

# LPT scheduling priorities (higher starts first so short targets fill tail gaps).
TARGET_PRIORITIES: dict[str, int] = {
    "tests/test_mobile_health_history.py": 380,
    "tests/test_device_legacy_cut.py": 340,
    "tests/test_device_legacy_attachment.py": 310,
    "tests/test_device_sealed_health_adopt.py": 260,
    "tests/test_device_legacy_notice.py": 160,
    "tests/release_vault_measurement.py": 120,
    "tests/test_epoch3_low_space.py": 60,
    "tests/test_device_guarded_restart.py": 60,
    "tests/test_github_read_retry.py": 40,
}


@dataclass(frozen=True)
class _WorkUnit:
    unit_id: int
    lane_index: int
    label: str
    pytest_args: tuple[str, ...]
    display_targets: tuple[str, ...]
    slot_weight: int = 1
    priority: int = 100
    env_overrides: tuple[tuple[str, str], ...] = ()


@dataclass
class _RunningUnit:
    unit: _WorkUnit
    process: subprocess.Popen[bytes]
    thread: threading.Thread
    started_at: float
    unit_tmp: Path | None
    captured: list[str] = field(default_factory=list)
    finished_at: float | None = None


@dataclass
class _UnitResult:
    unit: _WorkUnit
    code: int
    duration: float
    output: str


@dataclass
class _PrepTask:
    name: str
    cmd: list[str]
    env: dict[str, str]
    timeout: float


@dataclass
class _PrepResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False


def _select_tmpfs_base_dir() -> Path | None:
    """Return a writable, executable tmpfs base dir with >= 1 GiB free, or None to use default TMPDIR."""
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


def _run_cancellable_prep_tasks(
    tasks: list[_PrepTask],
    cancelled_signal: list[int],
) -> dict[str, _PrepResult]:
    """Run preparation subprocesses concurrently with PGID-pinned cancellation and timeout cleanup."""
    if not tasks:
        return {}
    if cancelled_signal:
        return {t.name: _PrepResult(returncode=None, stdout="", stderr="", cancelled=True) for t in tasks}

    @dataclass
    class _ActivePrep:
        task: _PrepTask
        process: subprocess.Popen[bytes]
        stdout_buf: list[bytes]
        stderr_buf: list[bytes]
        stdout_thread: threading.Thread
        stderr_thread: threading.Thread
        deadline: float

    popen_base: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "posix":
        popen_base["start_new_session"] = True

    def _drain(stream: object, target: list[bytes]) -> None:
        try:
            while True:
                chunk = stream.read(8192)  # type: ignore[union-attr]
                if not chunk:
                    break
                target.append(chunk)
        finally:
            try:
                stream.close()  # type: ignore[union-attr]
            except OSError:
                pass

    running: list[_ActivePrep] = []
    results: dict[str, _PrepResult] = {}
    try:
        for task in tasks:
            if cancelled_signal:
                results[task.name] = _PrepResult(returncode=None, stdout="", stderr="", cancelled=True)
                continue
            try:
                proc = subprocess.Popen(task.cmd, env=task.env, **popen_base)
            except OSError as exc:
                results[task.name] = _PrepResult(returncode=None, stdout="", stderr=str(exc))
                continue
            out_buf: list[bytes] = []
            err_buf: list[bytes] = []
            out_t = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
            err_t = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
            out_t.start()
            err_t.start()
            running.append(
                _ActivePrep(
                    task=task,
                    process=proc,
                    stdout_buf=out_buf,
                    stderr_buf=err_buf,
                    stdout_thread=out_t,
                    stderr_thread=err_t,
                    deadline=time.monotonic() + task.timeout,
                )
            )

        while running and not cancelled_signal:
            still_running: list[_ActivePrep] = []
            now = time.monotonic()
            for item in running:
                if cancelled_signal:
                    still_running.append(item)
                    continue
                if not item.stdout_thread.is_alive() and not item.stderr_thread.is_alive():
                    code = item.process.poll()
                    if code is not None:
                        results[item.task.name] = _PrepResult(
                            returncode=code,
                            stdout=b"".join(item.stdout_buf).decode("utf-8", errors="replace"),
                            stderr=b"".join(item.stderr_buf).decode("utf-8", errors="replace"),
                        )
                        continue
                if now >= item.deadline:
                    _stop_and_reap(
                        [item.process],
                        [item.stdout_thread, item.stderr_thread],
                        signal.SIGTERM,
                    )
                    results[item.task.name] = _PrepResult(
                        returncode=None,
                        stdout=b"".join(item.stdout_buf).decode("utf-8", errors="replace"),
                        stderr=b"".join(item.stderr_buf).decode("utf-8", errors="replace"),
                        timed_out=True,
                    )
                    continue
                still_running.append(item)
            running = still_running
            if running and not cancelled_signal:
                running[0].stdout_thread.join(timeout=0.05)

        if running and cancelled_signal:
            _stop_and_reap(
                [item.process for item in running],
                [t for item in running for t in (item.stdout_thread, item.stderr_thread)],
                cancelled_signal[0],
            )
            for item in running:
                results[item.task.name] = _PrepResult(
                    returncode=None,
                    stdout=b"".join(item.stdout_buf).decode("utf-8", errors="replace"),
                    stderr=b"".join(item.stderr_buf).decode("utf-8", errors="replace"),
                    cancelled=True,
                )
            running.clear()
        return results
    finally:
        if running:
            _stop_and_reap(
                [item.process for item in running],
                [t for item in running for t in (item.stdout_thread, item.stderr_thread)],
                cancelled_signal[0] if cancelled_signal else signal.SIGTERM,
            )


def _prepare_released_seed_cache_dir(tmpfs_root: Path | None) -> tuple[dict[str, str], Path | None]:
    """Create a job-local directory for sharing immutable git archives and pre-move released seeds."""
    if os.environ.get(NO_RELEASED_SEED_CACHE_ENV) == "1":
        return {}, None
    existing = os.environ.get(RELEASED_SEED_CACHE_ENV, "").strip()
    if existing and Path(existing).is_dir():
        return {RELEASED_SEED_CACHE_ENV: existing}, None
    if tmpfs_root is not None:
        cache_dir = tmpfs_root / "released-seeds"
        try:
            cache_dir.mkdir(mode=0o700, exist_ok=True)
            return {RELEASED_SEED_CACHE_ENV: str(cache_dir)}, None
        except OSError:
            return {}, None
    try:
        cache_dir = Path(tempfile.mkdtemp(prefix=f"avibe-ci-mg-seeds-{os.getpid()}-"))
        return {RELEASED_SEED_CACHE_ENV: str(cache_dir)}, cache_dir
    except OSError:
        return {}, None


def _build_sqlite_template_prep_task(
    tmpfs_root: Path | None,
) -> tuple[_PrepTask | None, Path | None, Path | None, Path | None]:
    """Return (prep_task, template_dir, owned_dir, builder_tmp) for shared SQLite template pre-build."""
    if os.environ.get(NO_SQLITE_TEMPLATE_ENV) == "1":
        return None, None, None, None
    if os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1":
        return None, None, None, None
    if any(os.environ.get(var, "").strip() for var in _SHARED_SQLITE_TEMPLATE_ENV_VARS):
        return None, None, None, None
    # Only run inside a real Avibe checkout (synthetic temp-dir tests have no scripts/ci_sqlite_templates.py in cwd).
    if not Path("scripts/ci_sqlite_templates.py").is_file() or not SQLITE_TEMPLATE_BUILDER.is_file():
        return None, None, None, None

    owned_dir: Path | None = None
    if tmpfs_root is not None:
        template_dir = tmpfs_root / "sqlite-templates"
        try:
            template_dir.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return None, None, None, None
    else:
        try:
            template_dir = Path(tempfile.mkdtemp(prefix=f"avibe-ci-mg-sqlite-{os.getpid()}-"))
            owned_dir = template_dir
        except OSError:
            return None, None, None, None

    builder_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            *_SHARED_SQLITE_TEMPLATE_ENV_VARS,
            "AVIBE_CI_JUNIT_DIR",
            "PYTEST_ADDOPTS",
        }
    }
    builder_tmp: Path | None = None
    if tmpfs_root is not None:
        candidate_tmp = tmpfs_root / "sqlite-builder-tmp"
        try:
            candidate_tmp.mkdir(mode=0o700, exist_ok=True)
            builder_tmp = candidate_tmp
            builder_tmp_str = str(builder_tmp)
            builder_env["TMPDIR"] = builder_tmp_str
            builder_env["TEMP"] = builder_tmp_str
            builder_env["TMP"] = builder_tmp_str
        except OSError:
            builder_tmp = None

    task = _PrepTask(
        name="sqlite-templates",
        cmd=[sys.executable, str(SQLITE_TEMPLATE_BUILDER), str(template_dir)],
        env=builder_env,
        timeout=180.0,
    )
    return task, template_dir, owned_dir, builder_tmp


def _parse_sqlite_template_result(
    result: _PrepResult | None,
    template_dir: Path | None,
    owned_dir: Path | None,
    elapsed: float,
) -> tuple[dict[str, str], Path | None]:
    if result is None or template_dir is None or result.cancelled:
        if owned_dir is not None:
            _rmtree_best_effort(owned_dir)
        return {}, None
    if result.timed_out or result.returncode != 0:
        reason = "timed out" if result.timed_out else f"exited {result.returncode}"
        detail = (result.stderr or result.stdout).strip()
        print(
            f"Shared SQLite template pre-build {reason}; workers will build locally."
            + (f" ({detail.splitlines()[-1]})" if detail else ""),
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
        env_vars: dict[str, str] = {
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
                env_vars[env_var] = value
                built_names.append(label)
        if not built_names:
            raise ValueError("no SQLite template files produced")
    except Exception as exc:
        print(f"Ignoring invalid SQLite template manifest ({exc}); workers will build locally.", flush=True)
        if owned_dir is not None:
            _rmtree_best_effort(owned_dir)
        return {}, None
    print(
        f"Pre-built shared SQLite templates ({', '.join(built_names)}) in {elapsed:.2f}s.",
        flush=True,
    )
    return env_vars, owned_dir


def _prepare_shared_sqlite_templates(
    tmpfs_root: Path | None,
    *,
    cancelled_signal: list[int] | None = None,
) -> tuple[dict[str, str], Path | None]:
    """Pre-build read-only SQLite templates once for all worker processes in this job."""
    task, template_dir, owned_dir, builder_tmp = _build_sqlite_template_prep_task(tmpfs_root)
    if task is None:
        return {}, None
    started = time.monotonic()
    try:
        results = _run_cancellable_prep_tasks([task], cancelled_signal if cancelled_signal is not None else [])
    finally:
        if builder_tmp is not None:
            _rmtree_best_effort(builder_tmp)
    return _parse_sqlite_template_result(
        results.get(task.name),
        template_dir,
        owned_dir,
        time.monotonic() - started,
    )


def _resolve_pool_workers(cli_max_workers: int | None, lane_count: int) -> int:
    if cli_max_workers is not None:
        return max(1, cli_max_workers)
    raw = os.environ.get(POOL_WORKERS_ENV, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    cpu_count = os.cpu_count() or 4
    return max(1, min(max(lane_count, 4), cpu_count))


def _resolve_guard_slot_weight(max_workers: int) -> int:
    raw = os.environ.get(MIGRATION_GUARD_WORKERS_ENV, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return max(1, min(int(raw), max_workers))
    # migration_release_guard.py defaults to min(4, cpu_count) when unset.
    return max(1, min(4, max_workers))


def _normalize_target_file(target: str) -> str:
    return target.partition("::")[0]


def _target_priority(target: str) -> int:
    return TARGET_PRIORITIES.get(_normalize_target_file(target), 100)


def _can_split_migration_guard_sweep(target: str) -> bool:
    """Verify via fast AST inspection that MIGRATION_GUARD_SWEEP_TEST is a unique top-level test."""
    path = Path(target)
    if not path.is_file():
        return False
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return False
    top_level_tests: list[str] = []
    all_test_names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            top_level_tests.append(node.name)
            all_test_names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                    all_test_names.append(item.name)
    if MIGRATION_GUARD_SWEEP_TEST not in top_level_tests:
        return False
    if len(all_test_names) <= 1:
        return False
    other_matches = [name for name in all_test_names if MIGRATION_GUARD_SWEEP_TEST in name and name != MIGRATION_GUARD_SWEEP_TEST]
    return not other_matches


def _build_collect_prep_task(
    lanes: list[list[str]],
    *,
    env: dict[str, str],
) -> tuple[_PrepTask | None, list[str]]:
    """Build one --collect-only prep task for splittable device files (excluding slow migration-guard AST split)."""
    splittable_files = sorted(
        {
            target
            for lane in lanes
            for target in lane
            if "::" not in target
            and target in SPLITTABLE_NODE_FILES
            and Path(target).is_file()
        }
    )
    if not splittable_files:
        return None, []
    collect_env = {
        k: v
        for k, v in env.items()
        if k not in ("AVIBE_CI_JUNIT_DIR", "PYTEST_ADDOPTS")
    }
    task = _PrepTask(
        name="collect-nodes",
        cmd=[sys.executable, "-m", "pytest", "--collect-only", "-q", "--color=no", *splittable_files],
        env=collect_env,
        timeout=120.0,
    )
    return task, splittable_files


def _parse_collect_result(
    result: _PrepResult | None,
    splittable_files: list[str],
) -> dict[str, list[str]]:
    if result is None or result.cancelled or result.timed_out or result.returncode != 0:
        return {}
    collected: dict[str, list[str]] = {target: [] for target in splittable_files}
    prefixes = tuple((target, f"{target}::") for target in splittable_files)
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for target, prefix in prefixes:
            if line.startswith(prefix):
                collected[target].append(line)
                break
    return collected


def _chunk_round_robin(items: list[str], batch_count: int) -> list[list[str]]:
    count = max(1, min(batch_count, len(items)))
    buckets: list[list[str]] = [[] for _ in range(count)]
    for idx, item in enumerate(items):
        buckets[idx % count].append(item)
    return [bucket for bucket in buckets if bucket]


def _expand_file_target(
    target: str,
    *,
    collected: dict[str, list[str]],
    guard_slot_weight: int,
    can_split_guard_sweep: bool,
) -> list[tuple[tuple[str, ...], tuple[str, ...], int, int, tuple[tuple[str, str], ...]]]:
    """Expand one file target into (pytest_args, display_targets, slot_weight, priority, env_overrides) tuples."""
    if target == MIGRATION_GUARD_FILE:
        sweep_env = ((MIGRATION_GUARD_WORKERS_ENV, str(guard_slot_weight)),)
        sweep_node = f"{target}::{MIGRATION_GUARD_SWEEP_TEST}"
        nodes = collected.get(target)
        if nodes is not None:
            other_matches = [n for n in nodes if MIGRATION_GUARD_SWEEP_TEST in n and n != sweep_node]
            allow_split = sweep_node in nodes and len(nodes) > 1 and not other_matches
        else:
            allow_split = can_split_guard_sweep
        if allow_split:
            return [
                ((sweep_node,), (sweep_node,), guard_slot_weight, 1000, sweep_env),
                (
                    (target, "-k", f"not {MIGRATION_GUARD_SWEEP_TEST}"),
                    (f"{target} (non-sweep)",),
                    1,
                    700,
                    (),
                ),
            ]
        return [((target,), (target,), guard_slot_weight, 1000, sweep_env)]

    spec = SPLITTABLE_NODE_FILES.get(target)
    if spec is not None:
        nodes = collected.get(target) or []
        if len(nodes) > 1:
            solo_prefixes, rest_batches, solo_priority, rest_priority = spec
            solo_nodes: list[str] = []
            rest_nodes: list[str] = []
            for node in nodes:
                test_part = node.partition("::")[2]
                if solo_prefixes and any(test_part.startswith(p) for p in solo_prefixes):
                    solo_nodes.append(node)
                else:
                    rest_nodes.append(node)
            expanded: list[tuple[tuple[str, ...], tuple[str, ...], int, int, tuple[tuple[str, str], ...]]] = []
            for node in solo_nodes:
                expanded.append(((node,), (node,), 1, solo_priority, ()))
            if rest_nodes:
                for bucket in _chunk_round_robin(rest_nodes, rest_batches):
                    expanded.append((tuple(bucket), tuple(bucket), 1, rest_priority, ()))
            if expanded:
                return expanded

    return [((target,), (target,), 1, _target_priority(target), ())]


def _expand_lanes_to_work_units(
    lanes: list[list[str]],
    *,
    max_workers: int,
    guard_slot_weight: int,
    collected: dict[str, list[str]],
    split_enabled: bool,
    can_split_guard_sweep: bool | None = None,
) -> list[_WorkUnit]:
    capped_guard_weight = max(1, min(guard_slot_weight, max_workers))
    units: list[_WorkUnit] = []
    next_id = 0
    for lane_index, lane_targets in enumerate(lanes):
        if not split_enabled:
            has_guard = any(t == MIGRATION_GUARD_FILE for t in lane_targets)
            weight = capped_guard_weight if has_guard else 1
            priority = 1000 if has_guard else max(_target_priority(t) for t in lane_targets)
            env_overrides = ((MIGRATION_GUARD_WORKERS_ENV, str(capped_guard_weight)),) if has_guard else ()
            units.append(
                _WorkUnit(
                    unit_id=next_id,
                    lane_index=lane_index,
                    label=f"lane {lane_index}",
                    pytest_args=tuple(lane_targets),
                    display_targets=tuple(lane_targets),
                    slot_weight=weight,
                    priority=priority,
                    env_overrides=env_overrides,
                )
            )
            next_id += 1
            continue

        lane_specs: list[tuple[tuple[str, ...], tuple[str, ...], int, int, tuple[tuple[str, str], ...]]] = []
        # Group known fast tail targets within a multi-target lane into one unit to avoid
        # unnecessary pytest cold starts, while keeping heavy/independent files separate.
        fast_tail_targets: list[str] = []
        grouped_node_targets: dict[str, list[str]] = {}
        ordered_entries: list[tuple[str, str]] = []
        for target in lane_targets:
            file_key = _normalize_target_file(target)
            if len(lane_targets) > 1 and file_key in FAST_BATCHABLE_FILES:
                fast_tail_targets.append(target)
            elif "::" in target:
                if file_key not in grouped_node_targets:
                    grouped_node_targets[file_key] = []
                    ordered_entries.append(("nodes", file_key))
                grouped_node_targets[file_key].append(target)
            else:
                ordered_entries.append(("file", target))

        for kind, key in ordered_entries:
            if kind == "nodes":
                node_list = grouped_node_targets[key]
                lane_specs.append((tuple(node_list), tuple(node_list), 1, _target_priority(key), ()))
            else:
                split_guard = (
                    can_split_guard_sweep
                    if can_split_guard_sweep is not None
                    else (key == MIGRATION_GUARD_FILE and _can_split_migration_guard_sweep(key))
                )
                lane_specs.extend(
                    _expand_file_target(
                        key,
                        collected=collected,
                        guard_slot_weight=capped_guard_weight,
                        can_split_guard_sweep=split_guard,
                    )
                )

        if fast_tail_targets:
            priority = max(_target_priority(t) for t in fast_tail_targets)
            lane_specs.append((tuple(fast_tail_targets), tuple(fast_tail_targets), 1, priority, ()))

        single_unit = len(lane_specs) == 1
        for sub_idx, (pytest_args, display_targets, weight, priority, env_overrides) in enumerate(lane_specs):
            label = f"lane {lane_index}" if single_unit else f"lane {lane_index}.{sub_idx}"
            units.append(
                _WorkUnit(
                    unit_id=next_id,
                    lane_index=lane_index,
                    label=label,
                    pytest_args=pytest_args,
                    display_targets=display_targets,
                    slot_weight=max(1, min(weight, max_workers)),
                    priority=priority,
                    env_overrides=env_overrides,
                )
            )
            next_id += 1

    return units


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run migration-release-guard pytest lanes concurrently with fail-closed skip and pass checks."
    )
    parser.add_argument("--list", action="store_true", help="Print the validated lane targets without running pytest.")
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum concurrent CPU slots in the dynamic pool (default: auto-detected from CPU count).",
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
    if args.max_workers is not None and args.max_workers < 1:
        parser.error("--max-workers must be a positive integer")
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
    """Signal an owned, unreaped process group (PID/PGID cannot be reused while unreaped)."""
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
    """Signal every owned unreaped process group, escalate to SIGKILL before reaping, then reap all leaders."""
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
        if thread.ident is not None:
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

    wall_started = time.monotonic()
    out_stream = sys.stdout.buffer
    output_lock = threading.Lock()
    active: list[_RunningUnit] = []
    results: dict[int, _UnitResult] = {}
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
    owned_seed_cache_dir: Path | None = None
    owned_template_dir: Path | None = None
    builder_tmp: Path | None = None
    try:
        tmpfs_root = _create_tmpfs_root("avibe-ci-mg")
        if tmpfs_root is not None:
            print(f"Using tmpfs TMPDIR root {tmpfs_root}.", flush=True)

        seed_env, owned_seed_cache_dir = _prepare_released_seed_cache_dir(tmpfs_root)
        if RELEASED_SEED_CACHE_ENV in seed_env:
            print(f"Sharing released seed cache at {seed_env[RELEASED_SEED_CACHE_ENV]}.", flush=True)

        shared_env = dict(os.environ)
        if os.environ.get(NO_RELEASED_SEED_CACHE_ENV) == "1":
            shared_env.pop(RELEASED_SEED_CACHE_ENV, None)
        if os.environ.get(NO_SQLITE_TEMPLATE_ENV) == "1":
            for var in _SHARED_SQLITE_TEMPLATE_ENV_VARS:
                shared_env.pop(var, None)
        shared_env.update(seed_env)

        max_workers = _resolve_pool_workers(args.max_workers, len(lanes))
        guard_slot_weight = _resolve_guard_slot_weight(max_workers)
        split_enabled = os.environ.get(NO_SPLIT_ENV) != "1"

        # Run SQLite template pre-build and splittable-file node collection concurrently
        # under cancellation-aware process-group management so SIGTERM stops them promptly.
        prep_tasks: list[_PrepTask] = []
        template_task, template_dir, owned_template_dir, builder_tmp = _build_sqlite_template_prep_task(tmpfs_root)
        if template_task is not None:
            prep_tasks.append(template_task)
        collect_task: _PrepTask | None = None
        splittable_files: list[str] = []
        if split_enabled:
            collect_task, splittable_files = _build_collect_prep_task(lanes, env=shared_env)
            if collect_task is not None:
                prep_tasks.append(collect_task)

        prep_started = time.monotonic()
        try:
            prep_results = _run_cancellable_prep_tasks(prep_tasks, cancelled_signal)
        finally:
            if builder_tmp is not None:
                _rmtree_best_effort(builder_tmp)
                builder_tmp = None

        if cancelled_signal:
            print(f"Migration release guard cancelled by signal {cancelled_signal[0]}.", file=sys.stderr, flush=True)
            return 128 + cancelled_signal[0]

        template_env, owned_template_dir = _parse_sqlite_template_result(
            prep_results.get(template_task.name) if template_task is not None else None,
            template_dir,
            owned_template_dir,
            time.monotonic() - prep_started,
        )
        shared_env.update(template_env)
        collected = _parse_collect_result(
            prep_results.get(collect_task.name) if collect_task is not None else None,
            splittable_files,
        )

        work_units = _expand_lanes_to_work_units(
            lanes,
            max_workers=max_workers,
            guard_slot_weight=guard_slot_weight,
            collected=collected,
            split_enabled=split_enabled,
        )
        if len(work_units) != len(lanes):
            print(
                f"Expanded {len(lanes)} lane(s) into {len(work_units)} dynamic work unit(s) "
                f"(pool slots={max_workers}, migration-guard weight={guard_slot_weight}).",
                flush=True,
            )

        pending = sorted(work_units, key=lambda u: (-u.priority, u.unit_id))
        free_slots = max_workers

        def relay_output(running: _RunningUnit) -> None:
            # Drain stdout without reaping the leader PID; main() holds every active leader
            # unreaped until normal completion or cancellation so no owned PGID can recycle early.
            prefix = f"[{running.unit.label}] ".encode()
            assert running.process.stdout is not None
            try:
                for raw_line in running.process.stdout:
                    running.captured.append(raw_line.decode("utf-8", errors="replace"))
                    with output_lock:
                        out_stream.write(prefix + raw_line)
                        out_stream.flush()
            finally:
                try:
                    running.process.stdout.close()
                except OSError:
                    pass
                running.finished_at = time.monotonic()

        def spawn_unit(unit: _WorkUnit) -> _RunningUnit:
            unit_cmd = [sys.executable, "-m", "pytest", *unit.pytest_args, "-ra", "--color=no"]
            spawn_kwargs = dict(popen_kwargs)
            unit_env = dict(shared_env)
            for key, value in unit.env_overrides:
                unit_env[key] = value
            unit_tmp: Path | None = None
            if tmpfs_root is not None:
                candidate_tmp = tmpfs_root / f"unit-{unit.unit_id}"
                try:
                    candidate_tmp.mkdir(mode=0o700)
                    unit_tmp = candidate_tmp
                except OSError:
                    unit_tmp = None
                if unit_tmp is not None:
                    unit_tmp_str = str(unit_tmp)
                    unit_env["TMPDIR"] = unit_tmp_str
                    unit_env["TEMP"] = unit_tmp_str
                    unit_env["TMP"] = unit_tmp_str
                    unit_cmd.append(f"--basetemp={unit_tmp / 'pytest'}")
            spawn_kwargs["env"] = unit_env
            started_at = time.monotonic()
            process = subprocess.Popen(unit_cmd, **spawn_kwargs)
            running = _RunningUnit(
                unit=unit,
                process=process,
                thread=threading.Thread(),
                started_at=started_at,
                unit_tmp=unit_tmp,
            )
            running.thread = threading.Thread(target=relay_output, args=(running,), daemon=True)
            running.thread.start()
            return running

        try:
            while (pending or active) and not cancelled_signal:
                # Fill available CPU slots with the highest-priority pending unit that fits.
                launched = True
                while launched and pending and free_slots > 0 and not cancelled_signal:
                    launched = False
                    for idx, candidate in enumerate(pending):
                        if candidate.slot_weight <= free_slots:
                            unit = pending.pop(idx)
                            running = spawn_unit(unit)
                            active.append(running)
                            free_slots -= unit.slot_weight
                            launched = True
                            break

                if cancelled_signal:
                    break

                # Reap any unit whose output relay finished and whose leader process exited normally.
                still_active: list[_RunningUnit] = []
                made_progress = False
                for running in active:
                    if cancelled_signal:
                        still_active.append(running)
                        continue
                    if not running.thread.is_alive():
                        code = running.process.poll()
                        if code is not None:
                            finished_at = running.finished_at or time.monotonic()
                            results[running.unit.unit_id] = _UnitResult(
                                unit=running.unit,
                                code=code,
                                duration=finished_at - running.started_at,
                                output="".join(running.captured),
                            )
                            free_slots += running.unit.slot_weight
                            if running.unit_tmp is not None:
                                _rmtree_best_effort(running.unit_tmp)
                            made_progress = True
                            continue
                    still_active.append(running)
                active = still_active

                if cancelled_signal:
                    break

                if active and not made_progress:
                    # Wait briefly on an active relay thread so we wake promptly without busy-spinning.
                    for running in active:
                        if cancelled_signal:
                            break
                        if running.thread.is_alive():
                            running.thread.join(timeout=0.05)
                            break
                    else:
                        time.sleep(0.05)
        except Exception:
            _stop_and_reap([r.process for r in active], [r.thread for r in active], signal.SIGTERM)
            raise

        # Always run cancellation cleanup unconditionally if a signal arrived.
        if cancelled_signal:
            _stop_and_reap([r.process for r in active], [r.thread for r in active], cancelled_signal[0])
            print(f"Migration release guard cancelled by signal {cancelled_signal[0]}.", file=sys.stderr, flush=True)
            return 128 + cancelled_signal[0]

        failures: list[str] = []
        total_wall = time.monotonic() - wall_started
        print(
            f"\nMigration release guard summary ({len(work_units)} work unit(s) across {len(lanes)} lane(s), "
            f"wall={total_wall:.1f}s):",
            flush=True,
        )
        for unit in work_units:
            res = results[unit.unit_id]
            reason = _lane_failure_reason(res.code, res.output)
            status = "PASS" if reason is None else f"FAIL ({reason})"
            print(
                f"  {unit.label}: {status} in {res.duration:.1f}s "
                f"({len(unit.display_targets)} target(s): {', '.join(unit.display_targets)})",
                flush=True,
            )
            if reason is not None:
                failures.append(f"{unit.label}: {reason}")

        if failures:
            print("Migration release guard failed:\n  - " + "\n  - ".join(failures), file=sys.stderr, flush=True)
            return 1
        return 0
    finally:
        if any(r.process.returncode is None for r in active):
            _stop_and_reap([r.process for r in active], [r.thread for r in active], signal.SIGTERM)
        if builder_tmp is not None:
            _rmtree_best_effort(builder_tmp)
        if tmpfs_root is not None:
            _rmtree_best_effort(tmpfs_root)
        if owned_seed_cache_dir is not None:
            _rmtree_best_effort(owned_seed_cache_dir)
        if owned_template_dir is not None:
            _rmtree_best_effort(owned_template_dir)


if __name__ == "__main__":
    raise SystemExit(main())
