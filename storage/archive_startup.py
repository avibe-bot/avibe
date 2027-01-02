"""One off-loop startup check. Never replace the registry or make a new archive."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from config import paths
from storage import archive_backup, archive_writes, backups, daily_backup, session_archive as archive
from storage.archive_rows import registry
from storage.lock import MigrationFileLock, MigrationLockTimeout

logger = logging.getLogger(__name__)


def _backfill(db):
    # Drive this from explicit favorites, not the message history. A witness
    # cannot confer access and a vanished source is never grounds to unkeep.
    missing = """SELECT 'archive.keep:'||k.message_id,json_quote(m.session_id),CURRENT_TIMESTAMP
        FROM main.message_keeps k CROSS JOIN main.messages m ON m.id=k.message_id
        WHERE NOT EXISTS (SELECT 1 FROM main.state_meta WHERE key='archive.keep:'||k.message_id)"""
    if db.execute(missing + ' LIMIT 1').fetchone():
        with db:
            db.execute('INSERT OR IGNORE INTO main.state_meta(key,value_json,updated_at) ' + missing)


def _image(path):
    if any(os.path.lexists(str(path) + s) for s in ('-journal', '-wal', '-shm')):
        raise archive.ArchiveUnavailable()
    if not os.path.lexists(path):
        return None
    info = backups._plain_file(path)
    archive._require(info is not None and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _promote(db, path, original, staged, live):
    # Only the final comparison and publication need a registry reservation.
    # Retirements are allowed throughout both verification passes and the copy.
    db.execute('BEGIN IMMEDIATE')
    try:
        archive._require(archive.pointers(db) == live and _image(path) == original)
        saved = None
        if original:
            # Never hard-link a live SQLite file. A crash between preservation
            # and publication must leave an ordinary missing-sibling repair,
            # not a multiply-linked inode that the next startup must reject.
            saved = path.with_name(f'{path.name}.corrupt.{time.time_ns()}')
            archive._require(not os.path.lexists(saved))
            os.rename(path, saved)
        try:
            backups._fsync_directory(path.parent)
            os.replace(staged, path)
        except BaseException:
            if saved and not os.path.lexists(path):
                os.rename(saved, path)
                backups._fsync_directory(path.parent)
            raise
        backups._fsync_directory(path.parent)
    finally:
        db.rollback()


@dataclass
class RepairWait:
    """Only definitive misses survive between ticks, never between starts."""
    fingerprint: tuple | None = None
    needed: int | None = None


def _daily_files(directory):
    files = []
    if directory.is_dir():
        for path in directory.iterdir():
            info = path.lstat()
            files.append((path.name, info.st_size, info.st_mtime_ns, info.st_ino))
    return tuple(sorted(files))


def _pending_generations(db, *, purged_only=False):
    """A committed purge may still need its original frames to unindex words."""
    rows = db.execute('''SELECT key, json_extract(value_json,'$.session_id'), json_extract(value_json,'$.generation'),
               json_extract(value_json,'$.bundle_sha256'), json_extract(value_json,'$.purged') FROM main.state_meta
        WHERE key GLOB 'archive.gc:*' AND json_valid(value_json)''')
    return {(sid, gen, digest) for key, sid, gen, digest, purged in rows
            if isinstance(gen, str) and key == 'archive.gc:' + gen and (not purged_only or purged == 1)}


def _prune_staged(staged, live, cancel_event, *, pending):
    # A valid older daily can contain generations since purged or rehydrated.
    # Scrub their bytes on the private copy, not on the backup. No second
    # full-size VACUUM image: secure_delete clears the freed cells in place.
    with closing(sqlite3.connect(staged.as_uri() + '?mode=rw', uri=True)) as cold:
        cold.execute('PRAGMA trusted_schema=OFF')
        if cancel_event is not None:
            cold.set_progress_handler(cancel_event.is_set, 10000)
        # Each SID has one generation, already matched by deep verification.
        # No trigger may suppress a deletion or modify a retained generation.
        archive._require(not cold.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1").fetchone())
        retained = set()
        if pending:
            retained = pending.intersection(cold.execute(
                'SELECT session_id,generation,bundle_sha256 FROM archived_sessions'))
        ids = json.dumps(sorted(set(live) | {sid for sid, _, _ in retained}))
        cold.execute('PRAGMA secure_delete=ON')
        # The unpublished staging copy can be discarded on any interruption.
        cold.execute('PRAGMA journal_mode=OFF')
        with cold:
            for table in ('archived_key_loc', 'archived_message_loc', 'archived_chunks', 'archived_sessions'):
                cold.execute(f'DELETE FROM {table} WHERE session_id NOT IN (SELECT value FROM json_each(?))', (ids,))
        changed = cold.total_changes
    if changed:
        backups._fsync_file(staged)
        archive.verify_pointers(live, staged, deep=True, cancel_event=cancel_event)
    return retained


def _repair(db, path, directory, live, cancel_event, wait):
    archive_backup._recover_journal(path)
    original = _image(path)
    fingerprint = (original, _daily_files(directory), live)
    if wait.fingerprint == fingerprint:
        if wait.needed is None or shutil.disk_usage(path.parent).free < wait.needed:
            return False
    wait.fingerprint = wait.needed = None
    try:
        archive.verify_pointers(live, path, deep=True, cancel_event=cancel_event)
        return True
    except archive.ArchiveUnavailable as exc:
        if not exc.damaged:
            return False

    transient = False
    for _, _, hot in reversed(daily_backup._copies(directory)):
        if cancel_event and cancel_event.is_set():
            return False
        candidate = hot.with_suffix('.archive.sqlite')
        try:
            if not daily_backup._complete(hot) or not _image(candidate):
                continue
            expected = daily_backup._receipt(hot).get('archive_generations')
            if not expected or archive.verify_pointers(live, candidate, deep=True, cancel_event=cancel_event) != expected:
                continue
        except archive.ArchiveUnavailable as exc:
            transient |= not exc.damaged
            continue
        except OSError:
            transient = True
            continue
        needed = candidate.stat().st_size + daily_backup.MIN_FREE_BYTES
        if shutil.disk_usage(path.parent).free < needed:
            wait.needed = min(wait.needed or needed, needed)
            continue
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.archive-', delete=False) as out:
            staged = Path(out.name)
        try:
            with candidate.open('rb') as source, staged.open('wb') as out:
                while block := source.read(1024 * 1024):
                    if cancel_event and cancel_event.is_set():
                        return False
                    out.write(block)
            backups._fsync_file(staged)
            archive._require(archive.verify_pointers(live, staged, deep=True, cancel_event=cancel_event) == expected)
            _prune_staged(staged, live, cancel_event, pending=_pending_generations(db))
            _promote(db, path, original, staged, live)
            logger.info('Restored archive.sqlite from %s for all %d archived sessions', candidate.name, len(live))
            return True
        finally:
            staged.unlink(missing_ok=True)
    if not transient:
        wait.fingerprint = fingerprint
    return False


def _pending(db):
    return db.execute("SELECT 1 FROM main.state_meta WHERE key GLOB 'archive.gc:*' LIMIT 1").fetchone()


def _drain(db, cancel_event):
    after = 'archive.gc:'
    while after and _pending(db):
        if cancel_event and cancel_event.is_set():
            return
        after = archive_writes.collect(db, after=after)


def drain(engine, cancel_event=None) -> None:
    """Retry post-commit deferrals without repeating the deep startup check."""
    with engine.connect() as conn:
        db = conn.connection.driver_connection
        if _pending(db):
            lock = archive.pair_lock(registry(db))
            lock.timeout_seconds = 0
            try:
                with lock:
                    _drain(db, cancel_event)
            except MigrationLockTimeout:
                pass


def maintain(engine, cancel_event=None, *, wait: RepairWait | None = None) -> bool:
    """False defers maintenance. Missing history remains a per-room error."""
    try:
        with engine.connect() as conn:
            db = conn.connection.driver_connection
            _backfill(db)
            if not archive.pointers(db) and not _pending(db):
                return True
            hot = registry(db)
            directory = (daily_backup.daily_backup_dir() if hot.resolve() == paths.get_sqlite_state_path().resolve()
                         else hot.parent / 'backups' / 'daily')
            daily = nullcontext()
            if backups._plain_directory(directory.parent) and backups._plain_directory(directory):
                daily = MigrationFileLock(directory.with_name('.daily.lock'), timeout_seconds=0)
            elif os.path.lexists(directory):
                return False
            lock = archive.pair_lock(hot)
            lock.timeout_seconds = 0
            with daily, lock:
                live = archive.pointers(db)
                if live and not _repair(db, archive.archive_path(hot), directory, live, cancel_event, wait or RepairWait()):
                    return False
                _drain(db, cancel_event)
                return True
    except (MigrationLockTimeout, OSError, sqlite3.Error):
        return False
