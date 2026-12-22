"""Shared pytest fixtures for the Vibe Remote test suite.

Per AGENTS.md ("Tests and probes must never mutate the current local
environment or live user state"), every test runs against an isolated
data directory by default, so config writes, state files, runtime
markers, and backend credential files can never leak into the
developer's real home.

Historically a handful of install / upgrade tests mocked
``resolve_cli_path`` to return fixture paths like
``/Users/test/.nvm/.../codex`` but did not isolate the config directory.
The post-install bookkeeping in ``vibe.api._run_install_command`` then
called ``load_config()`` / ``cfg.save()`` against the real config.json and
persisted the fixture path, surfacing in the UI after the next restart.

Isolation mechanism: when pytest loads this file, before any product module is
imported, ``HOME``, the XDG homes, ``AVIBE_HOME``, ``CODEX_HOME``,
``CLAUDE_CONFIG_DIR`` and ``pathlib.Path.home`` move to a throwaway session home
for the whole run, and each test then swaps in its own tmp home on top of that.
The real home is never the ambient one, not even between tests, so work that
outlives its test lands in the session home. ``config.paths.get_vibe_remote_dir``
therefore runs as written — only its env-var-set branch is exercised under isolation, and
the function itself is never replaced, so the suite still catches regressions in
path-resolution logic while Python helpers, subprocesses, and ``expanduser("~")``
do not see the developer's real home.

The same hazard applies to the agent backends' on-disk credential files:
Codex resolves its home from ``CODEX_HOME`` (falling back to ``~/.codex``)
and Claude Code from ``CLAUDE_CONFIG_DIR`` (falling back to ``~/.claude``).
Tests that drive ``apply_codex_auth`` / ``apply_claude_auth`` — directly or
through the auth-setup scenario harness — would otherwise rewrite the
developer's real ``~/.codex/auth.json`` (dropping ``OPENAI_API_KEY``) and
``~/.claude/settings.json`` (dropping ``ANTHROPIC_*`` env). OpenCode has
no dedicated config-home env var in our helper layer and resolves
``~/.local/share/opencode/auth.json`` from ``Path.home()``, so the
patched home is its isolation boundary. We pin all three to per-test tmp
dirs for the same reason.

Path-resolution tests can unset ``AVIBE_HOME`` to exercise fallback to the
isolated ``HOME``. Tests using ``uses_real_paths`` bypass fixture substitutes
for path resolution but still use isolated homes and credentials.
"""

from __future__ import annotations

import ast
import atexit
import errno
import importlib
import importlib.abc
import inspect
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

import psutil
import pytest

from tests import credential_guard, network_guard, process_reaper
from tests.fake_pid_helpers import PID_LIMIT
from tests.fixtures.post_cut_graph import successor  # noqa: F401 -- pytest fixture
from tests.fixtures.process_cleanup_api import cleanup as _cleanup_psutil

pytest_plugins = ('tests.fixtures.guarded_device_home', 'tests.fixtures.device_moved_home')

REAL_USER_HOME = Path.home()
_SQLITE_DEFAULT_STATE_MODULES: dict[Path, bool] = {}
_SQLITE_TEMPLATE_LOCK = threading.Lock()
_LEGACY_JSON_STATE_ENTRIES = (
    "settings.json",
    "sessions.json",
    "discovered_chats.json",
    "scheduled_tasks.json",
    "watches.json",
    "watch_runtime.json",
    "task_requests",
)
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

# The variables that name a home, and the caller identity an Agent-launched
# pytest inherits from the live conversation. Tests must opt in to that context
# explicitly, or unrelated Harness/session assertions bind themselves to the
# live Agent session.
_CALLER_ENV = (
    "AVIBE_SESSION_ID",
    "AVIBE_CALLER_SESSION_PROOF",
    "AVIBE_RUN_ID",
    "AVIBE_NATIVE_SESSION_ID",
    "AVIBE_CALLER_SOURCE",
    "AVIBE_CALLER_BACKEND",
    "AVIBE_CALLER_PLATFORM",
    "AVIBE_CALLER_USER_ID",
    "AVIBE_CALLER_CHANNEL_ID",
    "AVIBE_CALLER_SESSION_KEY",
    "AVIBE_CALLER_MESSAGE_ID",
    "AVIBE_CALLER_WORKSPACE_ID",
    "AVIBE_CALLER_REMOTE",
    "AVIBE_CALLER_RESOURCE_CONTEXT",
    "VIBE_INTERNAL_DISPATCH_SOCKET",
    "VIBE_CURRENT_EXECUTABLE",
    "AVIBE_SKILL_WORKING_DIR",
    "AVIBE_SKILL_PROJECT_BASE",
    "AVIBE_SKILL_HOME",
    "AVIBE_SKILL_CODEX_HOME",
    "AVIBE_SKILL_CLAUDE_HOME",
    "AVIBE_SKILL_XDG_CONFIG_HOME",
    "AVIBE_BUILTIN_SKILLS_ROOT",
    "AVIBE_BUILTIN_SKILLS_SNAPSHOT_ID",
    # A pytest started from a desktop Runtime's terminal would otherwise act as
    # that Runtime, and every stop, restart and start refuses or claims by its id.
    "AVIBE_DESKTOP_RUNTIME_ID",
    "AVIBE_DESKTOP_RUNTIME_ROOT",
    "AVIBE_COMPUTER_USE_DRIVER_PATH",
    "AVIBE_COMPUTER_USE_POLICY_PATH",
    "AVIBE_COMPUTER_USE_STATE_DIR",
    "AVIBE_COMPUTER_USE_SNAPSHOT_PATH",
    # A pytest run as a `vibe watch` command inherits that cycle's identity, which
    # puts the bundled GitHub waiters under test into managed-watch mode.
    "AVIBE_WATCH_ID",
    "AVIBE_WATCH_LAST_DELIVERY",
)
# What the run started with, for the write tripwire.
_AMBIENT_AVIBE_HOME = os.path.expanduser(os.environ["AVIBE_HOME"]) if os.environ.get("AVIBE_HOME") else None
_REAL_PATH_HOME = inspect.getattr_static(Path, "home")


def _home_env(home: Path) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_RUNTIME_DIR": str(home / ".run"),
        "AVIBE_HOME": str(home / ".avibe"),
        "AVAULT_HOME": str(home / ".avault"),
        # Codex and Claude Code keep credentials under these, not under HOME.
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
    }
    if os.name == "nt":
        env.update(
            USERPROFILE=str(home),
            APPDATA=str(home / "AppData" / "Roaming"),
            LOCALAPPDATA=str(home / "AppData" / "Local"),
        )
    return env


_SESSION_HOME_PREFIX = "avt-"
_SESSION_HOME_MARKER = ".avibe-pytest-session.json"
_SESSION_HOME_MARKER_KIND = "avibe-pytest-session-home"
_SESSION_HOME_MARKER_SCHEMA = 1
_SESSION_HOME_MARKER_MAX_BYTES = 4096
_DARWIN_UNIX_SOCKET_MAX_BYTES = 103
# Longest AF_UNIX socket path built under a home:
# vibe/voicebox_settings.py state_dir() -> <home>/.avibe/state/voicebox, where
# packaging/avibe-device/avibe_device/v2_server.py binds control.sock (35 bytes after <home>).
_LONGEST_HOME_SOCKET_PARTS = (".avibe", "state", "voicebox", "control.sock")
# CPython's tempfile._RandomNameSequence appends 8 ASCII characters after prefix.
_MKDTEMP_RANDOM_LEN = 8
_STALE_SESSION_HOME_MIN_AGE_SECONDS = 3600.0
_STALE_SESSION_HOME_PID_REUSE_MARGIN_SECONDS = 300.0
_STALE_SESSION_HOME_MAX_REMOVALS = 5


def _is_ci_env(env: Mapping[str, str]) -> bool:
    for key in ("CI", "GITHUB_ACTIONS"):
        raw = env.get(key)
        if raw is not None and raw.strip().lower() not in {"", "0", "false"}:
            return True
    return False


def _darwin_home_fits_unix_socket(home: Path | str) -> bool:
    socket_path = os.path.join(os.fspath(home), *_LONGEST_HOME_SOCKET_PARTS)
    return len(os.fsencode(socket_path)) <= _DARWIN_UNIX_SOCKET_MAX_BYTES


def _darwin_root_fits_unix_socket(resolved_root: str) -> bool:
    sample_home = os.path.join(resolved_root, f"{_SESSION_HOME_PREFIX}{'x' * _MKDTEMP_RANDOM_LEN}")
    return _darwin_home_fits_unix_socket(sample_home)


def _select_session_home_dir(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the parent directory for ``_SESSION_HOME``, or ``None`` for stdlib default.

    Linux, Windows, and CI stay unchanged (``None`` on non-Darwin, ``/tmp`` on
    Darwin CI). On local macOS, follow ``TMPDIR`` only when its resolved path is
    an existing writable directory short enough that the longest Unix socket
    path under ``_SESSION_HOME`` stays within Darwin's 103-byte ``sun_path``
    limit; otherwise fall back to ``/tmp``.
    """
    active_platform = sys.platform if platform is None else platform
    active_env = os.environ if env is None else env
    if active_platform != "darwin":
        return None
    if _is_ci_env(active_env):
        return "/tmp"
    raw_tmpdir = active_env.get("TMPDIR")
    if not raw_tmpdir:
        return "/tmp"
    try:
        resolved = os.path.realpath(raw_tmpdir)
        st = os.stat(resolved)
    except (OSError, ValueError):
        return "/tmp"
    if not stat.S_ISDIR(st.st_mode) or not os.access(resolved, os.W_OK | os.X_OK):
        return "/tmp"
    if not _darwin_root_fits_unix_socket(resolved):
        return "/tmp"
    return resolved


def _write_session_home_marker(
    home: Path,
    *,
    pid: int | None = None,
    create_time: float | None = None,
    now: float | None = None,
) -> None:
    try:
        owner_pid = os.getpid() if pid is None else pid
        owner_create_time = (
            _cleanup_psutil.Process(owner_pid).create_time() if create_time is None else create_time
        )
        created_at = time.time() if now is None else now
        if (
            type(owner_pid) is not int
            or owner_pid <= 0
            or not isinstance(owner_create_time, (int, float))
            or isinstance(owner_create_time, bool)
            or not math.isfinite(owner_create_time)
            or owner_create_time <= 0
            or not isinstance(created_at, (int, float))
            or isinstance(created_at, bool)
            or not math.isfinite(created_at)
            or created_at <= 0
        ):
            return
        payload = json.dumps(
            {
                "schema": _SESSION_HOME_MARKER_SCHEMA,
                "kind": _SESSION_HOME_MARKER_KIND,
                "pid": owner_pid,
                "create_time": float(owner_create_time),
                "created_at": float(created_at),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(home / _SESSION_HOME_MARKER, flags, 0o600)
        try:
            stream = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with stream:
            stream.write(payload)
    except Exception:
        # Never fail a test run if writing the cleanup marker fails.
        pass


def _create_session_home(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    pid: int | None = None,
    create_time: float | None = None,
    now: float | None = None,
) -> Path:
    active_platform = sys.platform if platform is None else platform
    chosen_dir = _select_session_home_dir(platform=active_platform, env=env)
    if active_platform == "darwin" and chosen_dir not in (None, "/tmp"):
        try:
            created = Path(tempfile.mkdtemp(prefix=_SESSION_HOME_PREFIX, dir=chosen_dir)).resolve()
        except OSError:
            created = Path(tempfile.mkdtemp(prefix=_SESSION_HOME_PREFIX, dir="/tmp")).resolve()
        else:
            if not _darwin_home_fits_unix_socket(created):
                shutil.rmtree(created, ignore_errors=True)
                created = Path(tempfile.mkdtemp(prefix=_SESSION_HOME_PREFIX, dir="/tmp")).resolve()
    else:
        created = Path(tempfile.mkdtemp(prefix=_SESSION_HOME_PREFIX, dir=chosen_dir)).resolve()
    _write_session_home_marker(created, pid=pid, create_time=create_time, now=now)
    return created


def _remove_session_home(path: Path | None = None) -> None:
    target = _SESSION_HOME if path is None else path
    try:
        shutil.rmtree(target, ignore_errors=True)
    except Exception:
        pass


def _is_xdist_worker(config: pytest.Config | None = None, env: Mapping[str, str] | None = None) -> bool:
    active_env = os.environ if env is None else env
    if active_env.get("PYTEST_XDIST_WORKER"):
        return True
    return config is not None and hasattr(config, "workerinput")


def _probe_process_create_time(pid: int) -> tuple[str, float | None]:
    """Classify ``pid`` as ``('gone', None)``, ``('live', create_time)``, or ``('unclear', None)``."""
    try:
        proc = _REAL_PSUTIL_PROCESS(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return ("unclear", None)
        ct = proc.create_time()
    except psutil.ZombieProcess:
        return ("unclear", None)
    except psutil.NoSuchProcess:
        return ("gone", None)
    except (psutil.AccessDenied, psutil.Error, OSError):
        return ("unclear", None)
    if not isinstance(ct, (int, float)) or isinstance(ct, bool) or not math.isfinite(ct) or ct <= 0:
        return ("unclear", None)
    return ("live", float(ct))


def _owner_process_is_gone(
    pid: int,
    marker_create_time: float,
    *,
    current_pid: int,
    process_probe: Callable[[int], tuple[str, float | None]],
    reuse_margin_seconds: float = _STALE_SESSION_HOME_PID_REUSE_MARGIN_SECONDS,
) -> bool:
    if pid == current_pid:
        return False
    try:
        state, live_create_time = process_probe(pid)
    except Exception:
        return False
    if state == "gone":
        return True
    if state != "live":
        return False
    if (
        not isinstance(live_create_time, (int, float))
        or isinstance(live_create_time, bool)
        or not math.isfinite(live_create_time)
        or live_create_time <= 0
    ):
        return False
    return (live_create_time - marker_create_time) >= reuse_margin_seconds


def _read_session_home_candidate(
    candidate: Path,
    *,
    current_uid: int,
    own_identity: tuple[int, int] | None,
) -> tuple[os.stat_result, os.stat_result, int, float, float] | None:
    """Validate candidate directory and marker without following symlinks; return None if unclear."""
    try:
        entry_st = os.lstat(candidate)
    except OSError:
        return None
    if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISDIR(entry_st.st_mode):
        return None
    if entry_st.st_uid != current_uid:
        return None
    if own_identity is not None and (entry_st.st_dev, entry_st.st_ino) == own_identity:
        return None
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(candidate, dir_flags)
    except OSError:
        return None
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != current_uid:
            return None
        if (dir_st.st_dev, dir_st.st_ino) != (entry_st.st_dev, entry_st.st_ino):
            return None
        marker_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            marker_fd = os.open(_SESSION_HOME_MARKER, marker_flags, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            marker_st = os.fstat(marker_fd)
            if not stat.S_ISREG(marker_st.st_mode) or marker_st.st_uid != current_uid:
                return None
            if marker_st.st_size <= 0 or marker_st.st_size > _SESSION_HOME_MARKER_MAX_BYTES:
                return None
            chunks: list[bytes] = []
            total = 0
            while total <= _SESSION_HOME_MARKER_MAX_BYTES:
                chunk = os.read(marker_fd, _SESSION_HOME_MARKER_MAX_BYTES + 1 - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > _SESSION_HOME_MARKER_MAX_BYTES:
                return None
            raw = b"".join(chunks)
        finally:
            os.close(marker_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    schema = data.get("schema")
    kind = data.get("kind")
    pid = data.get("pid")
    marker_create_time = data.get("create_time")
    created_at = data.get("created_at")
    if (
        type(schema) is not int
        or schema != _SESSION_HOME_MARKER_SCHEMA
        or kind != _SESSION_HOME_MARKER_KIND
        or type(pid) is not int
        or pid <= 0
        or not isinstance(marker_create_time, (int, float))
        or isinstance(marker_create_time, bool)
        or not math.isfinite(marker_create_time)
        or marker_create_time <= 0
        or not isinstance(created_at, (int, float))
        or isinstance(created_at, bool)
        or not math.isfinite(created_at)
        or created_at <= 0
    ):
        return None
    return dir_st, marker_st, pid, float(marker_create_time), float(created_at)


def _sweep_stale_session_homes(
    roots: Sequence[Path],
    *,
    current_home: Path | None = None,
    current_pid: int | None = None,
    current_uid: int | None = None,
    now: float | None = None,
    min_age_seconds: float = _STALE_SESSION_HOME_MIN_AGE_SECONDS,
    reuse_margin_seconds: float = _STALE_SESSION_HOME_PID_REUSE_MARGIN_SECONDS,
    max_removals: int = _STALE_SESSION_HOME_MAX_REMOVALS,
    process_probe: Callable[[int], tuple[str, float | None]] = _probe_process_create_time,
) -> list[Path]:
    """Remove up to ``max_removals`` stale, marked ``avt-*`` session homes owned by dead runs."""
    if os.name == "nt" or not hasattr(os, "getuid") or max_removals <= 0:
        return []
    uid = os.getuid() if current_uid is None else current_uid
    pid_self = _REAL_OS_GETPID() if current_pid is None else current_pid
    now_ts = time.time() if now is None else now
    own_identity: tuple[int, int] | None = None
    if current_home is not None:
        try:
            own_st = os.lstat(current_home)
            own_identity = (own_st.st_dev, own_st.st_ino)
        except OSError:
            own_identity = None

    removed: list[Path] = []
    attempted = 0
    seen_roots: set[str] = set()
    for root in roots:
        if attempted >= max_removals:
            break
        try:
            root_key = os.path.realpath(root)
        except OSError:
            continue
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if attempted >= max_removals:
                        break
                    if not entry.name.startswith(_SESSION_HOME_PREFIX):
                        continue
                    candidate = Path(entry.path)
                    if _under_real_state(candidate, follows=False) is not None:
                        continue
                    parsed = _read_session_home_candidate(
                        candidate,
                        current_uid=uid,
                        own_identity=own_identity,
                    )
                    if parsed is None:
                        continue
                    dir_st, marker_st, owner_pid, marker_ct, created_at = parsed
                    if (
                        (now_ts - created_at) < min_age_seconds
                        or (now_ts - dir_st.st_mtime) < min_age_seconds
                        or (now_ts - marker_st.st_mtime) < min_age_seconds
                    ):
                        continue
                    if not _owner_process_is_gone(
                        owner_pid,
                        marker_ct,
                        current_pid=pid_self,
                        process_probe=process_probe,
                        reuse_margin_seconds=reuse_margin_seconds,
                    ):
                        continue
                    try:
                        recheck = os.lstat(candidate)
                    except OSError:
                        continue
                    if (
                        stat.S_ISLNK(recheck.st_mode)
                        or not stat.S_ISDIR(recheck.st_mode)
                        or recheck.st_uid != uid
                        or (recheck.st_dev, recheck.st_ino) != (dir_st.st_dev, dir_st.st_ino)
                    ):
                        continue
                    attempted += 1
                    try:
                        shutil.rmtree(candidate)
                    except OSError:
                        continue
                    removed.append(candidate)
        except OSError:
            continue
    return removed


def _startup_session_home_sweep_roots(
    session_home: Path | None = None,
    *,
    platform: str | None = None,
) -> tuple[Path, ...]:
    active_platform = sys.platform if platform is None else platform
    active_home = _SESSION_HOME if session_home is None else session_home
    roots = [active_home.parent]
    if active_platform == "darwin":
        try:
            fallback = Path("/tmp").resolve()
        except OSError:
            fallback = None
        if fallback is not None and fallback not in roots:
            roots.append(fallback)
    return tuple(roots)


# Isolation by construction: from here on the run's own home is a throwaway one,
# before any product module is imported, through collection, session fixtures
# and the gaps between tests. Per-test isolation swaps a test's home in and back
# to this one, never to the real one, so work that outlives its test -- the
# delayed Web Push thread that once migrated a developer's real database --
# resolves this home. On local macOS, follow TMPDIR when its resolved path keeps
# Unix sockets within Darwin's 103-byte limit, otherwise fall back to /tmp.
# Removed at `pytest_unconfigure` and `atexit`.
_IS_CI_STARTUP = _is_ci_env(os.environ)
_SESSION_HOME = _create_session_home()
atexit.register(_remove_session_home)
_credential_guard = credential_guard.Guard(_SESSION_HOME, REAL_USER_HOME)
for _name in _CALLER_ENV:
    os.environ.pop(_name, None)
os.environ.update(_home_env(_SESSION_HOME))
_credential_guard.isolate_environment()
Path.home = classmethod(lambda cls: _SESSION_HOME)


# Before the junitxml plugin reads its report path.
@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # A desktop caller is also whoever runs from a private tree's interpreter,
    # which no environment clearing undoes: every stop and restart under test
    # would act as that live Runtime.
    from vibe.desktop_runtime import _desktop_tree_runtime_id

    if config.option.basetemp:
        _credential_guard.test_roots.append(Path(config.option.basetemp).resolve())
    if _desktop_tree_runtime_id(sys.executable) is not None:
        raise pytest.UsageError(
            f"{sys.executable} is a desktop Runtime's private interpreter; run the tests with another Python"
        )
    if not _IS_CI_STARTUP and not _is_xdist_worker(config):
        try:
            _sweep_stale_session_homes(
                _startup_session_home_sweep_roots(),
                current_home=_SESSION_HOME,
            )
        except Exception:
            pass
    # In CI every pytest run reports what it ran, one file per run, so that
    # scripts/ci_scenario_evidence.py can tell which cited cases ran.
    junit_dir = os.environ.get("AVIBE_CI_JUNIT_DIR")
    if junit_dir and getattr(config.option, "xmlpath", "") is None:
        os.makedirs(junit_dir, exist_ok=True)
        config.option.xmlpath = os.path.join(junit_dir, f"{os.getpid()}-{time.monotonic_ns()}.xml")


# Every process a `reap_processes` test starts ends with it (tests/process_reaper.py):
# the running test's record, the run's warden, and what the reaper had to kill.
_active_test_processes: process_reaper.TestProcesses | None = None
_process_warden: process_reaper.Warden | None = None
_reaped_processes: list[str] = []
_TEST_PROCESSES = pytest.StashKey[process_reaper.TestProcesses]()


@pytest.fixture
def package_install_disk_capacity(monkeypatch, tmp_path):
    """Package-install tests model a machine, not the test host's free space."""
    from types import SimpleNamespace

    monkeypatch.setattr("vibe.upgrade._pip_destination", lambda _plan, _cwd: tmp_path)
    monkeypatch.setattr("vibe.upgrade._uv_cache_path", lambda _plan, _cwd: tmp_path)
    monkeypatch.setattr("vibe.upgrade.disk_usage", lambda _: SimpleNamespace(free=8 * 1024**3))


@pytest.fixture
def in_process_cli_control(monkeypatch):
    """Keep existing CLI behavior tests on the real warm handler, replacing only IPC.

    The stand-in controller builds each store a real one owns lazily, per request,
    from the test's state; a test lends its own through
    ``tests.cli_control_support.lent``. Socket/disconnect behavior is tested
    separately at the transport boundary.
    """
    import asyncio
    import concurrent.futures

    from core.handlers.cli_requests import WarmCliStores, handle_control_request
    from core.scheduled_tasks import ScheduledTaskStore
    from core.watches import ManagedWatchStore, WatchRuntimeStateStore
    from tests import cli_control_support
    from vibe import cli, internal_client

    opened = []

    class Controller:
        def __init__(self):
            self._stores = {}
            self.cli_control_stores = WarmCliStores(self)
            opened.append(self.cli_control_stores)
            self.scheduled_task_service = TaskService(self)
            self.watch_service = WatchService(self)

        def _store(self, name, factory, backend=lambda store: getattr(store, "_sqlite", None)):
            # Older refusal tests deliberately seed only their Agent/Session DB;
            # building a store before the refusal under test would import state.
            # A real controller already owns every one of these stores.
            if name not in self._stores:
                lent_store = getattr(cli_control_support.lent, name, None)
                store = self._stores[name] = lent_store if lent_store is not None else factory()
                if lent_store is None and backend(store) is not None:
                    opened.append(backend(store))
            return self._stores[name]

        @property
        def vibe_agent_store(self):
            return self._store("agent_store", cli._agent_store, backend=lambda store: store)

        @property
        def session_turns(self):
            return cli_control_support.lent.session_turns

        @property
        def model_hub_service(self):
            return cli_control_support.lent.model_hub_service

    class RequestStore:
        """Built on first use: Agent Run reads this store before its refusals."""

        def __init__(self, controller):
            self._controller = controller

        def __getattr__(self, name):
            store = self._controller._store(
                "request_store", cli._task_request_store, backend=lambda store: store.sqlite_backend
            )
            return getattr(store, name)

    class TaskService:
        def __init__(self, controller):
            self._controller = controller
            self.request_store = RequestStore(controller)

        @property
        def store(self):
            return self._controller._store("task_store", ScheduledTaskStore)

    class WatchService:
        def __init__(self, controller):
            self._controller = controller

        @property
        def store(self):
            return self._controller._store("watch_store", ManagedWatchStore)

        @property
        def runtime_store(self):
            return self._controller._store("watch_runtime_store", WatchRuntimeStateStore)

    def request(payload, **_kwargs):
        def serve():
            return asyncio.run(handle_control_request(Controller(), payload))

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return serve()
        # A test driving the sync CLI from inside its own loop: the service is
        # another process's loop, so serve this request on a loop of its own.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as service:
            return service.submit(serve).result()

    monkeypatch.setattr(internal_client, "control_request_sync", request)
    lent = dict(vars(cli_control_support.lent))
    yield cli_control_support.lent
    vars(cli_control_support.lent).update(lent)
    for store in opened:
        store.close()


@pytest.fixture(autouse=True)
def _record_test_processes(request):
    """For a ``reap_processes`` test, record every process it starts; ``pytest_runtest_teardown`` kills
    what is still running.

    Opt-in: only the suites that start real children carry the marker. A fixture,
    so the record begins after every module- and session-scoped fixture is set
    up: what those start belongs to them, not to this test. The warden starts
    with the first marked test, so a run without one never has it.
    """

    global _active_test_processes, _process_warden
    if _SIGNAL_GUARD_SUPPORTED and request.node.get_closest_marker("reap_processes") is not None:
        if _process_warden is None:
            _process_warden = process_reaper.Warden()
        _active_test_processes = request.node.stash[_TEST_PROCESSES] = process_reaper.TestProcesses(
            _process_warden
        )
    yield


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Open the test's network window before any fixture it needs is set up (tests/network_guard.py)."""

    marker = item.get_closest_marker("allow_network")
    if marker is not None and not (marker.kwargs.get("reason") or marker.args):
        pytest.fail("@pytest.mark.allow_network needs a reason")
    if marker is not None and item.get_closest_marker("integration") is None:
        # The opt-out lifts the guard process-wide, so it may open only in a run the unit suite is not part of.
        pytest.fail("@pytest.mark.allow_network is honoured only on an integration test")
    network_guard.begin_test(item.nodeid, allowed=marker is not None)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    """Reap after every finalizer of the test has run, so a process a fixture stops is gone first.

    The network window closes at the same point, so a refusal in any finalizer is the test's too.
    """

    global _active_test_processes
    try:
        return (yield)
    finally:
        _active_test_processes = None
        processes = item.stash.get(_TEST_PROCESSES, None)
        if processes is not None:
            _reaped_processes.extend(f"{item.nodeid}: {each}" for each in processes.reap())
        refused = network_guard.end_test()
        if refused:
            pytest.fail("refused network access past loopback:\n" + "\n".join(refused), pytrace=False)


@pytest.fixture
def reap_helper_spawns(request, tmp_path):
    """Reap what the test's helper interpreters spawned, by identity, and fail the test for each one left.

    A helper started with ``process_reaper.record_spawns`` appends each spawn to
    ``helper_spawn_record(tmp_path)``; once the helper exits those spawns
    reparent to init, where no record of this pytest process reaches them.
    Torn down after the test's own fixtures, so their cleanup runs first. A run
    killed before this teardown leaves them running. An orphan that names
    ``tmp_path`` but is in no record also fails the test, and is never
    signalled. POSIX only, like the reaper.
    """

    yield
    if not _SIGNAL_GUARD_SUPPORTED:
        return
    __tracebackhide__ = True
    reaped, orphans = process_reaper.end_helper_spawns(
        process_reaper.helper_spawn_record(tmp_path), tmp_path, request.node.stash.get(_TEST_PROCESSES, None)
    )
    problems = []
    if reaped:
        problems.append("spawns of this test's helper processes were still running and were killed: " + ", ".join(reaped))
    if orphans:
        problems.append("orphans naming this test's tmp_path are in no spawn record and were left running: " + ", ".join(orphans))
    if problems:
        pytest.fail("\n".join(problems))


def _module_uses_default_sqlite_state(request: pytest.FixtureRequest) -> bool:
    """Avoid creating a migration template for tests that never use SQLite state."""

    module = request.node.getparent(pytest.Module)
    module_path = Path(str(module.path))
    cached = _SQLITE_DEFAULT_STATE_MODULES.get(module_path)
    if cached is not None:
        return cached

    source = module_path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(source, filename=str(module_path))
    except SyntaxError:
        uses_sqlite = False
    else:
        uses_sqlite = any(
            _is_default_sqlite_call(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        )
    _SQLITE_DEFAULT_STATE_MODULES[module_path] = uses_sqlite
    return uses_sqlite


def _is_default_sqlite_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name):
        function_name = node.func.id
    elif isinstance(node.func, ast.Attribute):
        function_name = node.func.attr
    else:
        function_name = None
    if function_name in {"get_sqlite_state_path", "_vault_engine", "_open_vault_engine"}:
        return True
    if function_name not in {"ensure_sqlite_state", "create_sqlite_engine"}:
        return False
    return not node.args and not any(
        keyword.arg in {"db_path", "state_dir"} for keyword in node.keywords
    )


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _has_legacy_json_state(state_dir: Path) -> bool:
    return any(_path_present(state_dir / name) for name in _LEGACY_JSON_STATE_ENTRIES)


def _has_sqlite_sidecars(db_path: Path) -> bool:
    return any(
        _path_present(db_path.with_name(f"{db_path.name}{suffix}"))
        for suffix in _SQLITE_SIDECAR_SUFFIXES
    )


def _seed_absent_sqlite_database(template: Path, target: Path) -> None:
    """Publish a complete clone without replacing an opener's DB or its WAL."""
    if _path_present(target) or _has_sqlite_sidecars(target):
        return
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        shutil.copy2(template, staged)
        # Shared CI templates are 0o444 read-only; restore private writable mode on this test's clone.
        os.chmod(staged, 0o600)
        # Other openers don't take the fixture's lock. Even an atomic rename
        # can replace their live DB with a different inode under the same WAL.
        try:
            os.link(staged, target)
        except FileExistsError:
            pass  # Normal ensure handles the winner; never remove its sidecars.
    finally:
        staged.unlink()


def _resolve_shared_sqlite_template(
    env_var: str,
    *,
    script_location: str | None,
    heads: tuple[str, ...],
) -> Path | None:
    """Return a shard-provided read-only SQLite template iff its migration graph matches exactly."""
    raw_path = os.environ.get(env_var, "").strip()
    expected_loc = os.environ.get("AVIBE_CI_SQLITE_TEMPLATE_SCRIPT_LOCATION", "").strip()
    expected_heads_raw = os.environ.get("AVIBE_CI_SQLITE_TEMPLATE_HEADS", "").strip()
    if not raw_path or not expected_loc or not expected_heads_raw or not script_location:
        return None
    if os.path.realpath(script_location) != os.path.realpath(expected_loc):
        return None
    expected_heads = tuple(head for head in expected_heads_raw.split(",") if head)
    if heads != expected_heads:
        return None
    candidate = Path(raw_path)
    if not candidate.is_file() or _has_sqlite_sidecars(candidate):
        return None
    return candidate


def _unwrap_template_seeder(func: object) -> object:
    while getattr(func, "_avibe_template_seeder", False) and hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    return func


def _callable_snapshot(module: object, *, exclude: frozenset[str] = frozenset()) -> dict[str, object]:
    return {
        name: value
        for name, value in vars(module).items()
        if name not in exclude and callable(value)
    }


def _callables_unchanged(module: object, snapshot: dict[str, object]) -> bool:
    return all(getattr(module, name, None) is value for name, value in snapshot.items())


def _restore_template_seeder_bindings(raw_ensure: object, *, wrapper: object | None = None) -> None:
    for module in tuple(sys.modules.values()):
        try:
            existing = getattr(module, "ensure_sqlite_state", None)
            if wrapper is not None:
                should_restore = existing is wrapper
            else:
                should_restore = getattr(existing, "_avibe_template_seeder", False)
            if should_restore:
                setattr(module, "ensure_sqlite_state", raw_ensure)
        except Exception:
            continue


@pytest.fixture(scope="session")
def _sqlite_state_template_factory(tmp_path_factory):
    """Lazily build one empty SQLite database at the current migration head."""

    template_paths: dict[tuple, Path] = {}
    build_lock = threading.Lock()

    def get_template(*, pre_cut=False) -> Path:
        from storage import migrations

        with build_lock:
            # Fault graphs and table/column successors can run in one pytest
            # process. A clone belongs to the graph that built it, not its caller.
            cfg = migrations.alembic_config()
            script_location = cfg.get_main_option('script_location')
            heads = tuple(migrations._script_directory(cfg).get_heads())
            shared = _resolve_shared_sqlite_template(
                "AVIBE_CI_SQLITE_PRECUT_TEMPLATE" if pre_cut else "AVIBE_CI_SQLITE_STATE_TEMPLATE",
                script_location=script_location,
                heads=heads,
            )
            if shared is not None:
                return shared
            key = (pre_cut, script_location, heads)
            if key in template_paths:
                return template_paths[key]

            from sqlalchemy.exc import SAWarning

            from storage import importer

            raw_ensure = _unwrap_template_seeder(importer.ensure_sqlite_state)

            template_root = tmp_path_factory.mktemp("sqlite-state-template")
            state_dir = template_root / "state"
            built_path = state_dir / "vibe.sqlite"
            # Migration 0044 deliberately recreates ``agent_runs`` and restores
            # its expression indexes afterward; SQLAlchemy cannot reflect those
            # indexes during the rebuild, so suppress only that expected warning.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    category=SAWarning,
                    message=r"Skipped unsupported reflection of expression-based index ix_agent_runs_.*",
                )
                if pre_cut:
                    from tests.fixtures.registry_positions import seed_empty_predecessor
                    seed_empty_predecessor(built_path, test_root=template_root)
                else:
                    raw_ensure(
                        db_path=built_path,
                        state_dir=state_dir,
                        primary_platform="avibe",
                    )
            # The template is copied as one file into each test home. Checkpoint the
            # WAL first so no untracked -wal/-shm sidecars are needed by a clone.
            with closing(sqlite3.connect(built_path)) as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            template_paths[key] = built_path
            return built_path

    return get_template


@pytest.fixture
def registry_shape(request):
    """Install the selected successor before building a seed or trimming a fault graph."""
    shape = getattr(request, 'param', 'installed')
    if shape != 'installed':
        request.getfixturevalue('successor')(shape)
    return shape


@pytest.fixture
def precut_registry(tmp_path, _sqlite_state_template_factory, registry_shape):
    """Require the real epoch-3 parent. An optional second path is local to the test."""
    from config import paths

    def seed(path):
        path = path.resolve()
        path.relative_to(tmp_path.resolve())
        path.parent.mkdir(parents=True, exist_ok=True)
        _seed_absent_sqlite_database(_sqlite_state_template_factory(pre_cut=True), path)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
        return path

    seed(paths.get_sqlite_state_path())
    return seed


@pytest.fixture
def historical_parent_graph(monkeypatch, tmp_path, registry_shape):
    """A graph/model pair for source controls of migrations through the parent."""
    from tests.fixtures.registry_positions import parent_writer_context

    with parent_writer_context(monkeypatch, tmp_path):
        yield


@pytest.fixture
def original_cut_graph(monkeypatch, tmp_path):
    from tests.fixtures.registry_positions import parent_writer_context

    with parent_writer_context(monkeypatch, tmp_path, through_cut=True) as graph:
        # The sentinel test may extend this fixture-owned copy, not repatch the graph pointer.
        graph.resolve().relative_to(tmp_path.resolve())
        yield graph


@pytest.fixture
def historical_parent_writer(precut_registry, historical_parent_graph):
    """A seeded parent for retained writers, never permission for a candidate opener."""
    return precut_registry


@pytest.fixture
def offline_restore_processes(monkeypatch):
    # These database tests start no runtimes. Another lane's service/UI can
    # disappear between argv and environ reads, leaving its home unverifiable.
    # Keep the real offline guard, locks and pid files, but scope discovery.
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(()))


@pytest.fixture
def restore_state_dir(managed_state_dir, offline_restore_processes):
    return managed_state_dir


@pytest.fixture
def managed_state_dir(tmp_path, monkeypatch):
    """Select a real managed layout for tests which exercise offline restoration."""
    home = tmp_path / "données"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    state_dir = home / "state"
    state_dir.mkdir(parents=True)
    return state_dir


@pytest.fixture
def sqlite_db_factory(tmp_path, _sqlite_state_template_factory, request):
    """Give behavioral tests independent, fully initialized state databases.

    This is opt-in: migration/import tests still initialize their own empty DBs.
    An explicit template must be closed and checkpointed by its owning fixture.
    Only new paths inside this test's temporary directory may receive a copy.
    """

    def create(db_path: Path, *, template: Path | None = None) -> Path:
        db_path = db_path.resolve()
        db_path.relative_to(tmp_path.resolve())
        db_path.parent.mkdir(parents=True, exist_ok=True)
        source_path = template if template is not None else _sqlite_state_template_factory(
            pre_cut='precut_registry' in request.fixturenames)
        with source_path.open("rb") as source, db_path.open("xb") as target:
            shutil.copyfileobj(source, target)
        return db_path

    return create


@pytest.fixture(scope="session")
def _sqlite_schema_template_factory(tmp_path_factory):
    """Lazily build raw schema only, without running the JSON/data importer."""
    template_paths: dict[tuple, Path] = {}
    build_lock = threading.Lock()

    def get_template() -> Path:
        from storage import migrations

        with build_lock:
            cfg = migrations.alembic_config()
            script_location = cfg.get_main_option("script_location")
            heads = tuple(migrations._script_directory(cfg).get_heads())
            shared = _resolve_shared_sqlite_template(
                "AVIBE_CI_SQLITE_SCHEMA_TEMPLATE",
                script_location=script_location,
                heads=heads,
            )
            if shared is not None:
                return shared
            key = (script_location, heads)
            if key in template_paths:
                return template_paths[key]

            path = tmp_path_factory.mktemp("sqlite-schema-template") / "empty.sqlite"
            migrations.run_migrations(path)
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            template_paths[key] = path
            return path

    return get_template


@pytest.fixture
def configured_service_lock(_isolate_vibe_remote_home):
    """The exclusive service lifetime for a configured-peer launch in this test's home."""
    from vibe import runtime

    assert not runtime.service_instance_lock_attached_to_process()
    runtime.acquire_service_instance_lock()
    try:
        yield
    finally:
        runtime.release_service_instance_lock(verify_owner=True)


@pytest.fixture
def sqlite_schema_db_factory(sqlite_db_factory, _sqlite_schema_template_factory):
    """Opt ordinary setup into private raw schemas; constructors/imports stay real."""
    def create(db_path: Path) -> Path:
        return sqlite_db_factory(db_path, template=_sqlite_schema_template_factory())

    return create


@pytest.fixture(autouse=True)
def _isolate_vibe_remote_home(request, tmp_path, monkeypatch):
    isolated_home = tmp_path / "home"
    for name, value in _home_env(isolated_home).items():
        monkeypatch.setenv(name, value)
    if request.node.get_closest_marker("uses_real_paths"):
        monkeypatch.setattr(Path, "home", _REAL_PATH_HOME)
        return
    monkeypatch.setattr(Path, "home", lambda: isolated_home)
    monkeypatch.setenv("AVIBE_ALLOW_DEV_STATE_MIGRATION", "1")


@pytest.fixture(autouse=True)
def _reset_latest_version_cache():
    """Keep the process-lifetime version cache from crossing test boundaries.

    Its file tier already lands in each test's isolated home, but the memory
    tier is module state: one test's probe answer would otherwise satisfy the
    next test's lookup, and which test that is depends on the shuffle order.
    """

    def _reset() -> None:
        # A module that has never been imported holds no answers. Re-read at
        # teardown to include one the test itself imported.
        latest_version_cache = sys.modules.get("core.latest_version_cache")
        if latest_version_cache is not None:
            latest_version_cache._MEMORY.clear()  # noqa: SLF001

    _reset()
    yield
    _reset()


class _StubOnImport(importlib.abc.MetaPathFinder):
    """Give a module the running test's stubs as soon as the test first imports it.

    The autouse stubs below replace product functions that start background
    work. Importing their modules up front just to stub them cost every test file
    about a second locally and about three on a CI runner, because one of them
    imports all of ``core.handlers``. Most files never import any of them. A
    module that is not imported yet can start nothing, so its stubs wait here and
    are applied when its import finishes. This works however the module is
    reached, including from inside a test or from a thread.
    """

    def __init__(self) -> None:
        self.waiting: dict[str, list] = {}

    def find_spec(self, fullname, path, target=None):
        stubs = self.waiting.get(fullname)
        if not stubs:
            return None
        for finder in sys.meta_path:
            find_spec = getattr(finder, "find_spec", None)
            spec = None if finder is self or find_spec is None else find_spec(fullname, path, target)
            if spec is not None:
                break
        else:
            return None
        execute = getattr(spec.loader, "exec_module", None)
        if execute is None:
            return spec

        def execute_then_stub(module) -> None:
            execute(module)
            for stub in list(self.waiting.get(fullname, ())):
                stub(module)

        # Each find returns a fresh loader, so this changes only this import.
        spec.loader.exec_module = execute_then_stub
        return spec


_STUB_ON_IMPORT = _StubOnImport()
sys.meta_path.insert(0, _STUB_ON_IMPORT)


@contextmanager
def _stubbed_for_this_test(name: str, stub):
    """Apply ``stub`` to module ``name`` now if it is imported, else when this test first imports it.

    ``stub`` patches through the test's ``monkeypatch``, so its undo is the
    test's own. The fixtures using this are set up after ``monkeypatch`` and torn
    down before it, so an import that finishes while the test is being torn down
    cannot apply a stub that nothing will undo.
    """

    module = sys.modules.get(name)
    if module is not None:
        stub(module)
        yield
        return
    waiting = _STUB_ON_IMPORT.waiting.setdefault(name, [])
    waiting.append(stub)
    try:
        yield
    finally:
        waiting.remove(stub)


@pytest.fixture(autouse=True)
def _no_background_web_push(request: pytest.FixtureRequest, monkeypatch):
    """Keep the delayed Web Push sender off a thread that outlives its test.

    Persisting a notifiable Workbench message schedules
    ``_send_to_enabled_subscriptions`` on a daemon thread that sleeps
    ``WEB_PUSH_NOTIFICATION_DELAY_SECONDS`` and only then resolves the state
    paths. By then the test that scheduled it has usually ended; one such thread
    woke while the next test's home isolation was half applied, resolved the
    developer's real home and migrated its database. Scheduling still runs, and
    the payloads that would have been pushed are returned, so a test that asserts
    on them requests this fixture. ``real_web_push_sender`` opts out a test that
    drives the sender itself. Badge reconciliation uses a separate delayed
    worker that opens the then-current home; don't start it in unrelated tests.
    """

    if request.node.get_closest_marker("real_web_push_sender"):
        yield None
        return
    pushed: list[dict] = []

    def stub(web_push_notifications) -> None:
        monkeypatch.setattr(web_push_notifications, "_send_to_enabled_subscriptions", pushed.append)
        monkeypatch.setattr(web_push_notifications, "schedule_badge_reconciliation", lambda user_key, context: None)

    with _stubbed_for_this_test("core.web_push_notifications", stub):
        yield pushed


@pytest.fixture(autouse=True)
def _no_login_shell_lookup(monkeypatch):
    """Keep a Runtime start from running the developer's login shell.

    ``runtime.start_service`` and ``runtime.start_ui`` ask the login shell for
    its ``PATH``, which runs the developer's own startup files and makes the
    environment a test sees depend on them. The lookup reports no ``PATH`` here,
    so a start keeps the caller's. A test of the lookup drives ``resolve_with``
    with a shell it wrote, or replaces ``login_shell_path`` itself. The answer
    cached for the process does not cross test boundaries.
    """

    def stub(login_path) -> None:
        login_path._runtime_path.cache_clear()  # noqa: SLF001
        monkeypatch.setattr(login_path, "login_shell_path", lambda: login_path.LoginPath(None, "test"))

    with _stubbed_for_this_test("vibe.login_path", stub):
        yield
    login_path = sys.modules.get("vibe.login_path")
    if login_path is not None:
        login_path._runtime_path.cache_clear()  # noqa: SLF001


@pytest.fixture(autouse=True)
def _isolate_avault_staging_fallback(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch):
    """Redirect avault fallback staging roots into per-test tmp_path and clear status cache."""
    if request.node.get_closest_marker("uses_real_paths"):
        yield
        return

    staging_root = tmp_path / "avault-verified-fallback"

    def stub(avault_verification) -> None:
        avault_verification.clear_avault_verification_cache()
        monkeypatch.setattr(
            avault_verification,
            "_os_staging_fallback_candidates",
            lambda: [(staging_root, tmp_path)],
        )

    with _stubbed_for_this_test("core.avault_verification", stub):
        yield
    avault_verification = sys.modules.get("core.avault_verification")
    if avault_verification is not None:
        avault_verification.clear_avault_verification_cache()


def _models_dev_unreachable(_previous: dict) -> dict:
    raise OSError("tests do not fetch models.dev")


@pytest.fixture(autouse=True)
def _no_catalog_fetch(request: pytest.FixtureRequest, monkeypatch):
    """Keep the remote catalog fetches off the network and off threads that outlive their test.

    Reading the backend model catalog or the models.dev catalog from a fresh home
    finds its cache stale and starts a daemon thread that fetches over the network
    and only then resolves the state directory to write the cache, usually after
    the test has ended -- the same shape as the Web Push sender, and the real-home
    tripwire caught both writing the developer's state. Each scheduler reports
    that no refresh started.

    A foreground read of models.dev with no fresh copy fetches on the caller's
    thread: Model Hub reads it whenever it seeds Vibey, so any such test fetched
    models.dev and a slow answer held its CI shard until the watchdog. That fetch
    fails here as it does offline, so the reader keeps a stale copy or reports
    the catalog unavailable. ``real_catalog_refresh`` opts out a test that drives
    a refresh or fetch itself.
    """

    if request.node.get_closest_marker("real_catalog_refresh"):
        yield
        return

    def stub_backend_catalog(backend_model_catalog) -> None:
        monkeypatch.setattr(backend_model_catalog, "schedule_remote_catalog_refresh", lambda: False)

    def stub_models_dev(models_dev) -> None:
        monkeypatch.setattr(models_dev, "_refresh_in_background", lambda: False)
        monkeypatch.setattr(models_dev, "_fetch_catalog", _models_dev_unreachable)

    with (
        _stubbed_for_this_test("vibe.backend_model_catalog", stub_backend_catalog),
        _stubbed_for_this_test("vibe.models_dev_catalog", stub_models_dev),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_desktop_session_probe(request: pytest.FixtureRequest, monkeypatch):
    """Keep a restart or start from asking macOS which login session the test runs in.

    ``schedule_restart`` and ``vibe start`` ask ``launchctl`` whether the caller
    is in the user's desktop session, and a caller outside it hands its restart
    to the running service. The answer would depend on where the developer
    started pytest, so here the caller is never outside. ``real_desktop_session_probe``
    opts out a test that drives the decision with a probe of its own.
    """

    if request.node.get_closest_marker("real_desktop_session_probe"):
        yield
        return

    def stub(restart_supervisor) -> None:
        monkeypatch.setattr(restart_supervisor, "outside_desktop_session", lambda: False)

    with _stubbed_for_this_test("vibe.restart_supervisor", stub):
        yield


@pytest.fixture(autouse=True)
def _seed_sqlite_state_template(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    _isolate_vibe_remote_home,
    _sqlite_state_template_factory,
    monkeypatch,
):
    """Clone a migrated empty DB before ordinary tests touch default state.

    Migration/bootstrap tests opt out with ``no_sqlite_template`` because their
    purpose is to exercise the real upgrade/import path from an unseeded DB.
    Real-path tests are always read-only and must never receive a template copy.
    Every other test keeps its per-test database copy, so writes and schema
    mutations remain isolated without replaying all migrations per test.

    Modules that directly reference default SQLite helpers keep eager seeding so
    direct ``create_sqlite_engine()`` opens see a migrated DB. All other
    non-opted-out tests hook ``storage.importer.ensure_sqlite_state`` lazily on
    import, so tests that never import ``storage.importer`` pay zero template
    cost while store/service/API tests (``VibeAgentStore``, ``TaskExecutionStore``,
    ``SettingsStore``, ``SessionsStore``, etc.) reuse the per-session template
    whenever initializing an empty default database inside ``tmp_path`` with no
    legacy JSON files or patched migration entry points.
    """

    if (
        request.node.get_closest_marker("uses_real_paths")
        or request.node.get_closest_marker("no_sqlite_template")
    ):
        importer = sys.modules.get("storage.importer")
        if importer is not None:
            raw_ensure = _unwrap_template_seeder(importer.ensure_sqlite_state)
            _restore_template_seeder_bindings(raw_ensure)
        yield
        return

    def template_factory():
        return _sqlite_state_template_factory(pre_cut='precut_registry' in request.fixturenames)

    if _module_uses_default_sqlite_state(request):
        from config import paths

        target = paths.get_sqlite_state_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        _seed_absent_sqlite_database(template_factory(), target)

    allowed_root = tmp_path.resolve()
    active = True
    installed_wrappers: list[tuple[object, object]] = []

    def stub_importer(importer) -> None:
        from config import paths

        raw_ensure = _unwrap_template_seeder(importer.ensure_sqlite_state)
        importer_callables = _callable_snapshot(
            importer,
            exclude=frozenset({"ensure_sqlite_state"}),
        )
        migrations_mod = sys.modules.get("storage.migrations")
        migrations_callables = (
            _callable_snapshot(migrations_mod) if migrations_mod is not None else None
        )

        @wraps(raw_ensure)
        def seeded_ensure_sqlite_state(*, db_path=None, state_dir=None, primary_platform=None):
            if (
                active
                and (primary_platform is None or bool(str(primary_platform).strip()))
                and _callables_unchanged(importer, importer_callables)
            ):
                current_migrations = sys.modules.get("storage.migrations")
                migrations_clean = (
                    current_migrations is None
                    or migrations_callables is None
                    or _callables_unchanged(current_migrations, migrations_callables)
                )
                if migrations_clean:
                    default_db = paths.get_sqlite_state_path().expanduser().resolve()
                    default_state_dir = paths.get_state_dir().expanduser().resolve()
                    resolved_db = Path(db_path).expanduser().resolve() if db_path is not None else default_db
                    resolved_state_dir = (
                        Path(state_dir).expanduser().resolve() if state_dir is not None else default_state_dir
                    )
                    if (
                        resolved_db == default_db
                        and resolved_state_dir == default_state_dir
                        and resolved_db.is_relative_to(allowed_root)
                        and not _path_present(resolved_db)
                        and not _has_sqlite_sidecars(resolved_db)
                        and not _has_legacy_json_state(resolved_state_dir)
                    ):
                        # Preserve the source-checkout dev-state guard before touching disk.
                        importer.guard_source_checkout_default_state_migration(resolved_db)
                        template = template_factory()
                        with _SQLITE_TEMPLATE_LOCK:
                            if (
                                not _path_present(resolved_db)
                                and not _has_sqlite_sidecars(resolved_db)
                                and not _has_legacy_json_state(resolved_state_dir)
                            ):
                                if db_path is None and state_dir is None:
                                    paths.ensure_data_dirs()
                                else:
                                    resolved_state_dir.mkdir(parents=True, exist_ok=True)
                                    resolved_db.parent.mkdir(parents=True, exist_ok=True)
                                _seed_absent_sqlite_database(template, resolved_db)
            return raw_ensure(
                db_path=db_path,
                state_dir=state_dir,
                primary_platform=primary_platform,
            )

        seeded_ensure_sqlite_state._avibe_template_seeder = True  # type: ignore[attr-defined]
        installed_wrappers.append((seeded_ensure_sqlite_state, raw_ensure))
        monkeypatch.setattr(importer, "ensure_sqlite_state", seeded_ensure_sqlite_state)
        for module in tuple(sys.modules.values()):
            try:
                existing = getattr(module, "ensure_sqlite_state", None)
                if existing is raw_ensure or getattr(existing, "_avibe_template_seeder", False):
                    monkeypatch.setattr(module, "ensure_sqlite_state", seeded_ensure_sqlite_state)
            except Exception:
                continue

    with _stubbed_for_this_test("storage.importer", stub_importer):
        try:
            yield
        finally:
            active = False
            for wrapper, raw_ensure in installed_wrappers:
                _restore_template_seeder_bindings(raw_ensure, wrapper=wrapper)


@pytest.fixture(autouse=True)
def _reset_cached_sqlite_engines():
    """Keep process-local SQLite caches scoped to each isolated test.

    Reset both path-keyed state and the revision/epoch cached for the installed graph.
    """

    def _reset() -> None:
        # A module that has never been imported cannot own cached state. Re-read
        # at teardown to include modules first imported by the test itself.
        db = sys.modules.get("storage.db")
        if db is not None:
            db.dispose_cached_sqlite_engines()
        importer = sys.modules.get("storage.importer")
        if importer is not None:
            importer.reset_ensured_sqlite_state()
            for name in ('_installed_schema_revision', '_installed_schema_epoch'):
                cache = getattr(importer, name, None)
                if cache is not None:
                    cache.cache_clear()
                elif isinstance(importer, type(sys)):
                    raise AttributeError(f'storage.importer is missing {name}')  # Only partial test doubles may omit it.

    _reset()
    yield
    _reset()


# Captured when pytest loads this file, before any test can replace them: tests
# stub `os.getpid` and `runtime.psutil.Process` -- the psutil module global that
# psutil's own `parents()` resolves through -- and the guard must not ask a fake.
_REAL_OS_KILL = getattr(os, "kill", None)
_REAL_OS_KILLPG = getattr(os, "killpg", None)
_REAL_OS_GETPID = os.getpid
_REAL_OS_GETPGID = getattr(os, "getpgid", None)
_REAL_OS_GETSID = getattr(os, "getsid", None)
_REAL_OS_GETPGRP = getattr(os, "getpgrp", None)
_REAL_PSUTIL_PROCESS = _cleanup_psutil.Process
_REAL_PSUTIL_PROCESS_INIT = psutil.Process.__init__
_REAL_PSUTIL_PIDS = psutil.pids
_REAL_POPEN_INIT = subprocess.Popen.__init__

# The packages the wheel ships: a process lookup made from one of them is the
# product's, and that is where a test's fake pid must not reach the real table.
_PRODUCT_PACKAGES = frozenset({"vibe", "config", "core", "modules", "storage"})


def _describe_pid(pid: int) -> str:
    try:
        return f"{pid} ({_REAL_PSUTIL_PROCESS(pid).name()})"
    except psutil.Error:
        return f"{pid} (no such process)"


class _ForeignSignalGuard:
    """One test's record of the processes it may signal.

    The contract: refuse any signal that could reach a process outside this
    pytest run. That is this pytest process, its process group, ``-1``, and any
    process that neither descends from this pytest process, nor sits in a
    process group or session founded by a process the test owns, nor names this
    test's own ``tmp_path`` in its command line -- so pytest's ancestors, the CI
    runner and a developer's live Avibe service are all refused. It does not
    isolate tests in the same run from each other: a process started by a
    module- or session-scoped fixture, or left running by an earlier test,
    descends from this pytest process and stays signalable.

    The test owns its ``subprocess.Popen`` children and any process it has
    signalled as its own; the founder rule keeps an orphan in a spawned child's
    group signalable after reparenting hides it from ancestry. The directory
    rule covers a detached grandchild, which keeps nothing else that ties it to
    the test and is what harnesses such as the Model Hub e2e driver clean up by:
    a process whose command line names this test's ``tmp_path``, or a fresh
    directory the test claimed for its own runtime (``claim_test_directory``).
    It is the only grant over processes outside the tree, so it names the
    test's own directories, never a shared temp root. A pid that names no process
    gets the ESRCH the real call would raise, delivered to nothing, because a
    descendant the test collected may exit before it is signalled. Signal 0 is
    a liveness probe and passes.

    The same record bounds what the product may look up. A ``psutil.Process``,
    or a signal-0 probe of a pid or a group, made from the product's packages
    must name this pytest process, a process the test owns, one psutil listed
    during the test, or a pid no process can hold: for any other pid the answer depends on which
    process, if any, holds it on the machine running the test, which is how a
    fake pid such as 1234 turned into a refusal on the one CI runner where a
    real process held it. With nothing holding the pid the lookup fails at
    once, so such a test fails everywhere instead; the pids
    ``tests.fake_pid_helpers.fake_pid`` hands out are the ones that stand for
    no process. A listing makes every pid it saw fair, so a fake pid that
    collides with one the test listed earlier still slips through; that test
    has failed on every machine where the pid was free.
    """

    def __init__(self, test_temp: Path) -> None:
        self.me = _REAL_OS_GETPID()
        # The whole final component: `test_x1` must not claim `test_x10`.
        self.names_own_directory = [process_reaper.names_path(test_temp)]
        self.owned: set[int] = set()
        # Every pid psutil listed while this test ran: a scan finds real processes by design.
        self.listed: set[int] = set()
        self.violations: list[str] = []

    def _owns(self, pid: int) -> bool:
        if pid == self.me:
            return False
        if pid in self.owned:
            return True
        ancestor, seen = pid, set()
        while ancestor > 0 and ancestor not in seen:
            seen.add(ancestor)
            try:
                ancestor = _REAL_PSUTIL_PROCESS(ancestor).ppid()
            except psutil.Error:
                break
            if ancestor == self.me:
                self.owned.add(pid)
                return True
        for founder_of in (_REAL_OS_GETPGID, _REAL_OS_GETSID):
            try:
                founder = founder_of(pid)
            except OSError:
                continue
            if founder in self.owned:
                self.owned.add(pid)
                return True
        try:
            cmdline = _REAL_PSUTIL_PROCESS(pid).cmdline()
        except psutil.Error:
            cmdline = []
        if any(names(part) for names in self.names_own_directory for part in cmdline):
            self.owned.add(pid)
            return True
        return False

    @staticmethod
    def _in_group(pid: int, pgid: int) -> bool:
        try:
            return _REAL_OS_GETPGID(pid) == pgid
        except OSError:
            return False

    def _group_reason(self, pgid: int) -> str | None:
        if pgid == _REAL_OS_GETPGRP():
            return f"process group {pgid} is this pytest process's own"
        members = [pid for pid in _REAL_PSUTIL_PIDS() if self._in_group(pid, pgid)]
        # A member can exit between the listing and its ownership check, as the
        # short-lived commands a shell group runs do; only one still there is foreign.
        foreign = [pid for pid in members if not self._owns(pid) and self._in_group(pid, pgid)]
        if foreign:
            return f"process group {pgid} holds processes this test did not start: " + ", ".join(
                _describe_pid(pid) for pid in foreign
            )
        if not members and pgid not in self.owned:
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        self.owned.add(pgid)
        return None

    def _reason(self, pid: int) -> str | None:
        """Why ``kill(pid, ...)`` could reach a process this test did not start.

        Raises the ``ProcessLookupError`` the real call would when nothing
        answers to ``pid``.
        """

        if pid == -1:
            return "pid -1 addresses every process this user may signal"
        if pid <= 0:
            return self._group_reason(-pid if pid else _REAL_OS_GETPGRP())
        if pid == self.me:
            return f"pid {pid} is this pytest process itself"
        if self._owns(pid):
            return None
        # Probed before refusing, so a vanished target is not mistaken for a
        # foreign one; raised here rather than by the real call, which could
        # reach a process that took the pid in between.
        try:
            _REAL_OS_KILL(pid, 0)
        except ProcessLookupError:
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH)) from None
        except PermissionError:
            pass
        return f"pid {_describe_pid(pid)} is not a process this test started"

    def refuse_foreign(self, primitive: str, target, sig, kill_target) -> None:
        __tracebackhide__ = True
        if sig == 0 or not isinstance(target, int):
            return
        reason = self._reason(kill_target)
        if reason is None:
            return
        try:
            name = signal.Signals(sig).name
        except ValueError:
            name = str(sig)
        message = (
            f"os.{primitive}({target}, {name}) was not delivered: {reason}. A test may "
            "signal only processes it started; stub the stop path that reached this "
            "instead of letting it act on a fake pid."
        )
        self.violations.append(message)
        # A BaseException, so a production `except Exception` around the signal
        # cannot swallow it; the teardown check covers anything broader.
        pytest.fail(message)

    def refuse_unknown_lookup(self, lookup: str, pid: int, caller) -> None:
        """Fail the test when the product's ``lookup`` of ``pid`` would read whatever the machine holds there."""

        __tracebackhide__ = True
        if pid == self.me or pid >= PID_LIMIT or pid in self.listed or self._owns(pid):
            return
        message = (
            f"{caller.f_globals.get('__name__')}.{caller.f_code.co_name} looked up pid "
            f"{_describe_pid(pid)} through {lookup}, a pid this test neither started nor found "
            "by listing processes, so what the product reads depends on which process, if any, "
            "holds that pid on the machine running the test. Use "
            "tests.fake_pid_helpers.fake_pid() for a pid that stands for no process, or start a "
            "real process when the product must read its identity."
        )
        self.violations.append(message)
        pytest.fail(message)


# The running test's guard, or None between tests and in opted-out tests.
_active_signal_guard: _ForeignSignalGuard | None = None


def claim_test_directory(path: Path) -> None:
    """Let the running test signal the processes whose command line names ``path``.

    For a harness that roots its runtime in a fresh directory of its own outside
    ``tmp_path``, such as the Model Hub e2e app under ``/tmp``, whose socket
    paths would not fit under ``tmp_path``. Claim only a directory this test
    just created with a unique name, never a shared root. Both spellings are
    claimed, as written and as resolved: on macOS ``/tmp`` is ``/private/tmp``,
    and what the app starts names whichever spelling it was handed.
    """

    if _active_signal_guard is not None:
        for spelling in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
            _active_signal_guard.names_own_directory.append(process_reaper.names_path(Path(spelling)))


def _called_from_product(caller) -> bool:
    return caller.f_globals.get("__name__", "").partition(".")[0] in _PRODUCT_PACKAGES


def _guarded_kill(pid, sig):
    __tracebackhide__ = True
    guard = _active_signal_guard
    if guard is not None:
        caller = sys._getframe(1)
        if sig == 0 and isinstance(pid, int) and pid > 0 and _called_from_product(caller):
            guard.refuse_unknown_lookup("os.kill(pid, 0)", pid, caller)
        guard.refuse_foreign("kill", pid, sig, pid)
    return _REAL_OS_KILL(pid, sig)


def _guarded_killpg(pgid, sig):
    __tracebackhide__ = True
    guard = _active_signal_guard
    if guard is not None:
        caller = sys._getframe(1)
        # A group is named by its leader's pid.
        if sig == 0 and isinstance(pgid, int) and pgid > 0 and _called_from_product(caller):
            guard.refuse_unknown_lookup("os.killpg(pgid, 0)", pgid, caller)
        # libc's killpg(pgid) is kill(-pgid): on macOS a negative pgid names one pid.
        guard.refuse_foreign("killpg", pgid, sig, -pgid if isinstance(pgid, int) else pgid)
    return _REAL_OS_KILLPG(pgid, sig)


@wraps(_REAL_POPEN_INIT)
def _recording_popen_init(popen, *args, **kwargs):
    _REAL_POPEN_INIT(popen, *args, **kwargs)
    guard = _active_signal_guard
    if guard is not None:
        guard.owned.add(popen.pid)
    processes = _active_test_processes
    if processes is not None:
        processes.record(popen.pid)


@wraps(_REAL_PSUTIL_PROCESS_INIT)
def _guarded_process_init(process, pid=None):
    __tracebackhide__ = True
    guard = _active_signal_guard
    caller = sys._getframe(1)
    # The guard reads the real table through this same constructor.
    if guard is not None and caller.f_globals is not globals() and isinstance(pid, int) and pid > 0:
        if caller.f_globals.get("__name__", "").partition(".")[0] == "psutil":
            # What psutil constructs itself it has listed: process_iter, children(), parents().
            guard.listed.add(pid)
        elif _called_from_product(caller):
            guard.refuse_unknown_lookup("psutil.Process", pid, caller)
    _REAL_PSUTIL_PROCESS_INIT(process, pid)


@wraps(_REAL_PSUTIL_PIDS)
def _listing_pids():
    pids = _REAL_PSUTIL_PIDS()
    guard = _active_signal_guard
    if guard is not None:
        guard.listed.update(pids)
    return pids


# Installed once for the whole run rather than per test through `monkeypatch`:
# a test's own `monkeypatch.undo()` would otherwise remove the guard mid-test.
# psutil's `send_signal`/`terminate`/`kill` and `subprocess.Popen`'s all end in
# `os.kill` on POSIX, so replacing the `os` attributes covers them. POSIX only:
# on Windows `os.kill` is TerminateProcess (and signal 0 is CTRL_C_EVENT, not a
# probe), `os.killpg` does not exist, and the product's Windows stop path calls
# TerminateProcess through ctypes, so wrapping `os.kill` there would guard
# nothing the product reaches. Every psutil lookup constructs a `Process`, and
# `process_iter` lists through the module's `pids`; a test that replaces
# `psutil.Process` with its own fake bypasses both, as it means to.
_SIGNAL_GUARD_SUPPORTED = os.name != "nt" and _REAL_OS_KILLPG is not None
if _SIGNAL_GUARD_SUPPORTED:
    os.kill = _guarded_kill
    os.killpg = _guarded_killpg
    subprocess.Popen.__init__ = _recording_popen_init
    psutil.Process.__init__ = _guarded_process_init
    psutil.pids = _listing_pids
    # Private cleanup calls still go through the same ownership/lookup guards.
    _cleanup_psutil.Process.__init__ = _guarded_process_init
    _cleanup_psutil.pids = _listing_pids


@pytest.fixture(autouse=True)
def _foreign_signal_guard(request, tmp_path):
    """Fail any test that signals a process it did not start, and deliver nothing.

    Tests routinely make ``pid_alive`` true for fake pids such as 1234 or 5678.
    One stop path left unstubbed then signals whatever real process holds that
    pid -- on a CI runner that was the pytest process itself, on a developer
    machine it can be the live Avibe service. Processes a test starts stay
    signalable; ``allow_foreign_signals(reason=...)`` opts a test out.

    A fake pid the product only reads is as machine-dependent: a desktop start
    that asked psutil for pid 1234's environment was refused on the one runner
    where a root process held 1234. So the product's lookups are bounded the
    same way.
    """

    global _active_signal_guard
    marker = request.node.get_closest_marker("allow_foreign_signals")
    if marker is not None:
        if not (marker.kwargs.get("reason") or marker.args):
            pytest.fail("@pytest.mark.allow_foreign_signals needs a reason")
        yield None
        return
    if not _SIGNAL_GUARD_SUPPORTED:
        yield None
        return
    guard = _ForeignSignalGuard(tmp_path)
    _active_signal_guard = guard
    try:
        yield guard
    finally:
        _active_signal_guard = None
    __tracebackhide__ = True
    if guard.violations:
        pytest.fail("signals and lookups this test may not make were blocked:\n" + "\n".join(guard.violations))


# The developer's real Avibe state: both homes under REAL_USER_HOME, plus the
# custom home AVIBE_HOME names when pytest starts with one, each spelled as
# written and as resolved, because the legacy name is usually a symlink to the
# current one. Fixed when pytest loads this file, before any test replaces HOME,
# AVIBE_HOME or `Path.home`; teardown restores them, so work that outlives a test
# resolves exactly these. The SQLite migration guard cannot stand in for this:
# every test runs with its opt-in flag set and with `Path.home` naming the test's
# own home, so under pytest neither of its checks can recognise the real database.
_REAL_STATE_HOMES = [
    home / name
    for home in _credential_guard.ambient_homes
    for name in (".avibe", ".vibe_remote")
]
if _AMBIENT_AVIBE_HOME:
    _REAL_STATE_HOMES.append(Path(_AMBIENT_AVIBE_HOME))
_REAL_STATE_ROOTS = tuple(
    sorted(
        {
            spelling
            for home in _REAL_STATE_HOMES
            for spelling in (os.path.abspath(home), os.path.realpath(home))
        }
    )
)
_WRITE_OPEN_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
# Every path-mutating audit event CPython raises, mapped to the arguments that
# name a path it writes, each with the index of its dir_fd (None when the event
# carries none). shutil's copy, move and chown helpers end in these events or in
# `open`; only rmtree is listed itself, because its fd-based walk names entries
# relative to descriptors. `open` and `sqlite3.connect` depend on their mode.
_WRITE_EVENTS = {
    "os.mkdir": ((0, 2),),
    "os.rmdir": ((0, 1),),
    "os.remove": ((0, 1),),
    "os.rename": ((0, 2), (1, 3)),
    "os.symlink": ((1, 2),),
    "os.link": ((1, 3),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.utime": ((0, 3),),
    "os.truncate": ((0, None),),
    "os.chflags": ((0, None),),
    "os.setxattr": ((0, None),),
    "os.removexattr": ((0, None),),
    "shutil.rmtree": ((0, 1),),
}
_TRIPWIRE_EVENTS = frozenset({"open", "sqlite3.connect", *_WRITE_EVENTS})
# Events that act on a final symlink itself rather than on what it names.
_LINK_LEVEL_EVENTS = frozenset(
    {"os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.symlink", "os.link", "shutil.rmtree"}
)
# What the audit arguments carry for a dir_fd the caller did not pass.
_NO_DIR_FD = (None, -1)
# Every refused write in this run, in order. A daemon thread or a broad `except`
# can swallow the refusal itself; this record is what fails the session.
_real_home_writes: list[str] = []
_tripwire_busy = threading.local()


def _descriptor_path(fd: int) -> str | None:
    """The directory an open descriptor names, where the platform can say."""

    try:
        if sys.platform == "darwin":
            import fcntl

            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, AttributeError):
        return None


def _under_real_state(path, dir_fd=None, *, follows: bool = True) -> str | None:
    if isinstance(path, int):
        return None  # a descriptor: its own open was checked by name
    text = os.fsdecode(path)
    if not os.path.isabs(text) and dir_fd not in _NO_DIR_FD:
        directory = _descriptor_path(dir_fd)
        if directory is None:
            return None
        text = os.path.join(directory, text)
    absolute = os.path.abspath(text)
    # Resolved as well, so an alias -- a symlink elsewhere into a protected home --
    # is recognised; an operation on a link itself resolves only its directory.
    head, tail = os.path.split(absolute)
    resolved = os.path.realpath(absolute) if follows else os.path.join(os.path.realpath(head), tail)
    for spelling in (absolute, resolved):
        if any(spelling == root or spelling.startswith(root + os.sep) for root in _REAL_STATE_ROOTS):
            return absolute
    return None


def _sqlite_write_target(database) -> str | None:
    text = os.fsdecode(database)
    if not text.startswith("file:"):
        return _under_real_state(text)
    uri = urllib.parse.urlsplit(text)
    query = urllib.parse.parse_qs(uri.query)
    # Only an immutable open writes nothing: `mode=ro` on a WAL database can still
    # create its `-shm` sidecar.
    if query.get("immutable") == ["1"]:
        return None
    return _under_real_state(urllib.request.url2pathname(uri.path))


def _real_state_writes(event: str, args: tuple) -> list[str]:
    if event == "open":
        path, mode, flags = args
        if isinstance(flags, int):
            writes = bool(flags & _WRITE_OPEN_FLAGS)
        else:
            writes = any(letter in (mode or "") for letter in "wax+")
        targets = [_under_real_state(path)] if writes else []
    elif event == "sqlite3.connect":
        targets = [_sqlite_write_target(args[0])]
    else:
        follows = event not in _LINK_LEVEL_EVENTS
        targets = [
            # shutil.rmtree carries its dir_fd only from Python 3.12.
            _under_real_state(
                args[at], args[fd_at] if fd_at is not None and fd_at < len(args) else None, follows=follows
            )
            for at, fd_at in _WRITE_EVENTS[event]
        ]
    return [target for target in targets if target is not None]


def _describe_guard_refusal(event: str, targets: list[str]) -> str:
    frames = [
        f"{frame.filename}:{frame.lineno} in {frame.name}"
        for frame in traceback.extract_stack()
        if frame.filename.startswith(_REPO_ROOT) and frame.filename != __file__
    ]
    return (
        f"{event} {', '.join(targets)} from thread {threading.current_thread().name} during "
        f"{os.environ.get('PYTEST_CURRENT_TEST', 'no test')}: {'; '.join(frames[-6:]) or 'no repository frame'}"
    )


def _real_home_tripwire(event: str, args: tuple) -> None:
    """Refuse any write under the developer's real Avibe home, from any thread.

    An audit hook rather than a fixture, so it holds between tests, during
    collection and in threads that outlive the test that started them -- the
    window per-test isolation cannot reach. Reads stay allowed, including
    ``uses_real_paths`` tests and ``immutable=1`` SQLite URIs. Child processes
    are outside it: each pytest child loads
    its own copy of this file, and other children inherit the test's home. The
    one write it cannot place is ``os.open`` relative to a ``dir_fd``, whose
    audit event omits the descriptor; creating that directory chain still trips.
    """

    if event not in _TRIPWIRE_EVENTS or getattr(_tripwire_busy, "active", False):
        return
    # Reading source for the description opens files, which re-enters this hook.
    _tripwire_busy.active = True
    try:
        try:
            written = _real_state_writes(event, args)
        except (TypeError, ValueError, OSError):
            return  # not a path this hook can name, such as a cwd that no longer exists
        if not written:
            return
        message = _describe_guard_refusal(event, written)
        _real_home_writes.append(message)
        _fail_running_session()
    finally:
        _tripwire_busy.active = False
    # A BaseException, so a product `except Exception` around the write cannot
    # swallow it; the session-end check covers anything broader.
    pytest.fail(f"refused a write under the real Avibe home: {message}")


sys.addaudithook(_real_home_tripwire)
# Installed here, before any product module is imported, for the same reasons.
sys.addaudithook(network_guard.audit)
_credential_guard.install(_describe_guard_refusal)


_REPORTED_WRITES = pytest.StashKey[int]()
_REPORTED_NETWORK_REFUSALS = pytest.StashKey[int]()
_REPORTED_CREDENTIAL_REFUSALS = pytest.StashKey[int]()
_running_session: pytest.Session | None = None


def _fail_running_session() -> None:
    # pytest overwrites the status once the tests have run, so
    # `pytest_unconfigure` marks it again; a refusal after that point is
    # marked here, until pytest returns.
    session = _running_session
    if session is not None and session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_sessionstart(session: pytest.Session) -> None:
    global _running_session
    _running_session = session


def pytest_terminal_summary(terminalreporter) -> None:
    if _reaped_processes:
        terminalreporter.section("processes still running when their test ended were killed", yellow=True)
        for line in _reaped_processes:
            terminalreporter.line(line, yellow=True)
    written = list(_real_home_writes)
    terminalreporter.config.stash[_REPORTED_WRITES] = len(written)
    if written:
        terminalreporter.section("writes under the real Avibe home were refused", red=True)
        for message in written:
            terminalreporter.line(message, red=True)
    refused = list(network_guard.refused_outside_tests)
    terminalreporter.config.stash[_REPORTED_NETWORK_REFUSALS] = len(refused)
    if refused:
        terminalreporter.section("network access past loopback was refused outside any test", red=True)
        for message in refused:
            terminalreporter.line(message, red=True)
    terminalreporter.config.stash[_REPORTED_CREDENTIAL_REFUSALS] = len(_credential_guard.refusals)
    if _credential_guard.refusals:
        terminalreporter.section("access to ambient credentials was refused", red=True)
        for message in _credential_guard.refusals:
            terminalreporter.line(message, red=True)
    helpers = sys.modules.get("tests.fixtures.device_test_helpers")
    if helpers is not None:
        helpers.emit_recorded_timings(terminalreporter.write_line)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    # The session home and the tripwire stay in place until the process exits:
    # daemon threads can outlive this hook, and restoring the real values here
    # would hand them the real home again. Only a write during interpreter
    # shutdown, after pytest has returned its status, is refused without failing.
    if _process_warden is not None:
        _process_warden.close()
    _remove_session_home()
    for message in _real_home_writes[config.stash.get(_REPORTED_WRITES, 0) :]:
        sys.stderr.write(f"refused a write under the real Avibe home: {message}\n")
    for message in network_guard.refused_outside_tests[config.stash.get(_REPORTED_NETWORK_REFUSALS, 0) :]:
        sys.stderr.write(f"refused network access past loopback outside any test: {message}\n")
    for message in _credential_guard.refusals[config.stash.get(_REPORTED_CREDENTIAL_REFUSALS, 0) :]:
        sys.stderr.write(f"refused access to ambient credentials: {message}\n")
    if _real_home_writes or network_guard.refused_outside_tests or _credential_guard.refusals:
        _fail_running_session()


@pytest.fixture
def hold_migration_lock_elsewhere():
    """Hold a migration lock path from a thread that is genuinely not the caller.

    Taking it in the calling thread is not a stand-in for a competing holder and
    never was, it only used to look like one: `MigrationFileLock` is re-entrant
    per path and thread, so code under test running in that same thread takes the
    lock again and proceeds. A test written that way asserts nothing about
    exclusion and keeps passing after the exclusion is gone.
    """

    import threading

    from storage.lock import MigrationFileLock

    @contextmanager
    def _holder(lock_path: Path):
        acquired = threading.Event()
        release = threading.Event()
        failures: list[BaseException] = []

        def hold() -> None:
            try:
                with MigrationFileLock(lock_path, timeout_seconds=None):
                    acquired.set()
                    release.wait(30)
            except BaseException as exc:  # surfaced to the test, never swallowed
                failures.append(exc)
                acquired.set()

        holder = threading.Thread(target=hold, name="migration-lock-holder", daemon=True)
        holder.start()
        assert acquired.wait(30), f"lock holder never started for {lock_path}"
        assert not failures, failures[0]
        try:
            yield
        finally:
            release.set()
            holder.join(30)
        assert not failures, failures[0]

    return _holder


@pytest.fixture(autouse=True)
def _no_real_launch_agent(monkeypatch):
    """Keep `vibe autostart` and its login entry away from the developer's launchd.

    The LaunchAgent file lands in the isolated home, but ``launchctl`` acts on the
    developer's real desktop session: loading the agent there runs its login
    entry, which starts or restarts the Avibe the developer is working in. A test
    that reaches ``launchctl`` through ``vibe.login_autostart`` fails here unless
    it replaced the runner with a fake of its own.
    """

    def refuse(command, timeout):
        raise AssertionError(f"a test reached the real launchctl: {list(command)}")

    def stub(login_autostart) -> None:
        monkeypatch.setattr(login_autostart, "run_bounded_command", refuse)

    with _stubbed_for_this_test("vibe.login_autostart", stub):
        yield


@pytest.fixture(autouse=True)
def _reset_oauth_runtime_state():
    """Reset module-level in-memory OAuth caches between tests.

    The handshake store, diagnostic-log throttles, and the unauthenticated /auth
    rate limiter live in process memory (not under the isolated Avibe home),
    so without this they would leak across tests sharing a pytest process — e.g. the
    rate limiter accumulating across files and spuriously 429-ing an unrelated test.
    """
    def _reset() -> None:
        remote_access = sys.modules.get("vibe.remote_access")
        if remote_access is not None:
            remote_access._clear_active_hostnames_cache()
            remote_access._oauth_handshakes.clear()
        ui_server = sys.modules.get("vibe.ui_server")
        if ui_server is not None:
            ui_server._oauth_diag_log_state.clear()
            ui_server._auth_ratelimit.clear()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _reset_show_runtime_manager():
    """Stop and clear any global Show Runtime manager spawned during a test.

    The Show Runtime manager is a process-global singleton. Serving-path tests
    that do not install a fake manager cause ``get_show_runtime_manager()`` to
    lazily create the real manager, which spawns a Node ``cli.js`` + ``esbuild``
    subprocess tree whenever a runtime is installed on the machine. Without an
    explicit teardown the reference can be overwritten by a later test's
    ``set_show_runtime_manager_for_tests`` swap; the ``atexit`` cleanup at pytest
    exit then no longer sees it, and the Node/esbuild tree leaks for the lifetime
    of the machine. Reset after every test so no real subprocess can outlive it.
    """
    yield
    # A module that was never imported never created a manager.
    show_runtime = sys.modules.get("core.show_runtime")
    if show_runtime is None:
        return
    try:
        show_runtime.set_show_runtime_manager_for_tests(None)
    except Exception:
        pass


def _async_items_missing_plugin(items) -> list:
    """Return the selected items pytest will try, and fail, to run as coroutines.

    Three kinds of coroutine item are deliberately excluded because pytest
    handles them without the plugin:

    * ``unittest.TestCase`` methods -- ``IsolatedAsyncioTestCase`` brings its own
      event loop, and 1087 of this suite's async items are of this kind;
    * ``anyio``-marked coroutines -- anyio is a runtime dependency, so its plugin
      is present wherever the package installs;
    * items already marked ``skip`` -- pytest reports the skip without ever
      awaiting them (``tests/e2e/conftest.py`` skips ``e2e_model_hub`` items
      unless they are explicitly selected).

    ``skipif`` is not evaluated here: deciding it needs pytest's private
    evaluation helpers, and over-counting 15 items costs one inaccurate number
    in an advisory message rather than a broken run.
    """
    offenders = []
    for item in items:
        if item.get_closest_marker("anyio") is not None:
            continue
        if item.get_closest_marker("skip") is not None:
            continue
        cls = getattr(item, "cls", None)
        if isinstance(cls, type) and issubclass(cls, unittest.TestCase):
            continue
        try:
            func = item.obj
        except Exception:
            # Exotic collectors (doctests, custom items) have no test function.
            continue
        if inspect.iscoroutinefunction(func):
            offenders.append(item)
    return offenders


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Say once, up front, that a missing pytest-asyncio explains the failures.

    ``asyncio_mode = "auto"`` only takes effect when the plugin is installed.
    Without it each native ``async def`` test fails on its own with "async def
    functions are not natively supported", while the mode setting is reported
    merely as an unknown-config warning. That names the tests instead of the one
    missing dev dependency, so a suite run in an environment that never
    installed the dev group reads as a broad product regression -- measured as
    10 failures across 2 files in a container whose runtime venv installs only
    the wheel.

    This reports and lets the run proceed; it deliberately does not abort.
    Aborting requires being right about every item, and the cost of being wrong
    is asymmetric: a wrong abort breaks a legitimate run, while a wrong count
    costs one inaccurate line. An earlier revision of this guard aborted, and
    broke the packaged-test and publish jobs before running a single test. The
    value here was always diagnosis, never saving time, and a message buys that
    without being able to break anything.

    ``trylast`` matters: pytest's own ``-k`` / ``-m`` deselection runs in this
    same hook, so an earlier-running implementation would count items the user
    already filtered out.

    The notice goes to the terminal reporter rather than ``warnings.warn`` for
    the same reason. A warning is not inert: under ``-W error`` (or
    ``filterwarnings = error``) it is promoted to an exception, and an exception
    raised from a collection hook ends the run as an INTERNALERROR before any
    test executes. Advisory has to mean advisory in every environment, not just
    the ones this repository's CI happens to configure.
    """
    if config.pluginmanager.hasplugin("asyncio"):
        return
    offenders = _async_items_missing_plugin(items)
    if not offenders:
        return
    message = (
        f"pytest-asyncio is not installed, so asyncio_mode=\"auto\" is inactive. "
        f"{len(offenders)} selected tests are native 'async def' tests and will "
        'fail as "async def functions are not natively supported" -- that is the '
        "missing dev dependency, not a product regression. Install it with "
        "`uv sync --group dev`."
    )
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"\n{message}", yellow=True, bold=True)
    else:
        # No terminal reporter -- ``-p no:terminal``, or pytest driven as a
        # library. stderr still reaches the operator and, unlike
        # ``warnings.warn``, cannot be promoted to an exception.
        print(f"\n{message}", file=sys.stderr)
