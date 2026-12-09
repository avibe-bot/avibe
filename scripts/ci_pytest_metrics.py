"""Bounded, observational metrics for the one-interpreter-per-file CI launcher."""

from __future__ import annotations

import heapq
import json
import os
from pathlib import Path
import shutil
import site
import sys
import sysconfig
import tempfile
import threading
import time

import pytest

try:
    import fcntl
except ImportError:  # Windows does not provide fcntl; POSIX runners do.
    fcntl = None

try:
    import resource
except ImportError:  # The shell launcher is POSIX, but importing this helper is portable.
    resource = None


def process_usage() -> dict | None:
    if resource is None:
        return None
    result = {}
    for name, who in (("self", resource.RUSAGE_SELF), ("waited_children", resource.RUSAGE_CHILDREN)):
        usage = resource.getrusage(who)
        result[name] = {
            "user_cpu_seconds": round(usage.ru_utime, 6),
            "system_cpu_seconds": round(usage.ru_stime, 6),
            "input_blocks": usage.ru_inblock,
            "output_blocks": usage.ru_oublock,
            "voluntary_context_switches": usage.ru_nvcsw,
            "involuntary_context_switches": usage.ru_nivcsw,
        }
    # getrusage reports bytes on macOS and KiB on Linux. This is a peak, not a delta.
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result["self"]["peak_rss_bytes"] = peak * (1 if sys.platform == "darwin" else 1024)
    return result


def linux_io() -> dict[str, int] | None:
    try:
        values = {}
        for line in Path("/proc/self/io").read_text().splitlines():
            name, value = line.split(":", 1)
            values[name] = int(value)
        return values
    except (OSError, ValueError):
        return None


def linux_scheduler() -> dict | None:
    try:
        enabled = {"0": False, "1": True}[Path("/proc/sys/kernel/sched_schedstats").read_text().strip()]
        values = [int(value) for value in Path("/proc/thread-self/schedstat").read_text().split()]
        if len(values) != 3 or min(values) < 0:
            return None
        return {"enabled": enabled, "run_ns": values[0], "runqueue_ns": values[1]}
    except (OSError, ValueError, KeyError):
        return None


def linux_pressure(resource_name: str) -> dict[str, int] | None:
    try:
        totals = {}
        for line in Path(f"/proc/pressure/{resource_name}").read_text().splitlines():
            name, *fields = line.split()
            total = int(dict(field.split("=", 1) for field in fields)["total"])
            if total < 0 or name in totals:
                return None
            totals[name] = total
        required = {"some"} if resource_name == "cpu" else {"some", "full"}
        if not required <= totals.keys():
            return None
        # System-wide CPU "full" is undefined, even when the kernel emits zero.
        return {name: totals[name] for name in sorted(required)}
    except (OSError, ValueError, KeyError):
        return None


def _counter_seconds(before: int | float | None, after: int | float | None, units: int = 1) -> float | None:
    if before is None or after is None or after < before:
        return None
    return round((after - before) / units, 6)


def wait_observation(before: dict, after: dict) -> dict:
    same_thread = before["thread"] == after["thread"]
    first, last = before["scheduler"] or {}, after["scheduler"] or {}
    scheduler_enabled = first.get("enabled") is True and last.get("enabled") is True and same_thread
    return {
        "interval": "metrics_initialization_to_pytest_return",
        "wall_seconds": _counter_seconds(before["wall"], after["wall"]),
        "launcher_thread_cpu_seconds": (
            _counter_seconds(before["cpu"], after["cpu"]) if same_thread else None
        ),
        "linux_scheduler": {
            "scope": "launcher_thread",
            "enabled_at_start": first.get("enabled"),
            "enabled_at_end": last.get("enabled"),
            "run_seconds": _counter_seconds(first.get("run_ns"), last.get("run_ns"), 10**9)
            if scheduler_enabled else None,
            "runqueue_seconds": _counter_seconds(first.get("runqueue_ns"), last.get("runqueue_ns"), 10**9)
            if scheduler_enabled else None,
        },
        "linux_host_pressure": {
            "scope": "host",
            **{
                name: {
                    kind + "_seconds": _counter_seconds(
                        (before["pressure"][name] or {}).get(kind),
                        (after["pressure"][name] or {}).get(kind), 10**6,
                    )
                    for kind in (("some",) if name == "cpu" else ("some", "full"))
                }
                for name in ("cpu", "io", "memory")
            },
        },
    }


_EXCLUDED_MODULE_PARTS = frozenset({
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".git",
    "_tmp",
})

CHILD_MODULES_DIR_ENV = "AVIBE_CI_CHILD_MODULES_DIR"
REPO_ROOT_ENV = "AVIBE_CI_REPO_ROOT"
METRICS_MODULES_ENV = "CI_TEST_METRICS_MODULES"
METRICS_FILE_ENV = "CI_TEST_METRICS_FILE"
CHILD_PTH_PREFIX = "_avibe_ci_child_telemetry_"
CHILD_PTH_SUFFIX = ".pth"

# Lightweight stdlib-only hook executed via a reversible site-packages `.pth`
# file only when CI_TEST_METRICS_MODULES=1. Because `.pth` hooks run inside
# Python's `site` initialization without touching `PYTHONPATH` or shadowing
# `sitecustomize.py`, tests asserting clean `PYTHONPATH` or custom
# `sitecustomize.py` stay completely unaffected while child and grandchild
# subprocesses still capture repo-local `.py` imports.
_CHILD_CAPTURE_SOURCE = '''try:
    import atexit as _atexit
    import os as _os
    import sys as _sys

    def _avibe_ci_install_child_capture() -> None:
        if getattr(_sys, "_avibe_ci_child_capture_installed", False):
            return
        out_dir = _os.environ.get("AVIBE_CI_CHILD_MODULES_DIR", "").strip()
        repo_root = _os.environ.get("AVIBE_CI_REPO_ROOT", "").strip()
        if not out_dir or not repo_root or not _os.path.isdir(out_dir):
            return
        _sys._avibe_ci_child_capture_installed = True
        excluded = frozenset({
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".git",
            "_tmp",
        })
        root = _os.path.realpath(repo_root)
        sep = _os.sep
        root_prefix = root if root.endswith(sep) else root + sep
        out_dir_real = _os.path.realpath(out_dir)

        def _dump(
            _os=_os,
            _sys=_sys,
            _excluded=excluded,
            _root_prefix=root_prefix,
            _out_dir=out_dir_real,
            _sep=sep,
        ) -> None:
            tmp_path = None
            try:
                if not _os.path.isdir(_out_dir):
                    return
                realpath = _os.path.realpath
                found = set()
                for module in list(_sys.modules.values()):
                    mod_file = getattr(module, "__file__", None)
                    if not isinstance(mod_file, str) or not mod_file.endswith(".py"):
                        continue
                    candidate = (
                        mod_file
                        if mod_file.startswith(_root_prefix) and ".." not in mod_file
                        else realpath(mod_file)
                    )
                    if not candidate.startswith(_root_prefix):
                        continue
                    rel = candidate[len(_root_prefix) :]
                    if _sep != "/":
                        rel = rel.replace(_sep, "/")
                    if rel.startswith("tests/e2e/"):
                        continue
                    if any(part in _excluded for part in rel.split("/")):
                        continue
                    found.add(rel)
                pid = _os.getpid()
                nonce = _os.urandom(6).hex()
                tmp_path = _os.path.join(_out_dir, f".{pid}-{nonce}.tmp")
                final_path = _os.path.join(_out_dir, f"{pid}-{nonce}.txt")
                with open(tmp_path, "w", encoding="utf-8") as fh:
                    if found:
                        fh.write("\\n".join(sorted(found)) + "\\n")
                _os.replace(tmp_path, final_path)
            except Exception:
                if tmp_path is not None:
                    try:
                        _os.unlink(tmp_path)
                    except OSError:
                        pass

        _atexit.register(_dump)

    _avibe_ci_install_child_capture()
except Exception:
    pass
'''


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1].resolve()


def _child_telemetry_pth_line() -> str:
    return (
        "import os, sys; "
        f"os.environ.get({CHILD_MODULES_DIR_ENV!r}) "
        "and not getattr(sys, '_avibe_ci_child_capture_installed', False) "
        f"and exec({ascii(_CHILD_CAPTURE_SOURCE)}, {{}})\n"
    )


def _candidate_site_packages_dirs() -> list[Path]:
    """Return active interpreter site-packages dirs scanned by `site` (purelib first)."""
    site_dirs: list[Path] = []
    seen: set[str] = set()
    try:
        raw_site_packages = list(site.getsitepackages())
    except Exception:
        raw_site_packages = []

    site_realpaths: set[str] = set()
    for raw in raw_site_packages:
        if not raw:
            continue
        try:
            site_realpaths.add(os.path.realpath(raw))
        except OSError:
            pass

    ordered_raw: list[str] = []
    purelib = sysconfig.get_path("purelib")
    if purelib:
        try:
            if not site_realpaths or os.path.realpath(purelib) in site_realpaths:
                ordered_raw.append(purelib)
        except OSError:
            pass
    ordered_raw.extend(raw_site_packages)

    for raw in ordered_raw:
        if not raw:
            continue
        try:
            resolved = os.path.realpath(raw)
        except OSError:
            continue
        if resolved in seen:
            continue
        path = Path(raw)
        if path.is_dir():
            seen.add(resolved)
            site_dirs.append(path)
    return site_dirs


def install_child_telemetry_pth(site_dir: Path | None = None) -> Path | None:
    """Atomically install a unique reversible `.pth` child-capture hook in site-packages.

    Returns the installed `.pth` path, or `None` if no active site-packages
    directory is writable. Each caller gets a unique filename so concurrent
    shards, lanes, or nested telemetry tests never delete each other's hook.
    """
    candidates = [site_dir] if site_dir is not None else _candidate_site_packages_dirs()
    content = _child_telemetry_pth_line()
    pid = os.getpid()
    nonce = os.urandom(6).hex()
    final_name = f"{CHILD_PTH_PREFIX}{pid}_{nonce}{CHILD_PTH_SUFFIX}"
    tmp_name = f".{CHILD_PTH_PREFIX}{pid}_{nonce}.tmp"

    for target_dir in candidates:
        if target_dir is None or not target_dir.is_dir():
            continue
        tmp_path = target_dir / tmp_name
        final_path = target_dir / final_name
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp_path, final_path)
            return final_path
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return None


def remove_child_telemetry_pth(pth_path: Path | None) -> None:
    """Remove a previously installed child-capture `.pth` hook, ignoring missing files."""
    if pth_path is None:
        return
    try:
        pth_path.unlink()
    except OSError:
        pass


def _dir_prefix(path: Path) -> str:
    resolved = str(path.resolve())
    return resolved if resolved.endswith(os.sep) else resolved + os.sep


def _is_valid_repo_module_rel(rel: str) -> bool:
    if not rel or not rel.endswith(".py"):
        return False
    if rel.startswith("/") or "\\" in rel or rel.startswith("tests/e2e/"):
        return False
    parts = rel.split("/")
    if any(part in ("", ".", "..") or part in _EXCLUDED_MODULE_PARTS for part in parts):
        return False
    return True


def loaded_repo_modules(
    repo_root: Path | None = None,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> list[str]:
    """Return sorted repo-relative `.py` paths for modules currently in `sys.modules`.

    Excludes virtualenvs, caches, `tests/e2e/`, and any directories in
    `exclude_dirs` (such as temporary telemetry helper dirs). Fast enough (< 1ms)
    for end-of-file telemetry on full master runs.
    """
    root = (repo_root if repo_root is not None else default_repo_root()).resolve()
    root_prefix = _dir_prefix(root)
    excluded_prefixes = tuple(_dir_prefix(d) for d in exclude_dirs)
    found: set[str] = set()
    for module in list(sys.modules.values()):
        mod_file = getattr(module, "__file__", None)
        if not isinstance(mod_file, str) or not mod_file.endswith(".py"):
            continue
        candidate = (
            mod_file
            if mod_file.startswith(root_prefix) and ".." not in mod_file
            else os.path.realpath(mod_file)
        )
        if excluded_prefixes and candidate.startswith(excluded_prefixes):
            continue
        if not candidate.startswith(root_prefix):
            continue
        rel = Path(candidate[len(root_prefix) :]).as_posix()
        if not _is_valid_repo_module_rel(rel):
            continue
        found.add(rel)
    return sorted(found)


def collect_child_repo_modules(
    child_dir: Path,
    repo_root: Path | None = None,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> tuple[set[str], int]:
    """Collect deduplicated repo-relative `.py` modules written by child processes.

    Returns `(modules_set, child_process_count)` for all finalized `.txt` files
    in `child_dir`. Partial/hidden `.tmp` files are ignored.
    """
    if not child_dir.is_dir():
        return set(), 0
    root = (repo_root if repo_root is not None else default_repo_root()).resolve()
    excluded_prefixes = tuple(_dir_prefix(d) for d in exclude_dirs)
    found: set[str] = set()
    child_count = 0
    try:
        entries = sorted(child_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return set(), 0
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".txt"):
            continue
        if not entry.is_file():
            continue
        child_count += 1
        try:
            text = entry.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for raw_line in text.splitlines():
            rel = raw_line.strip()
            if not _is_valid_repo_module_rel(rel):
                continue
            if excluded_prefixes:
                full = str((root / rel).resolve())
                if full.startswith(excluded_prefixes):
                    continue
            found.add(rel)
    return found, child_count


def initialize_metrics_file(path: Path) -> None:
    """Create parent directories and truncate `path` at shard startup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb"):
        pass


def append_metrics_record(path: Path, record: dict) -> None:
    """Append one compact JSONL record safely across concurrent lane processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write while appending CI metrics record")
            written += n
    finally:
        if locked and fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def emit_prefork_baseline(
    stream,
    baseline_modules: list[str],
    *,
    metrics_file: Path | None = None,
) -> dict:
    """Emit the single `CI_TEST_METRICS_BASELINE` record before forking workers."""
    payload = {
        "record_type": "baseline",
        "schema_version": 1,
        "prefork_baseline_modules": sorted(set(baseline_modules)),
    }
    print("CI_TEST_METRICS_BASELINE " + json.dumps(payload, sort_keys=True), file=stream, flush=True)
    if metrics_file is not None:
        append_metrics_record(metrics_file, payload)
    return payload


class FileMetrics:
    def __init__(
        self,
        test_file: str,
        started_at: float,
        *,
        repo_root: Path | None = None,
        manage_child_hook: bool = True,
        split_batch: tuple[int, int] | None = None,
    ):
        self.test_file = test_file
        self.started_at = started_at
        self._split_batch = split_batch
        self._repo_root = (repo_root if repo_root is not None else default_repo_root()).resolve()
        self._modules_enabled = os.environ.get(METRICS_MODULES_ENV) == "1"
        raw_metrics_file = os.environ.get(METRICS_FILE_ENV, "").strip()
        self._metrics_file: Path | None = (
            Path(os.path.abspath(raw_metrics_file)) if raw_metrics_file else None
        )
        self._manage_child_hook = manage_child_hook
        self._owned_pth_path: Path | None = None
        self._child_modules_dir: Path | None = None
        self._saved_env: dict[str, str | None] | None = None
        self._captured_child: tuple[set[str], int] | None = None
        self._in_context = False
        self._clock = time.perf_counter
        self._thread_clock = time.thread_time
        self._thread_id = threading.get_ident
        self._wait_started = self._wait_snapshot()
        self.phases = dict.fromkeys(("collection", "setup", "call", "teardown"), 0.0)
        self.phase_counts = dict.fromkeys(self.phases, 0)
        self.slowest: list[tuple[float, str, str]] = []

    def __enter__(self) -> FileMetrics:
        self._in_context = True
        if not self._modules_enabled and self._metrics_file is None:
            return self
        saved: dict[str, str | None] = {
            METRICS_MODULES_ENV: os.environ.get(METRICS_MODULES_ENV),
            METRICS_FILE_ENV: os.environ.get(METRICS_FILE_ENV),
        }
        if self._modules_enabled:
            saved[CHILD_MODULES_DIR_ENV] = os.environ.get(CHILD_MODULES_DIR_ENV)
            saved[REPO_ROOT_ENV] = os.environ.get(REPO_ROOT_ENV)
            self._saved_env = saved
            try:
                child_dir = Path(tempfile.mkdtemp(prefix="avibe-ci-child-mods-"))
                self._child_modules_dir = child_dir
                if self._manage_child_hook:
                    self._owned_pth_path = install_child_telemetry_pth()
                os.environ.pop(METRICS_MODULES_ENV, None)
                os.environ.pop(METRICS_FILE_ENV, None)
                os.environ[CHILD_MODULES_DIR_ENV] = str(child_dir)
                os.environ[REPO_ROOT_ENV] = str(self._repo_root)
            except BaseException:
                self._cleanup_context()
                raise
        else:
            self._saved_env = saved
            os.environ.pop(METRICS_FILE_ENV, None)
        return self

    def _snapshot_child_modules(self) -> tuple[set[str], int]:
        if self._captured_child is not None:
            return self._captured_child
        if self._child_modules_dir is None:
            return set(), 0
        captured = collect_child_repo_modules(
            self._child_modules_dir,
            self._repo_root,
        )
        self._captured_child = captured
        return captured

    def _cleanup_context(self) -> None:
        if self._saved_env is not None:
            for key, prev in self._saved_env.items():
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev
            self._saved_env = None
        if self._child_modules_dir is not None:
            shutil.rmtree(self._child_modules_dir, ignore_errors=True)
            self._child_modules_dir = None
        if self._owned_pth_path is not None:
            remove_child_telemetry_pth(self._owned_pth_path)
            self._owned_pth_path = None
        self._in_context = False

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self._modules_enabled and self._child_modules_dir is not None and self._captured_child is None:
                self._snapshot_child_modules()
        finally:
            self._cleanup_context()

    def _wait_snapshot(self) -> dict:
        return {
            "wall": self._clock(), "cpu": self._thread_clock(), "thread": self._thread_id(),
            "scheduler": linux_scheduler(),
            "pressure": {name: linux_pressure(name) for name in ("cpu", "io", "memory")},
        }

    def _record(self, phase: str, started_at: float, nodeid: str = "") -> None:
        duration = self._clock() - started_at
        self.phases[phase] += duration
        self.phase_counts[phase] += 1
        if nodeid:
            heapq.heappush(self.slowest, (duration, phase, nodeid[:512]))
            if len(self.slowest) > 5:
                heapq.heappop(self.slowest)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection(self):
        started = self._clock()
        try:
            return (yield)
        finally:
            self._record("collection", started)

    # Time phase execution, not reports: subtest reports overlap their parent call.
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        started = self._clock()
        try:
            return (yield)
        finally:
            self._record("setup", started, item.nodeid)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item):
        started = self._clock()
        try:
            return (yield)
        finally:
            self._record("call", started, item.nodeid)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item):
        started = self._clock()
        try:
            return (yield)
        finally:
            self._record("teardown", started, item.nodeid)

    def emit(self, stream, exit_code: int) -> None:
        wait_finished = self._wait_snapshot()
        wall = self._clock() - self.started_at
        affinity = None
        if hasattr(os, "sched_getaffinity"):
            try:
                affinity = len(os.sched_getaffinity(0))
            except OSError:
                pass  # Sandboxes can deny optional process counters.
        payload = {
            "schema_version": 1,
            "file": self.test_file,
            "boundary": "pytest_returned_before_interpreter_shutdown",
            "exit_code": exit_code,
            "wall_seconds": round(wall, 6),
            "phase_seconds": {name: round(value, 6) for name, value in self.phases.items()},
            "phase_counts": self.phase_counts,
            "outside_phases_seconds": round(wall - sum(self.phases.values()), 6),
            "process_usage": process_usage(),
            "linux_proc_io": linux_io(),
            "cpu_affinity_count": affinity,
            "wait_observation": wait_observation(self._wait_started, wait_finished),
            "slowest_phases": [
                {"seconds": round(duration, 6), "phase": phase, "test": nodeid}
                for duration, phase, nodeid in sorted(self.slowest, reverse=True)
            ],
        }
        if self._split_batch is not None:
            payload["split_batch"] = {
                "index": self._split_batch[0],
                "count": self._split_batch[1],
            }
        modules_enabled = self._modules_enabled or (
            not self._in_context and os.environ.get(METRICS_MODULES_ENV) == "1"
        )
        if modules_enabled:
            parent_modules = loaded_repo_modules(self._repo_root)
            child_modules, child_count = self._snapshot_child_modules()
            payload["loaded_repo_modules"] = sorted(set(parent_modules) | child_modules)
            payload["child_process_count"] = child_count
        print("CI_TEST_METRICS " + json.dumps(payload, sort_keys=True), file=stream, flush=True)
        metrics_file = self._metrics_file
        if metrics_file is None and not self._in_context:
            raw_file = os.environ.get(METRICS_FILE_ENV, "").strip()
            metrics_file = Path(os.path.abspath(raw_file)) if raw_file else None
        if metrics_file is not None:
            append_metrics_record(metrics_file, payload)
