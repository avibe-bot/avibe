"""Device cutover storage, callable only by the service owner. No startup hook.

The future breaking Alembic revision calls seal_schedule in its ordinary
backup-backed transaction. Recovery enters here *after* that commit. It never
runs the migration itself or opens the ordinary ORM (older readers refuse).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile

from sqlalchemy import Connection

from config import paths
from core.private_fs import ensure_private_directory, is_private
from storage import device_private_namespace as ns
from storage.backups import _fsync_directory, _fsync_file
from storage.compatibility import advance_compatibility_epoch, read_compatibility_epoch
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.mobile_store import MobileStore, install_mobile_schema
from vibe.runtime import current_process_owns_service_instance

PHASE_KEY = 'device.storage.cut.v1'
MAIN_TABLES = ('system_schedule_operations', 'system_schedule_attempts')
PREFIX = 'device_sealed_'
PRIVATE_SEAL = 'device_private_seal'


class CutoverNotReady(RuntimeError):
    """No serving, projection or downgrade. Retry under the service lock."""


def _require(ok):
    if not ok:
        raise CutoverNotReady('device storage cut not verified')


def _owner():
    _require(current_process_owns_service_instance())


def _legacy_path():
    return paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'


def _names(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type IN ('view', 'table')")}


def _check_file(path, *, private=False):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if private:
        _require(is_private(path, info.st_mode))
    return [info.st_dev, info.st_ino]


def _connect(path, mode):
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=0, isolation_level=None)


def _phase(db):
    row = db.execute('SELECT value_json FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone()
    _require(row is not None)
    record = json.loads(row[0])
    _require(isinstance(record, dict) and isinstance(record.get('cut'), str)
             and re.fullmatch('[a-f0-9]{32}', record['cut'])
             and record.get('phase') in {'main', 'sealed', 'paired'})
    return record


def _record(db, record):
    db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
               'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
               (PHASE_KEY, json.dumps(record)))


def _main_names(db):
    names = _names(db)
    _require(all(t not in names and PREFIX + t in names for t in MAIN_TABLES))


@contextmanager
def _constructor(path):
    ensure_private_directory(path.parent)
    lock = path.with_suffix('.migration.lock')
    if os.path.lexists(lock):
        _check_file(lock)
    with MigrationFileLock(lock, timeout_seconds=0):
        yield


def _sidecars(path):
    return [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')]


def _released_file(path):
    for sidecar in _sidecars(path):
        if os.path.lexists(sidecar):
            _require(os.path.lexists(path))
            _check_file(sidecar)
    if os.path.lexists(path):
        return _check_file(path)
    return None


def seal_schedule(conn: Connection) -> None:
    """S3 revision body; Alembic alone owns backup, explicit BEGIN, stamp and COMMIT."""
    _owner()
    db = conn.connection.driver_connection
    _require(db.in_transaction and read_compatibility_epoch(db) == 3)
    _require(Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(paths.get_sqlite_state_path()))
    path = _legacy_path()
    with _constructor(path):
        identity = _released_file(path)
        if identity is None:
            _require(not _registered(db))
        else:
            # Busy before either seal: fail the revision without changing either store.
            with closing(_connect(path, 'rw')) as private:
                private.execute('BEGIN EXCLUSIVE')
        for table in MAIN_TABLES:
            db.execute(f'ALTER TABLE {table} RENAME TO {PREFIX}{table}')
        _record(db, {'cut': secrets.token_hex(16), 'phase': 'main', 'file': identity})
        advance_compatibility_epoch(conn, 4)


def _registered(db):
    # Missing tables are errors. A reserved code or a pending disconnect is also
    # evidence, not permission to replace the file or adopt a partial pairing.
    return (db.execute('SELECT 1 FROM device_health_links LIMIT 1').fetchone()
            or db.execute("SELECT 1 FROM state_meta WHERE key='device_channel_queue_incarnation_v1' "
                          "OR key GLOB 'device.health.source.v1:*' LIMIT 1").fetchone())


def _check_private(db, cut):
    _require(db.execute('PRAGMA user_version').fetchone()[0] == ns.VERSION)
    names = _names(db)
    _require(ns.TABLES.keys().isdisjoint(names) and set(ns.TABLES.values()) <= names)
    _require(db.execute(f'SELECT cut FROM {PRIVATE_SEAL}').fetchall() == [(cut,)])


def _seal_private(path, cut):
    with closing(_connect(path, 'rw')) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        if PRIVATE_SEAL not in _names(db):
            names = _names(db)
            _require(db.execute('PRAGMA user_version').fetchone()[0] == 2)
            _require(ns.BASE <= names <= ns.TABLES.keys())
            # Normalize the additive history/audit schema of the five released
            # writers inside the seal, without creating any new content.
            install_mobile_schema(db)
            for old, new in ns.TABLES.items():
                db.execute(f'ALTER TABLE {old} RENAME TO {new}')
            db.execute(f'CREATE TABLE {PRIVATE_SEAL}(cut TEXT PRIMARY KEY NOT NULL)')
            db.execute(f'INSERT INTO {PRIVATE_SEAL} VALUES (?)', (cut,))
            db.execute(f'PRAGMA user_version={ns.VERSION}')
        _check_private(db, cut)
        db.commit()


def _absent(path, cut, *, install=True):
    if not os.path.lexists(path):
        _require(install)
        # Publish the directory and its identity together; a bare mkdir followed
        # by a marker write leaves an unrecognizable sentinel after a crash.
        with tempfile.TemporaryDirectory(dir=path.parent, prefix='.device-seal-') as tmp:
            stage = Path(tmp) / 'empty'
            ensure_private_directory(stage)
            marker = stage / cut
            marker.touch(mode=0o600, exist_ok=False)
            _fsync_file(marker)
            _fsync_directory(stage)
            stage.rename(path)
            _fsync_directory(path.parent)
    _require(stat.S_ISDIR(path.lstat().st_mode) and {p.name for p in path.iterdir()} == {cut})
    _check_file(path / cut, private=True)
    _require(not any(os.path.lexists(p) for p in _sidecars(path)))


def _digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _backup(source, target):
    # Never copy live WAL files. The snapshots contain private data even on
    # homes without Health: the main DB includes shared transcripts.
    from storage.migration_space import plan_space
    plan_space(source, backups_dir=target.parent).require()
    target.touch(mode=0o600, exist_ok=False)
    with closing(_connect(source, 'ro')) as src, closing(_connect(target, 'rw')) as dest:
        src.execute('BEGIN')
        src.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()
        src.backup(dest)
        dest.execute('PRAGMA journal_mode=DELETE')
        _require(dest.execute('PRAGMA quick_check').fetchall() == [('ok',)])
    _fsync_file(target)
    return _digest(target)


@dataclass(frozen=True)
class SealedSource:
    cut: str
    main: Path
    private: Path | None
    baseline: Path

    def mobile_store(self, *, create=False):
        """Open verified private state. Only real work may materialize an empty root."""
        if self.private is not None:
            return SealedMobileStore(self.private, self.cut)
        old = _legacy_path()
        new = old.with_name('device-v1.sqlite3')
        with _constructor(old):
            _absent(old, self.cut, install=False)
            if not os.path.lexists(new):
                _require(create)
                with closing(_connect(self.main, 'ro')) as reg:
                    _require(not _registered(reg))
                _require(not any(os.path.lexists(p) for p in _sidecars(new)))
                with tempfile.TemporaryDirectory(dir=old.parent, prefix='.device-store-') as tmp:
                    staged = Path(tmp) / new.name
                    staged.touch(mode=0o600, exist_ok=False)
                    with closing(_connect(staged, 'rw')) as db:
                        db.execute('BEGIN IMMEDIATE')
                        install_mobile_schema(db)
                        db.commit()
                    _seal_private(staged, self.cut)
                    _fsync_file(staged)
                    staged.rename(new)
                    _fsync_directory(new.parent)
            return SealedMobileStore(new, self.cut)


class SealedMobileStore(MobileStore):
    """Use channel Health's existing transaction/upload API over the new physical names."""
    connection_factory = ns.SealedConnection

    def __init__(self, path: Path, cut: str):
        self.path = path
        self.cut = cut
        _check_file(path)
        with closing(_connect(path, 'ro')) as db:
            _check_private(db, cut)

    @contextmanager
    def transaction(self, **options):
        # The inherited API opens a fresh handle for each operation. Validate
        # the cut on that transaction, not just on a handle since closed.
        with super().transaction(**options) as db:
            _require(db.execute(f'SELECT 1 FROM {PRIVATE_SEAL} WHERE cut=?', (self.cut,)).fetchone())
            yield db


def _publish_pair(main, private, path, cut):
    # Publish only complete directories. A crash before the phase commit can
    # leave a complete pair: validate it rather than taking a different cut.
    if not os.path.lexists(path):
        with tempfile.TemporaryDirectory(dir=path.parent, prefix='.device-pair-') as tmp:
            stage = Path(tmp) / 'pair'
            ensure_private_directory(stage)
            hashes = {'main.sqlite3': _backup(main, stage / 'main.sqlite3')}
            if private is not None:
                hashes['private.sqlite3'] = _backup(private, stage / 'private.sqlite3')
            manifest = stage / 'manifest'
            manifest.touch(mode=0o600, exist_ok=False)
            manifest.write_text(json.dumps({'cut': cut, 'files': hashes}))
            _fsync_file(manifest)
            _fsync_directory(stage)
            stage.rename(path)
            _fsync_directory(path.parent)


def _verify_pair(path, cut, present):
    _require(stat.S_ISDIR(path.lstat().st_mode) and is_private(path, path.lstat().st_mode))
    names = {'main.sqlite3', 'private.sqlite3'} if present else {'main.sqlite3'}
    _require({p.name for p in path.iterdir()} == names | {'manifest'})
    for name in names | {'manifest'}:
        _check_file(path / name, private=True)
    manifest = json.loads((path / 'manifest').read_bytes())
    _require(manifest == {'cut': cut, 'files': {name: _digest(path / name) for name in names}})
    with closing(_connect(path / 'main.sqlite3', 'ro')) as db:
        _main_names(db)
        _require(_phase(db)['cut'] == cut and read_compatibility_epoch(db) == 4)
    if present:
        with closing(_connect(path / 'private.sqlite3', 'ro')) as db:
            _check_private(db, cut)
    return _digest(path / 'manifest')


def verify_sealed_source() -> SealedSource:
    """Finish or recover the seals before S1b. No lookup by PID or stale phase alone."""
    _owner()
    main, path = paths.get_sqlite_state_path(), _legacy_path()
    _check_file(main)
    with MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0), closing(_connect(main, 'rw')) as db:
        db.execute('BEGIN IMMEDIATE')
        _main_names(db)
        _require(read_compatibility_epoch(db) == 4)
        record = _phase(db)
        cut = record['cut']
        pair = path.parent / ('baseline-' + cut)
        with _constructor(path):
            present = os.path.lexists(path) and not stat.S_ISDIR(path.lstat().st_mode)
            if present:
                identity = _released_file(path)
                _require(record['file'] in (None, identity))
                if record['phase'] == 'main':
                    # Pin even a file first created in the crash interval before
                    # its irreversible commit. Never turn a lost file into empty.
                    if record['file'] is None:
                        record['file'] = identity
                        _record(db, record)
                        db.commit()
                        db.execute('BEGIN IMMEDIATE')
                    _seal_private(path, cut)
                else:
                    _require(record['file'] == identity)
                    with closing(_connect(path, 'ro')) as private:
                        _check_private(private, cut)
            else:
                _require(record['file'] is None)
                if record['phase'] == 'main':
                    _require(not _registered(db))
                _require(record['phase'] == 'main' or os.path.lexists(path))
                _require(not any(os.path.lexists(p) for p in _sidecars(path)))
                _absent(path, cut)
            if record['phase'] == 'main':
                record['phase'] = 'sealed'
                _record(db, record)
                db.commit()
                db.execute('BEGIN IMMEDIATE')
            # A potentially large online copy must not stall shared sign-in,
            # sign-out or transcript writers. Only the device inputs are sealed.
            db.commit()
            private_path = path if present else None
            if record['phase'] == 'sealed':
                _publish_pair(main, private_path, pair, cut)
            digest = _verify_pair(pair, cut, present)
            db.execute('BEGIN IMMEDIATE')
            _require(_phase(db) == record)
            if record['phase'] == 'paired':
                _require(record.get('manifest') == digest)
            else:
                _record(db, {**record, 'phase': 'paired', 'manifest': digest})
            db.commit()
            return SealedSource(cut, main, private_path, pair)
