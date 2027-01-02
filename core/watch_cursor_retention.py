"""Bounded, fail-closed retention for stale files under ``<state>/watch-cursors``.

Background watch scripts (such as ``skills/background-watch-hook/scripts/wait_pr.py``)
store durable cursor JSON files plus companion ``.lock``, ``.http-cache.json(.gz)``,
and atomic ``.<target>.<rand>.tmp`` scratch files in ``<state>/watch-cursors``. When
a Watch is deleted (``run_definitions.deleted_at IS NOT NULL``), those cursor and
sidecar files are otherwise left behind indefinitely.

This module prunes only recognized watch-cursor families that:
- are regular files strictly contained inside the canonical ``watch-cursors`` dir
  (never following symlinks, never touching subdirectories or manual backups);
- are not referenced by any non-deleted ``run_definitions`` row (enabled, paused,
  or retired-but-resumable Watches and Tasks);
- have had no member modified within ``max_age_seconds`` (default 24 hours, which
  protects freshly seeded cursor files before ``vibe watch add`` registers them);
- have no ``.lock`` member currently held by a live process (non-blocking ``flock``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence, Set as AbstractSet
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Optional

from sqlalchemy import text

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl.flock
    fcntl = None  # type: ignore[assignment]

WATCH_CURSOR_RETENTION_S = 24 * 3600
DEFAULT_WATCH_CURSOR_PRUNE_BATCH = 512
DEFAULT_WATCH_CURSOR_PRUNE_TIME_S = 5.0

_COMPANION_SUFFIXES = (".lock", ".http-cache.json.gz", ".http-cache.json")
_TOKEN_RE = re.compile(r'[^\s/\\"\'=:;()\[\]{},`<>|]+?\.json(?:\.(?:lock|http-cache\.json(?:\.gz)?))?')

_REFERENCED_DEFINITIONS_SQL = text(
    """
    SELECT command_json, shell_command, prompt, message, metadata_json
    FROM run_definitions
    WHERE deleted_at IS NULL
      AND (
        instr(coalesce(command_json, ''), '.json') > 0
        OR instr(coalesce(shell_command, ''), '.json') > 0
        OR instr(coalesce(prompt, ''), '.json') > 0
        OR instr(coalesce(message, ''), '.json') > 0
        OR instr(coalesce(metadata_json, ''), '.json') > 0
      )
    """
)


@dataclass(frozen=True)
class WatchCursorPruneStats:
    scanned: int = 0
    deleted: int = 0
    bytes_reclaimed: int = 0
    skipped_referenced: int = 0
    skipped_recent: int = 0
    skipped_locked: int = 0
    skipped_invalid: int = 0
    has_more: bool = False


def cursor_family_base(name: str) -> Optional[str]:
    """Return the canonical ``<base>.json`` family name for a watch-cursor artifact, or None."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    candidate = name
    if candidate.startswith(".") and candidate.endswith(".tmp"):
        # mkstemp scratch file: .<target_name>.<random>.tmp
        inner = candidate[1:-4]
        if "." not in inner:
            return None
        candidate = inner.rsplit(".", 1)[0]
    while True:
        for suffix in _COMPANION_SUFFIXES:
            if candidate.endswith(suffix):
                candidate = candidate[: -len(suffix)]
                break
        else:
            break
    if candidate.endswith(".json") and len(candidate) > len(".json") and not candidate.startswith("."):
        return candidate
    return None


def _basename_cross_platform(raw_path: str) -> str:
    stripped = raw_path.strip().strip("\"'")
    if not stripped:
        return ""
    # Split on both POSIX and Windows separators regardless of host OS.
    return stripped.replace("\\", "/").rsplit("/", 1)[-1]


def _extract_names_from_text(value: str, out: set[str]) -> None:
    if ".json" not in value:
        return
    for token in _TOKEN_RE.findall(value):
        out.add(token)
        base = cursor_family_base(token)
        if base is not None:
            out.add(base)


def extract_referenced_cursor_names(rows: Iterable[Sequence[Optional[str]]]) -> frozenset[str]:
    """Extract cursor basenames referenced by non-deleted ``run_definitions`` rows."""
    names: set[str] = set()
    for row in rows:
        if not row:
            continue
        command_json = row[0] if len(row) > 0 else None
        if isinstance(command_json, str) and ".json" in command_json:
            try:
                argv = json.loads(command_json)
            except (ValueError, TypeError):
                argv = None
            if isinstance(argv, list):
                for arg in argv:
                    if not isinstance(arg, str) or ".json" not in arg:
                        continue
                    # Support filenames with spaces passed as direct argv elements.
                    direct = _basename_cross_platform(arg)
                    if direct:
                        base = cursor_family_base(direct)
                        if base is not None:
                            names.add(direct)
                            names.add(base)
                    _extract_names_from_text(arg, names)
            else:
                _extract_names_from_text(command_json, names)
        for field in row[1:]:
            if isinstance(field, str) and ".json" in field:
                _extract_names_from_text(field, names)
    return frozenset(names)


def collect_referenced_watch_cursors(conn: Any) -> frozenset[str]:
    """Query non-deleted ``run_definitions`` rows and return all referenced cursor names."""
    rows = conn.execute(_REFERENCED_DEFINITIONS_SQL).fetchall()
    return extract_referenced_cursor_names(rows)


def _try_acquire_lock_fds(lock_members: Sequence[tuple[str, str, os.stat_result]]) -> Optional[list[int]]:
    """Acquire non-blocking exclusive POSIX ``flock`` on exact lock inodes, or return None."""
    if fcntl is None or not lock_members:
        return []
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fds: list[int] = []
    try:
        for _name, path, expected in lock_members:
            fd = os.open(path, flags)
            fds.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd_info = os.fstat(fd)
            if not stat.S_ISREG(fd_info.st_mode) or fd_info.st_dev != expected.st_dev or fd_info.st_ino != expected.st_ino:
                _release_lock_fds(fds)
                return None
        return fds
    except FileNotFoundError:
        _release_lock_fds(fds)
        return None
    except OSError:
        _release_lock_fds(fds)
        return None


def _release_lock_fds(fds: Sequence[int]) -> None:
    for fd in fds:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _entry_is_stale_regular_file(path: str, canonical_root: str, expected_dev: int, expected_ino: int, cutoff: float) -> Optional[int]:
    """Re-verify containment, identity, and age immediately before unlink; return size or None."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_dev != expected_dev or info.st_ino != expected_ino:
        return None
    if info.st_mtime > cutoff:
        return None
    resolved = os.path.realpath(path)
    try:
        if os.path.commonpath([canonical_root, resolved]) != canonical_root or resolved == canonical_root:
            return None
    except ValueError:
        return None
    return int(info.st_size)


def prune_watch_cursors(
    cursors_dir: str | os.PathLike[str],
    *,
    referenced_names: AbstractSet[str],
    max_age_seconds: float = WATCH_CURSOR_RETENTION_S,
    max_entries_per_pass: int = DEFAULT_WATCH_CURSOR_PRUNE_BATCH,
    max_time_s: float = DEFAULT_WATCH_CURSOR_PRUNE_TIME_S,
    now: Optional[float] = None,
) -> WatchCursorPruneStats:
    """Safely prune up to ``max_entries_per_pass`` stale watch-cursor files under ``cursors_dir``.

    Requires an explicit ``referenced_names`` set from non-deleted ``run_definitions`` and
    fails closed on invalid inputs, symlinks, active locks, or recent modifications.
    """
    if (
        referenced_names is None
        or not isinstance(referenced_names, AbstractSet)
        or max_entries_per_pass <= 0
        or max_time_s <= 0
        or max_age_seconds < 0
    ):
        return WatchCursorPruneStats()

    raw_root = os.fspath(cursors_dir)
    try:
        root_info = os.lstat(raw_root)
    except OSError:
        return WatchCursorPruneStats()
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return WatchCursorPruneStats()

    canonical_root = os.path.realpath(raw_root)
    now_ts = time.time() if now is None else now
    cutoff = now_ts - max_age_seconds
    deadline = time.monotonic() + max_time_s

    scanned = 0
    skipped_invalid = 0
    families: dict[str, list[tuple[str, str, os.stat_result]]] = {}

    try:
        with os.scandir(canonical_root) as it:
            for entry in it:
                scanned += 1
                entry_path = os.path.join(canonical_root, entry.name)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    skipped_invalid += 1
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    skipped_invalid += 1
                    continue
                base = cursor_family_base(entry.name)
                if base is None:
                    skipped_invalid += 1
                    continue
                resolved = os.path.realpath(entry_path)
                try:
                    if os.path.commonpath([canonical_root, resolved]) != canonical_root or resolved == canonical_root:
                        skipped_invalid += 1
                        continue
                except ValueError:
                    skipped_invalid += 1
                    continue
                families.setdefault(base, []).append((entry.name, entry_path, info))
    except OSError:
        return WatchCursorPruneStats(scanned=scanned, skipped_invalid=skipped_invalid)

    referenced_folded = frozenset(name.casefold() for name in referenced_names if isinstance(name, str))
    skipped_referenced = 0
    skipped_recent = 0
    eligible_families: list[tuple[float, str, list[tuple[str, str, os.stat_result]]]] = []

    for base, members in families.items():
        if base.casefold() in referenced_folded or any(
            name.casefold() in referenced_folded for name, _p, _st in members
        ):
            skipped_referenced += len(members)
            continue
        newest_mtime = max(st.st_mtime for _n, _p, st in members)
        if newest_mtime > cutoff:
            skipped_recent += len(members)
            continue
        eligible_families.append((newest_mtime, base, members))

    # Oldest stale families first so aged cursors never starve.
    eligible_families.sort(key=lambda item: (item[0], item[1]))

    deleted = 0
    bytes_reclaimed = 0
    skipped_locked = 0
    has_more = False

    for index, (_mtime, _base, members) in enumerate(eligible_families):
        if deleted >= max_entries_per_pass or time.monotonic() >= deadline:
            has_more = True
            break

        lock_members = [m for m in members if m[0].endswith(".lock")]
        non_lock_members = [m for m in members if not m[0].endswith(".lock")]
        lock_fds = _try_acquire_lock_fds(lock_members)
        if lock_fds is None:
            skipped_locked += len(members)
            continue

        try:
            # Re-verify every member's age and identity under the family lock before deleting any member.
            verified: list[tuple[str, int]] = []
            family_still_stale = True
            for _name, path, info in (*non_lock_members, *lock_members):
                size = _entry_is_stale_regular_file(path, canonical_root, info.st_dev, info.st_ino, cutoff)
                if size is None:
                    family_still_stale = False
                    break
                verified.append((path, size))

            if not family_still_stale:
                skipped_recent += len(members)
                continue

            # Delete non-lock members first, then unlink lock file(s) last while holding flock.
            for path, size in verified:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY):
                        skipped_locked += 1
                    else:
                        skipped_invalid += 1
                    continue
                deleted += 1
                bytes_reclaimed += size
        finally:
            _release_lock_fds(lock_fds)

        if index + 1 < len(eligible_families) and (deleted >= max_entries_per_pass or time.monotonic() >= deadline):
            has_more = True
            break

    return WatchCursorPruneStats(
        scanned=scanned,
        deleted=deleted,
        bytes_reclaimed=bytes_reclaimed,
        skipped_referenced=skipped_referenced,
        skipped_recent=skipped_recent,
        skipped_locked=skipped_locked,
        skipped_invalid=skipped_invalid,
        has_more=has_more,
    )
