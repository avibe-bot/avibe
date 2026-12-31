"""One copy of the database a day, made while Avibe runs, and one right before the program changes.

A program layer (docs/plans/program-layer.md) is installed only over a day's
copy. The copy is a clone of the file system: it takes no time and, at first,
no space, and the live database keeps working. Where the file system cannot
clone there is no copy, and so no layer; an ordinary app update is unaffected.

`restore_sqlite_backup` and the migration backups are separate: nothing here
restores anything, and pruning those does not touch these.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from config import paths
from storage.backups import _clone_file
from storage.lock import MigrationFileLock

logger = logging.getLogger(__name__)

KEEP_DAYS = 7
_LOCK_SECONDS = 60.0
#: Clones of the last program changes, beside the daily ones.
KEEP_CHANGES = 2
#: A clone shares its blocks until the live file changes them, so a week of
#: clones grows by what a week rewrites. Below this the oldest go first.
KEEP_FREE_BYTES = 20 * 1024 * 1024 * 1024
_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:-(\d{6})-before-[0-9a-z-]+)?\.sqlite")


class DailyBackupError(RuntimeError):
    """No copy could be made; the message says why."""


def daily_backup_dir() -> Path:
    return paths.get_state_backups_dir() / "daily"


def _copies(directory: Path) -> list[tuple[str, bool, Path]]:
    found = []
    for path in directory.iterdir() if directory.is_dir() else ():
        match = _NAME_RE.fullmatch(path.name)
        if match and not path.is_symlink():
            found.append((path.name, match[2] is None, path))
    return sorted(found)


def has_copy_of(day: date) -> bool:
    return (daily_backup_dir() / f"{day.isoformat()}.sqlite").is_file()


def clone_live_database(source: Path, target: Path) -> None:
    """Clone a database other connections are using, as of one committed moment.

    The write transaction keeps every other writer out, so the WAL can only be
    copied back into the database meanwhile, never reset. The database is cloned
    first and its WAL second: whatever a checkpoint moved in between is in both.
    Opening the clone replays its WAL, as after a crash.
    """
    partial = target.with_name(f".{target.name}.partial")
    sidecars = [(Path(f"{source}-wal"), Path(f"{partial}-wal"))]
    for path in (partial, *(copy for _, copy in sidecars), Path(f"{partial}-shm")):
        path.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=rw", uri=True, timeout=10, isolation_level=None)) as live:
            live.execute("BEGIN IMMEDIATE")
            try:
                _clone_file(source, partial)
                for wal, copy in sidecars:
                    if wal.exists():
                        _clone_file(wal, copy)
            finally:
                live.execute("ROLLBACK")
        with closing(sqlite3.connect(partial)) as copy:
            copy.execute("PRAGMA journal_mode = DELETE")
            copy.execute("SELECT version_num FROM alembic_version").fetchone()
        partial.replace(target)
    except (OSError, sqlite3.Error) as exc:
        raise DailyBackupError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        for path in (partial, Path(f"{partial}-wal"), Path(f"{partial}-shm"), Path(f"{partial}-journal")):
            path.unlink(missing_ok=True)


def make_copy(*, before: str | None = None, now: datetime | None = None, source: Path | None = None) -> Path:
    """Make today's copy, or one more named after the program about to start. Then drop what is no longer kept."""

    now = now or datetime.now()
    directory = daily_backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = now.date().isoformat() + (f"-{now:%H%M%S}-before-{before}" if before else "")
    target = directory / f"{name}.sqlite"
    if sys.platform == "win32":
        raise DailyBackupError("this file system cannot clone")
    # The service's daily copy and a change of program can want the same one at the same moment.
    with MigrationFileLock(directory.with_name(".daily.lock"), timeout_seconds=_LOCK_SECONDS):
        if not target.exists():
            clone_live_database(source or paths.get_sqlite_state_path(), target)
        prune(protect=target)
    return target


def prune(*, protect: Path | None = None) -> None:
    copies = _copies(daily_backup_dir())
    daily = [path for _, is_daily, path in copies if is_daily]
    changes = [path for _, is_daily, path in copies if not is_daily]
    drop = [*daily[:-KEEP_DAYS], *changes[:-KEEP_CHANGES]]
    kept = [path for _, _, path in copies if path not in drop]
    for path in drop:
        if path != protect:
            path.unlink(missing_ok=True)
    while len(kept) > 1 and shutil.disk_usage(kept[0].parent).free < KEEP_FREE_BYTES:
        oldest = kept.pop(0)
        if oldest != protect:
            logger.warning("Dropping the database copy %s: the disk is nearly full", oldest.name)
            oldest.unlink(missing_ok=True)
