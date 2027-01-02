"""Offline recovery of the cold sibling. Never restore a registry or mobile store."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid

from config import paths
from storage import archive_startup, backups, compatibility, daily_backup, session_archive as archive
from storage.lock import MigrationFileLock, MigrationLockTimeout, migration_lock_path_for
from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding


class ArchiveMaintenanceError(RuntimeError):
    def __init__(self, code: str = 'archive_restore_refused'):
        self.code = code
        super().__init__(code)


def _file(path: Path) -> os.stat_result:
    info = backups._plain_file(path)
    if not info or info.st_nlink != 1:
        raise ArchiveMaintenanceError()
    return info


def _family(path):
    return [p for suffix in ('', '-journal', '-wal', '-shm')
            if os.path.lexists(p := path.with_name(path.name + suffix))]


def _fingerprint(path):
    info = _file(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot(path):
    return {p: _fingerprint(p) for p in _family(path)}


def require_v1(db):
    # A source is operator-supplied. Don't install other tables, views,
    # virtual tables, triggers or different uniqueness / conflict policies.
    archive.check_schema(db)
    expected = sorted(stmt.strip() for stmt in archive.SCHEMA.split(';') if stmt.strip())
    actual = [row[0] for row in db.execute('''SELECT sql FROM sqlite_schema
              WHERE sql IS NOT NULL AND name NOT IN ('sqlite_stat1','sqlite_stat4') ORDER BY sql''')]
    archive._require(actual == expected)


def check_space(directory: Path, size: int) -> None:
    if shutil.disk_usage(directory).free < size + daily_backup.MIN_FREE_BYTES:
        raise ArchiveMaintenanceError('insufficient_space')


@contextmanager
def offline_pair(db_path: Path | None = None):
    """Use only the selected home's locks and an existing, physically bound main."""
    from vibe import runtime

    try:
        hot = (db_path or paths.get_sqlite_state_path()).expanduser().absolute()
        if (hot.resolve() != paths.get_vibe_remote_dir().resolve() / 'state' / 'vibe.sqlite'
                or not backups._plain_directory(hot.parent) or not backups._plain_directory(hot.parent.parent)):
            raise ArchiveMaintenanceError()
        if not _file(hot).st_size:
            raise ArchiveMaintenanceError()
        with runtime.offline_maintenance(), MigrationFileLock(migration_lock_path_for(hot), timeout_seconds=0):
            binding = RegistryBinding(hot)
            lock = archive.pair_lock(hot)
            lock.timeout_seconds = 0
            with lock:
                for path in _family(hot):
                    _file(path)
                    if path.name.endswith('-journal'):
                        raise ArchiveMaintenanceError()
                binding.check()
                yield binding
    except runtime.OfflineMaintenanceUnavailable as exc:
        raise ArchiveMaintenanceError('service_running') from exc
    except MigrationLockTimeout as exc:
        raise ArchiveMaintenanceError('archive_busy') from exc
    except archive.ArchiveUnavailable as exc:
        raise ArchiveMaintenanceError('archive_unavailable') from exc
    except (OSError, sqlite3.Error, ValueError, IncompatibleDatabaseRevisionError) as exc:
        if (getattr(exc, 'sqlite_errorname', '') in ('SQLITE_BUSY', 'SQLITE_LOCKED')
                or isinstance(exc, sqlite3.OperationalError) and str(exc) in ('database is locked', 'database table is locked')):
            raise ArchiveMaintenanceError('archive_busy') from exc
        raise ArchiveMaintenanceError() from exc


@contextmanager
def registry_writer(binding):
    """No schema upgrade, compatibility shortcut, or implicit SQLite create."""
    from storage.device_migration_target import check_connection_cut
    from storage.migrations import preflight_database

    decision = preflight_database(binding.path, read_only=True)
    if decision.backup_revisions is not None or decision.compatible_open or decision.fresh_registry:
        raise ArchiveMaintenanceError('archive_schema_mismatch')
    with closing(binding.open_writer(sqlite3.connect, timeout=0)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN')
        check_connection_cut(db, binding.path)
        db.rollback()
        yield db


def rehearsal_registry(copy_home: Path) -> Path:
    # The old reader still accepts epoch 4. Never run this writer as part of
    # ordinary maintenance, or just because an AVIBE_HOME happens to be set.
    try:
        home = copy_home.expanduser().absolute()
        marker = home / '.archive-rehearsal'
        if (backups._plain_directory(home) and _file(marker).st_size <= 32
                and marker.read_bytes() == b'isolated-copy\n'):
            return home / 'state' / 'vibe.sqlite'
    except (OSError, ArchiveMaintenanceError):
        pass
    raise ArchiveMaintenanceError('isolated_copy_required')


def _source(source, target):
    source = source.expanduser().absolute()
    if backups._plain_directory(source):
        source = source / 'archive.sqlite'
    if (source.suffix != '.sqlite' or any(not backups._plain_directory(p) for p in source.parents)
            or source.resolve() in (target, target.with_name('vibe.sqlite'))
            or source.resolve().is_relative_to(target.parent / 'mobile') or _family(source) != [source]):
        raise ArchiveMaintenanceError()
    info = _file(source)
    if not info.st_size or (os.path.lexists(target) and source.samefile(target)):
        raise ArchiveMaintenanceError()
    expected = None
    if source.name.endswith('.archive.sqlite') and os.path.lexists(source.with_suffix('')):
        _file(source.with_suffix(''))
        expected = daily_backup._receipt(source.with_suffix('').with_suffix('.sqlite')).get('archive_generations')
        if not expected:
            raise ArchiveMaintenanceError()
    return source, info, expected


def _displace(target, original):
    # Move the main name first so no old journal can be paired with a new DB.
    # A retry after death also preserves any remaining detached sidecars.
    if _snapshot(target) != original:
        raise ArchiveMaintenanceError()
    if not original:
        return None
    directory = target.parent / ('replaced-archive-' + uuid.uuid4().hex)
    directory.mkdir(mode=0o700)
    backups._fsync_directory(target.parent)
    for entry, identity in original.items():
        if _fingerprint(entry) != identity:
            raise ArchiveMaintenanceError()
        backups._fsync_file(entry)
        os.rename(entry, directory / entry.name)
        backups._fsync_directory(directory)
        backups._fsync_directory(target.parent)
    return directory / target.name if target in original else directory


@contextmanager
def private_stage(target, size, suffix):
    # The pair lock serializes these private scratch names. Encode the inode
    # before writing the first byte so a crash cannot consume another full
    # image's worth of free space on retry. Never follow aliases or delete a
    # substitute at a previously selected name.
    prefix = f'.{target.name}-'
    for path in target.parent.glob(f'{prefix}*{suffix}'):
        token = path.name[len(prefix):-len(suffix)]
        if re.fullmatch('[0-9a-f]{32}-[0-9]+', token) and _file(path).st_ino == int(token[33:]):
            path.unlink()
    check_space(target.parent, size)
    base = target.with_name(prefix + uuid.uuid4().hex)
    base.touch(mode=0o600, exist_ok=False)
    info = _file(base)
    stage = base.with_name(f'{base.name}-{info.st_ino}{suffix}')
    os.rename(base, stage)
    try:
        yield stage
    finally:
        if os.path.lexists(stage) and os.path.samestat(info, _file(stage)):
            stage.unlink()


def _stage(source, info, staging):
    fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as original:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ArchiveMaintenanceError()
        shutil.copyfileobj(original, staging, 1024 * 1024)
        current = _file(source)
        if (not os.path.samestat(info, current) or current.st_mtime_ns != info.st_mtime_ns
                or staging.tell() != info.st_size or current.st_size != info.st_size or _family(source) != [source]):
            raise ArchiveMaintenanceError()


def restore(source: Path, *, db_path: Path | None = None) -> dict:
    """Restore only a verified companion of this registry. No migration or service startup."""
    with offline_pair(db_path) as binding:
        hot = binding.path
        cold = archive.archive_path(hot)
        source, info, expected = _source(source, cold)
        original = _snapshot(cold)
        # Hold a reservation throughout verification and publication. A read-only
        # observer keeps the last writer close from checkpointing an existing WAL.
        with closing(sqlite3.connect(hot.as_uri() + '?mode=ro', uri=True)) as observer, \
                closing(binding.open_writer(sqlite3.connect, timeout=0)) as db:
            observer.execute('BEGIN')
            observer.execute('SELECT 1 FROM main.sqlite_schema LIMIT 1').fetchone()
            db.execute('BEGIN IMMEDIATE')
            compatibility.require_supported_compatibility_epoch(compatibility.read_compatibility_epoch(db))
            live = archive.pointers(db)
            if not live:
                raise ArchiveMaintenanceError()
            with private_stage(cold, info.st_size, '.restoring') as staged:
                identity = _file(staged)
                flags = os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
                with os.fdopen(os.open(staged, flags), 'wb') as out:
                    if not os.path.samestat(identity, os.fstat(out.fileno())):
                        raise ArchiveMaintenanceError()
                    _stage(source, info, out)
                    out.flush()
                    os.fsync(out.fileno())
                with archive.reader(staged) as candidate:
                    require_v1(candidate)
                receipt = archive.verify_pair(hot, staged, deep=True)
                if expected and receipt != expected:
                    raise ArchiveMaintenanceError()
                retained = archive_startup._prune_staged(staged, live, None, pending=archive_startup._pending_generations(db))
                missing = archive_startup._pending_generations(db, purged_only=True) - retained
                verified = _fingerprint(staged)
                if not os.path.samestat(identity, _file(staged)) or _family(staged) != [staged]:
                    raise ArchiveMaintenanceError()
                binding.check()
                displaced = _displace(cold, original)
                if _family(cold) or _fingerprint(staged) != verified:
                    raise ArchiveMaintenanceError()
                os.replace(staged, cold)
                backups._fsync_directory(hot.parent)
                return dict(restored_path=str(cold), displaced_path=str(displaced) if displaced else None,
                            source_path=str(source), verified_sessions=len(live),
                            uncleaned_purges=sorted(gen for _, gen, _ in missing),
                            generations=sorted(json.loads(p)['generation'] for p in live.values()))
