"""One copy of the database a day, made while Avibe runs, and one right before the program changes.

A program layer (docs/plans/program-layer.md) is installed only over a day's
copy. The copy is a clone of the file system, beside the database: 27 GB take
under a second and, at first, no space, and the live database keeps working. It
is a way back from a bad program, not from a broken disk. Where the file system
cannot clone there is no copy, and so no layer; an ordinary app update is
unaffected.

Each copy is a pair of files: ``<name>.sqlite`` and (when present) its sibling
``<name>.sqlite-wal`` cloned in the same write lock without replaying WAL into
the main file. To recover a copy by hand, copy BOTH files together into the
target directory and run ``PRAGMA integrity_check`` after opening; copying only
the main ``.sqlite`` file without its ``-wal`` can be corrupt, not merely older,
because a half-checkpointed page needs its WAL.

`restore_sqlite_backup` and the migration backups are separate: nothing here
restores anything, and pruning those does not touch these.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from config import paths
from storage import archive_backup, session_archive
from storage.backups import (
    BackupCopySpaceUnavailableError, _clone_file, _fsync_directory, _fsync_file, _read_manifest,
    _reserve_archive_pair, _write_backup_metadata,
)
from storage.gentle_unlink import DELETING_PREFIX, retire_for_deletion, sweep_deleting_files
from storage.lock import MigrationFileLock
from storage.migration_space import MigrationSpaceCheckError
from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding

logger = logging.getLogger(__name__)

KEEP_DAYS = 2
_LOCK_SECONDS = 60.0
#: Clones of the last program changes, beside the daily ones.
KEEP_CHANGES = 2
#: A clone keeps every block the live file changes since: about 3.5 GB a day on
#: a database of 27 GB, and all of it when the database is rewritten whole.
#: Below this much free space the oldest go first, down to the newest.
KEEP_FREE_BYTES = 20 * 1024 * 1024 * 1024
#: Below this not even the newest is kept and none is made: the disk is worth more to the live database.
MIN_FREE_BYTES = 10 * 1024 * 1024 * 1024
_NOT_BACKED_UP = "com.apple.metadata:com_apple_backup_excludeItem"
_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:-(\d{6})-before-[0-9a-z-]+)?\.sqlite")


class DailyBackupError(RuntimeError):
    """No copy could be made; the message says why."""


def daily_backup_dir() -> Path:
    return paths.get_state_backups_dir() / "daily"


def _keep_out_of_time_machine(directory: Path) -> None:
    """Mark the directory as macOS marks one a person excludes.

    A clone takes no space here, but to a backup it is a new file of the
    database's whole size, once a day and at every change of program. The live
    database is backed up as before.
    """

    if sys.platform != "darwin":
        return
    import ctypes
    import plistlib

    value = plistlib.dumps("com.apple.backupd", fmt=plistlib.FMT_BINARY)
    setxattr = ctypes.CDLL(None, use_errno=True).setxattr
    setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    if setxattr(os.fsencode(directory), _NOT_BACKED_UP.encode(), value, len(value), 0, 0) != 0:
        logger.warning("Time Machine may back up the database copies: %s", os.strerror(ctypes.get_errno()))


def _copies(directory: Path) -> list[tuple[tuple[str, str], bool, Path]]:
    """Every copy, oldest first. A day's own copy comes before the changes of that day."""

    found = []
    for path in directory.iterdir() if directory.is_dir() else ():
        match = _NAME_RE.fullmatch(path.name)
        if match and not path.is_symlink():
            found.append(((match[1], match[2] or ""), match[2] is None, path))
    return sorted(found)


def _receipt(target: Path) -> dict:
    value = _read_manifest(target.with_suffix('.archive'), limit=1024) or {}
    if value.get('archive_unavailable') is True:
        return value
    digest = value.get('archive_generations')
    return value if isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest) else {}


def _complete(target: Path) -> bool:
    if not target.is_file() or target.is_symlink():
        return False
    companion = target.with_suffix('.archive.sqlite')
    if not os.path.lexists(target.with_suffix('.archive')):
        return not os.path.lexists(companion)
    note = _receipt(target)
    if note.get('archive_unavailable'):
        return not os.path.lexists(companion)
    return bool(note) and companion.is_file() and not companion.is_symlink()


def has_copy_of(day: date) -> bool:
    return _complete(daily_backup_dir() / f'{day.isoformat()}.sqlite')


def _clone_pair(source: Path, target: Path) -> None:
    # The public hot filename is the commit marker. A failed attempt must
    # never be mistaken for today's copy by the program switch.
    staged = target.with_name(f'.{target.name}.partial')
    staged_wal = Path(f'{staged}-wal')
    staged_shm = Path(f'{staged}-shm')
    target_wal = Path(f'{target}-wal')
    target_shm = Path(f'{target}-shm')
    companion = target.with_suffix('.archive.sqlite')
    note = target.with_suffix('.archive')
    cold = companion.with_name(f'.{companion.name}.partial')
    try:
        binding = RegistryBinding(source)
        with session_archive.pair_lock(binding.path):
            binding.check()
            clone_live_database(binding.path, staged)
            receipt = archive_backup.capture(binding.path, staged, cold, clone=_clone_file, daily=True)
            staged_shm.unlink(missing_ok=True)
            binding.check()
        if os.path.lexists(note) or os.path.lexists(companion):
            raise DailyBackupError('Unidentified daily archive companion')
        if receipt:
            _write_backup_metadata(note, receipt)
            if 'archive_generations' in receipt:
                cold.replace(companion)
        target_shm.unlink(missing_ok=True)
        if staged_wal.exists():
            staged_wal.replace(target_wal)
        else:
            target_wal.unlink(missing_ok=True)
        _fsync_directory(target.parent)
        staged.replace(target)
        _fsync_directory(target.parent)
    except (OSError, sqlite3.Error, IncompatibleDatabaseRevisionError,
            BackupCopySpaceUnavailableError, MigrationSpaceCheckError) as exc:
        raise DailyBackupError(f'{type(exc).__name__}: {exc}') from exc
    finally:
        retire_for_deletion(staged)
        retire_for_deletion(staged_wal)
        staged_shm.unlink(missing_ok=True)
        retire_for_deletion(cold)


def _drop(path: Path, *, immediate: bool = False) -> None:
    """Retire a daily or pre-change backup by renaming to ``.deleting.*`` under the lock.

    Actual chunked truncation runs outside ``.daily.lock`` in :func:`keep_room`
    so ``make_copy(before=...)`` never stalls service restart or holds the lock.
    Pass ``immediate=True`` only when the disk is already below its free-space
    floor and blocks must be freed before continuing.
    """
    retire_for_deletion(path)
    Path(f'{path}-shm').unlink(missing_ok=True)
    retire_for_deletion(Path(f'{path}-wal'))
    if note := _receipt(path):
        if 'archive_generations' in note:
            retire_for_deletion(path.with_suffix('.archive.sqlite'))
        path.with_suffix('.archive').unlink(missing_ok=True)
    _fsync_directory(path.parent)
    if immediate:
        sweep_deleting_files(path.parent)


def clone_live_database(source: Path, target: Path) -> None:
    """Clone a database other connections are using, as of one committed moment.

    A linked database has its WAL beside the file itself, not beside the link.
    The write transaction keeps every other writer out, so the WAL can only be
    copied back into the database meanwhile, never reset. The database is cloned
    first and its WAL second: whatever a checkpoint moved in between is in both.
    Nothing is replayed into the clone and the multi-GB main file is never synced
    whole: only the cloned WAL (if present) is fsynced before publishing, because
    every unsynced main-file page was written since the last WAL reset and lives
    in the WAL too. Opening the staged clone read-only verifies that both files
    open cleanly together without mutating a single block of the clone.
    The binding refuses a database that was exchanged for another one meanwhile.
    """
    staged = target.with_name(f".{target.name}.partial")
    wal = Path(f"{staged}-wal")
    shm = Path(f"{staged}-shm")
    journal = Path(f"{staged}-journal")
    target_wal = Path(f"{target}-wal")
    target_shm = Path(f"{target}-shm")
    for path in (staged, wal, shm, journal):
        retire_for_deletion(path)
    try:
        binding = RegistryBinding(source)
        with closing(binding.open_writer(sqlite3.connect, timeout=10, isolation_level=None)) as live:
            live.execute("BEGIN IMMEDIATE")
            try:
                binding.check()
                _clone_file(binding.path, staged)
                source_wal = Path(f"{binding.path}-wal")
                try:
                    if source_wal.stat().st_size > 0:
                        _clone_file(source_wal, wal)
                except FileNotFoundError:
                    pass
            finally:
                live.execute("ROLLBACK")
        with closing(sqlite3.connect(f"{staged.as_uri()}?mode=ro", uri=True)) as copy:
            copy.execute("SELECT version_num FROM alembic_version").fetchone()
        shm.unlink(missing_ok=True)
        target_shm.unlink(missing_ok=True)
        if wal.exists():
            _fsync_file(wal)
            wal.replace(target_wal)
        else:
            retire_for_deletion(target_wal)
        staged.replace(target)
        _fsync_directory(target.parent)
    except (OSError, sqlite3.Error, IncompatibleDatabaseRevisionError) as exc:
        raise DailyBackupError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        for path in (staged, wal, shm, journal):
            retire_for_deletion(path)


def make_copy(*, before: str | None = None, now: datetime | None = None, source: Path | None = None) -> Path:
    """Make today's copy, or one more named after the program about to start. Then retire what is no longer kept."""

    now = now or datetime.now()
    directory = daily_backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = now.date().isoformat() + (f"-{now:%H%M%S}-before-{before}" if before else "")
    target = directory / f"{name}.sqlite"
    if sys.platform == "win32":
        raise DailyBackupError("this file system cannot clone")
    _keep_out_of_time_machine(directory)
    # The service's daily copy and a change of program can want the same one at the same moment.
    with MigrationFileLock(directory.with_name(".daily.lock"), timeout_seconds=_LOCK_SECONDS):
        for left in directory.glob(".*.partial*"):
            retire_for_deletion(left)  # Fast rename only; keep_room truncates outside the lock.
        for left in directory.glob('.*.archive.*'):
            # mkstemp's private note, not a published archive or a user's unrelated file.
            stem, _, suffix = left.name[1:].rpartition('.archive.')
            if (_NAME_RE.fullmatch(stem + '.sqlite') and re.fullmatch(r'[A-Za-z0-9_]+', suffix)
                    and not left.is_symlink() and left.is_file()):
                left.unlink(missing_ok=True)
        for note in directory.glob('*.archive'):
            hot = note.with_suffix('.sqlite')
            if _NAME_RE.fullmatch(hot.name) and not os.path.lexists(hot) and _receipt(hot):
                _drop(hot, immediate=False)  # Interrupted before the hot filename was published, or during pruning.
        # Retire any orphaned *-wal / *-shm whose published *.sqlite is gone (e.g. crash mid-publish).
        for sidecar in (*directory.glob("*.sqlite-wal"), *directory.glob("*.sqlite-shm")):
            parent_db = sidecar.with_name(sidecar.name.rsplit("-", 1)[0])
            if _NAME_RE.fullmatch(parent_db.name) and not os.path.lexists(parent_db):
                retire_for_deletion(sidecar)
        if not os.path.lexists(target):
            # Never drop an existing copy or sweep synchronously before the new copy
            # is verified and published, unless disk space is already below the hard floor.
            if not has_room():
                sweep_deleting_files(directory)
            if not has_room():
                prune(immediate=True)
            if not has_room():
                raise DailyBackupError(f"less than {MIN_FREE_BYTES >> 30} GB of the disk are free")
            _clone_pair(source or paths.get_sqlite_state_path(), target)
        elif not _complete(target):
            raise DailyBackupError('Incomplete daily archive pair')
        prune(protect=target, immediate=False)
    return target


def has_room() -> bool:
    """Whether a copy may be made now, and so whether the program may change."""

    return shutil.disk_usage(paths.get_state_backups_dir().parent).free >= MIN_FREE_BYTES


def keep_room() -> None:
    """Give space back before the disk is full and finish deferred deletions outside ``.daily.lock``."""

    directory = daily_backup_dir()
    if not directory.is_dir():
        return
    # Always finish any retired `.deleting.*` files OUTSIDE `.daily.lock` so
    # `make_copy(before=...)` never blocks on background chunked truncation.
    sweep_deleting_files(directory)
    if shutil.disk_usage(directory).free >= KEEP_FREE_BYTES:
        return
    while shutil.disk_usage(directory).free < KEEP_FREE_BYTES:
        with MigrationFileLock(directory.with_name(".daily.lock"), timeout_seconds=_LOCK_SECONDS):
            retired = prune(immediate=False)
        swept = sweep_deleting_files(directory)
        if not retired and not swept:
            break


def prune(*, protect: Path | None = None, immediate: bool = False) -> int:
    """Retire copies outside the retention or free-space bounds. Returns count retired."""
    directory = daily_backup_dir()
    copies = _copies(directory)
    # Daily and pre-change copies share a single history. Set aside its last
    # complete pair before either quota and before the low-space loop.
    if copies:
        latest = protect or copies[-1][2]
        degraded = _receipt(latest).get('archive_unavailable') is True
        for item in reversed(copies):
            path = item[2]
            if 'archive_generations' in _receipt(path) and _complete(path):
                try:
                    if _reserve_archive_pair(path.with_suffix('.archive'), degraded=degraded):
                        copies.remove(item)
                except OSError:
                    logger.warning('Deferring daily pruning: cannot confirm archive retention', exc_info=True)
                    return 0
                break
    daily = [path for _, is_daily, path in copies if is_daily]
    changes = [path for _, is_daily, path in copies if not is_daily]
    drop = [*daily[:-KEEP_DAYS], *changes[:-KEEP_CHANGES]]
    kept = [path for _, _, path in copies if path not in drop]
    retired = 0
    for path in drop:
        if path != protect:
            _drop(path, immediate=immediate)
            retired += 1
    if retired and not immediate:
        # Let keep_room() sweep quota evictions and reclaim their blocks before
        # judging whether free space is still low enough to evict a kept copy.
        return retired
    while kept and shutil.disk_usage(kept[0].parent).free < (KEEP_FREE_BYTES if len(kept) > 1 else MIN_FREE_BYTES):
        oldest = kept.pop(0)
        if oldest != protect:
            logger.warning("Dropping the database copy %s: the disk is nearly full", oldest.name)
            _drop(oldest, immediate=immediate)
            retired += 1
            if not immediate:
                # Let caller drop the lock and sweep the retired file before re-checking disk_usage.
                break
    return retired
