"""Throwaway pytest session home: Darwin TMPDIR selection, marker, and stale cleanup."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import psutil

from tests.fixtures.process_cleanup_api import cleanup as _cleanup_psutil

PREFIX = "avt-"
MARKER = ".avibe-pytest-session.json"
DARWIN_SOCKET_MAX_BYTES = 103
# Longest AF_UNIX path under a home: <home>/.avibe/state/voicebox/control.sock (35 B).
LONGEST_HOME_SOCKET_PARTS = (".avibe", "state", "voicebox", "control.sock")
MKDTEMP_RANDOM_LEN = 8
MIN_AGE_SECONDS = 3600.0
PID_REUSE_MARGIN_SECONDS = 300.0
MAX_REMOVALS = 5


def is_ci() -> bool:
    return any((os.environ.get(k) or "").strip().lower() not in {"", "0", "false"} for k in ("CI", "GITHUB_ACTIONS"))


def darwin_home_fits(home: Path | str) -> bool:
    return len(os.fsencode(os.path.join(os.fspath(home), *LONGEST_HOME_SOCKET_PARTS))) <= DARWIN_SOCKET_MAX_BYTES


def darwin_root_fits(resolved_root: str) -> bool:
    return darwin_home_fits(os.path.join(resolved_root, f"{PREFIX}{'x' * MKDTEMP_RANDOM_LEN}"))


def select_dir() -> str | None:
    if sys.platform != "darwin":
        return None
    if is_ci() or not (raw := os.environ.get("TMPDIR")):
        return "/tmp"
    try:
        resolved = os.path.realpath(raw)
        if stat.S_ISDIR(os.stat(resolved).st_mode) and os.access(resolved, os.W_OK | os.X_OK) and darwin_root_fits(resolved):
            return resolved
    except (OSError, ValueError):
        pass
    return "/tmp"


def create() -> tuple[Path, int]:
    pid, chosen = os.getpid(), select_dir()
    try:
        home = Path(tempfile.mkdtemp(prefix=PREFIX, dir=chosen)).resolve()
        if sys.platform == "darwin" and chosen not in (None, "/tmp") and not darwin_home_fits(home):
            shutil.rmtree(home, ignore_errors=True)
            raise OSError("session home exceeds Darwin socket path limit")
    except OSError:
        if sys.platform != "darwin" or chosen in (None, "/tmp"):
            raise
        home = Path(tempfile.mkdtemp(prefix=PREFIX, dir="/tmp")).resolve()
    try:
        ct = float(_cleanup_psutil.Process(pid).create_time())
        (home / MARKER).write_text(json.dumps({"pid": pid, "create_time": ct}), encoding="utf-8")
    except Exception:
        pass
    atexit.register(remove, home, pid)
    return home, pid


def remove(home: Path, owner_pid: int) -> None:
    if os.getpid() == owner_pid:
        shutil.rmtree(home, ignore_errors=True)


def _live_create_time(pid: int) -> float | None:
    proc = _cleanup_psutil.Process(pid)
    if proc.status() == psutil.STATUS_ZOMBIE:
        raise psutil.ZombieProcess(pid)
    return float(proc.create_time())


def _removable(candidate: Path, uid: int, own: Path | None, now: float, lookup: Callable[[int], float | None]) -> bool:
    try:
        st = os.lstat(candidate)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or candidate.resolve() == own:
            return False
        marker = candidate / MARKER
        mst = os.lstat(marker)
        if not stat.S_ISREG(mst.st_mode) or mst.st_uid != uid:
            return False
        if (now - st.st_mtime) < MIN_AGE_SECONDS or (now - mst.st_mtime) < MIN_AGE_SECONDS:
            return False
        data = json.loads(marker.read_text(encoding="utf-8"))
        owner_pid, marker_ct = int(data["pid"]), float(data["create_time"])
    except Exception:
        return False
    if owner_pid == os.getpid():
        return False
    try:
        live_ct = lookup(owner_pid)
    except psutil.ZombieProcess:
        return False
    except psutil.NoSuchProcess:
        return True
    except Exception:
        return False
    return live_ct is None or (live_ct - marker_ct) >= PID_REUSE_MARGIN_SECONDS


def sweep(
    roots: Sequence[Path] | None = None,
    *,
    current_home: Path | None = None,
    now: float | None = None,
    process_create_time: Callable[[int], float | None] = _live_create_time,
) -> list[Path]:
    if os.name == "nt" or not hasattr(os, "getuid"):
        return []
    removed: list[Path] = []
    try:
        uid, now_ts = os.getuid(), time.time() if now is None else now
        own = current_home.resolve() if current_home is not None else None
        if roots is None:
            roots = [current_home.parent] if current_home is not None else []
            if sys.platform == "darwin":
                roots.append(Path("/tmp").resolve())
        attempted, seen = 0, set()
        for root in roots:
            if attempted >= MAX_REMOVALS or (key := os.path.realpath(root)) in seen:
                continue
            seen.add(key)
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if attempted >= MAX_REMOVALS:
                            break
                        if not entry.name.startswith(PREFIX):
                            continue
                        candidate = Path(entry.path)
                        if not _removable(candidate, uid, own, now_ts, process_create_time):
                            continue
                        attempted += 1
                        try:
                            shutil.rmtree(candidate)
                            removed.append(candidate)
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass
    return removed
