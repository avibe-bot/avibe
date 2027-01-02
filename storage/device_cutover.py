"""Device cutover storage. Only the service owner can seal or recover. No startup hook.

The future breaking Alembic revision calls seal_schedule in its ordinary
backup-backed transaction. Recovery enters here *after* that commit. It never
runs the migration itself or opens the ordinary ORM (older readers refuse).
"""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack, nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import Connection

from config import paths
from config.atomic_io import write_atomic
from core.private_fs import ensure_private_directory, is_private
from storage import device_private_namespace as ns
from storage.backup_maintenance import request_backup_pass
from storage.backups import _fsync_directory, _fsync_file
from storage.compatibility import advance_compatibility_epoch, read_compatibility_epoch
from storage.device_cutover_admission import (
    CutoverAdmissionGuard, CutoverBusy, CutoverNotReady, StoredDeviceDefect, sqlite_contention, sqlite_corruption, transient_storage_error,
)
from storage.device_cutover_predecessor import released_shape
from storage.device_verified_image import open_verified_image
from storage.lock import MigrationFileLock, MigrationLockTimeout, migration_lock_path_for
from storage.mobile_store import MobileStore, install_mobile_schema

PHASE_KEY = 'device.storage.cut.v1'
MAIN_TABLES = ('system_schedule_operations', 'system_schedule_attempts')
PREFIX = 'device_sealed_'
# Frozen column sets of the two legacy tables sealed at epoch 4 (pinned to
# storage.models.metadata in tests/test_device_worker_lifetime.py so raw
# sqlite3 cutover checks do not pull SQLAlchemy/ORM into the short-lived child).
_SEALED_MAIN_COLUMNS = {
    'system_schedule_operations': frozenset({
        'bound_device_id', 'created_at', 'fire_at', 'instance_id', 'kind',
        'operation_id', 'schema_version', 'session_id', 'time_zone', 'title', 'updated_at',
    }),
    'system_schedule_attempts': frozenset({
        'action', 'attempt_key', 'claim_state', 'created_at', 'deadline', 'device_id',
        'generation', 'instance_id', 'lease_token', 'operation_id', 'purpose',
        'receipt_json', 'request_id', 'terminal_state', 'updated_at',
    }),
}
PRIVATE_SEAL = 'device_private_seal'


_INPUT_ERROR = ('Private Health storage is missing, damaged, or not a supported released format. '
                'Preserve both stores; restore the matching known-good store before retrying.')


def _require(ok):
    if not ok:
        raise CutoverNotReady('device storage cut not verified')


@contextmanager
def _serving_main_sql():
    """A failed MAIN query is never a verdict about the private store."""
    from core.mobile_health_contract import ChannelRegistryUnavailable
    try:
        yield
    except sqlite3.Error as exc:
        raise ChannelRegistryUnavailable() from exc


@contextmanager
def _not_ready():
    try:
        yield
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError) as exc:
        if sqlite_corruption(exc):
            raise StoredDeviceDefect('Corrupt device database') from exc
        if transient_storage_error(exc):
            raise CutoverBusy('Could not read device storage on this attempt.') from exc
        raise CutoverNotReady('device storage cut not verified') from None


@contextmanager
def _retry_on_contention():
    try:
        yield
    except MigrationLockTimeout:
        raise CutoverBusy('Device storage lock is busy; retry the cutover.') from None
    except sqlite3.OperationalError as exc:
        if sqlite_contention(exc):
            raise CutoverBusy('Device storage is busy; retry the cutover.') from None
        raise


def _legacy_path():
    return paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'


def _names(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type IN ('view', 'table')")}


def _check_file(path, *, private=False):
    info = path.lstat()
    _stored(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if private:
        _stored(is_private(path, info.st_mode))
    return [info.st_dev, info.st_ino]


def _connect(path, mode):
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=0, isolation_level=None)


def _stored(ok, message='Invalid stored device format'):
    if not ok:
        raise StoredDeviceDefect(message)


def _phase(db):
    row = db.execute('SELECT CASE WHEN length(CAST(value_json AS BLOB)) <= 1024 THEN value_json END '
                     'FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone()
    _stored(row and isinstance(row[0], str))
    try:
        record = json.loads(row[0])
    except (json.JSONDecodeError, RecursionError) as exc:
        raise StoredDeviceDefect('Invalid stored cut receipt') from exc
    _stored(isinstance(record, dict) and isinstance(record.get('cut'), str)
            and re.fullmatch('[a-f0-9]{32}', record['cut']))
    if record.get('phase') == 'uninspected':
        _stored(set(record) == {'cut', 'phase'})
    else:
        _stored('file' in record and (record['file'] is None or record['file'] is True)
                and record.get('phase') in ('main', 'sealed', 'paired'))
    return record


def _record(db, record):
    db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
               'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
               (PHASE_KEY, json.dumps(record)))


def _main_names(db):
    objects = dict(db.execute('SELECT name,type FROM sqlite_schema'))
    _stored(all(t not in objects and objects.get(PREFIX + t) == 'table' for t in MAIN_TABLES))
    # Identify a broken schedule schema before an evidence query fails with
    # a generic SQLite error. Extra columns from a known successor are fine.
    for table in MAIN_TABLES:
        columns = {row[1] for row in db.execute(f'PRAGMA table_info({PREFIX}{table})')}
        _stored(_SEALED_MAIN_COLUMNS[table] <= columns)


@contextmanager
def _constructor(path):
    try:
        mode = path.parent.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        _stored(stat.S_ISDIR(mode))  # Never follow or repair a substituted entry.
    ensure_private_directory(path.parent)
    lock = path.with_suffix('.migration.lock')
    if os.path.lexists(lock):
        _check_file(lock)
    with MigrationFileLock(lock, timeout_seconds=0):
        yield


def _sidecars(path):
    return [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')]


def _released_file(path):
    try:
        identity = _check_file(path, private=True)
    except FileNotFoundError:
        identity = None
    for sidecar in _sidecars(path):
        try:
            _check_file(sidecar, private=True)
        except FileNotFoundError:
            continue
        _stored(identity is not None)  # A sidecar exists without its database.
    return identity


def _input(ok):
    if not ok:
        raise CutoverNotReady(_INPUT_ERROR)


@contextmanager
def _private_input(path, registry, *, guard, expected=None, cut=None, sealed=False):
    """Service/constructor exclusion. SQLite alone recovers the existing file.

    Check path identities before any recovery-capable open. The first real
    transaction rolls back hot journals and sees committed WAL frames; neither
    sidecar presence nor WAL mode calls for a forced checkpoint or deletion.
    """
    identity = _released_file(path)
    _input(expected is None or identity == expected)
    if identity is None or path.stat().st_size == 0:
        _require(expected is None)
        _stored(not sealed and not _registered(registry)
                and all(_missing_entry(p) for p in _sidecars(path)), _INPUT_ERROR)
        yield None, None
        return
    def verify(db):
        if sealed or (cut and PRIVATE_SEAL in _names(db)):
            _check_private(db, cut)
        else:
            supported = released_shape(db)
            _require(_released_file(path) == identity)
            _stored(supported, _INPUT_ERROR)
            return
        _require(_released_file(path) == identity)

    guard.require_live()
    with closing(_connect(path, 'rw')) as db:
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN EXCLUSIVE')
            verify(db)
        except sqlite3.DatabaseError as exc:
            if sqlite_corruption(exc):
                raise StoredDeviceDefect(_INPUT_ERROR) from exc
            raise
        yield identity, db


def _sealing_epochs(main):
    from storage.installed_head import unpatched_sealing_epochs

    fast = unpatched_sealing_epochs()
    if fast is not None:
        return fast
    from storage.device_migration_target import cut_epoch, device_boundary
    from storage.migrations import _script_directory, alembic_config, declared_compatibility_epoch

    graph = _script_directory(alembic_config(main))
    boundary = device_boundary(graph)
    _require(boundary is not None)
    return declared_compatibility_epoch(graph, {boundary.down_revision}), cut_epoch(boundary)


@_retry_on_contention()
def seal_schedule(conn: Connection, *, guard: CutoverAdmissionGuard) -> None:
    """S3 revision body; Alembic alone owns backup, explicit BEGIN, stamp and COMMIT."""
    CutoverAdmissionGuard.require_live(guard)
    db = guard.require_registry(conn)
    parent_epoch, sealed_epoch = _sealing_epochs(paths.get_sqlite_state_path())
    _require(db.in_transaction and read_compatibility_epoch(db) == parent_epoch)
    _require(Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(paths.get_sqlite_state_path()))
    path = _legacy_path()
    cut = secrets.token_hex(16)
    with _constructor(path), _private_input(path, db, guard=guard) as (identity, private):
        guard._private_pins[cut] = _released_file(path)
        _require(identity is None or guard._private_pins[cut] == identity)
        guard.require_live()
        publication = _publication_fields(path.parent)
        for table in MAIN_TABLES:
            db.execute(f'ALTER TABLE {table} RENAME TO {PREFIX}{table}')
        _record(db, {'cut': cut, 'phase': 'main', 'file': True if private is not None else None, **publication})
        advance_compatibility_epoch(conn, sealed_epoch)
        guard.require_live()  # issuer retains the scope across Alembic's outer commit


def _registered(db):
    # Missing tables are errors. A reserved code or a pending disconnect is also
    # evidence, not permission to replace the file or adopt a partial pairing.
    return (db.execute('SELECT 1 FROM device_health_links LIMIT 1').fetchone()
            or db.execute("SELECT 1 FROM state_meta WHERE key='device_channel_queue_incarnation_v1' "
                          "OR key GLOB 'device.health.source.v1:*' LIMIT 1").fetchone())


def _check_private(db, cut):
    _stored(db.execute('PRAGMA user_version').fetchone()[0] == ns.VERSION)
    names = _names(db)
    _stored(ns.TABLES.keys().isdisjoint(names) and set(ns.TABLES.values()) <= names)
    _stored(PRIVATE_SEAL in names and any(row[1] == 'cut' for row in db.execute(f'PRAGMA table_info({PRIVATE_SEAL})')))
    _stored([tuple(row) for row in db.execute(f'SELECT cut FROM {PRIVATE_SEAL}')] == [(cut,)])


def _seal_private(db, cut):
    """Install the fence on the connection that classified this private store."""
    _require(db.in_transaction)
    if PRIVATE_SEAL not in _names(db):
        install_mobile_schema(db)
        for old, new in ns.TABLES.items():
            db.execute(f'ALTER TABLE {old} RENAME TO {new}')
        db.execute(f'CREATE TABLE {PRIVATE_SEAL}(cut TEXT PRIMARY KEY NOT NULL)')
        db.execute(f'INSERT INTO {PRIVATE_SEAL} VALUES (?)', (cut,))
        db.execute(f'PRAGMA user_version={ns.VERSION}')
    _check_private(db, cut)


def _commit_private(db, cut, guard):
    guard.require_live()
    _seal_private(db, cut)
    guard.require_live()
    db.commit()


def _small(path, limit):
    _check_file(path, private=True)
    with path.open('rb') as f:
        data = f.read(limit + 1)
    _require(len(data) <= limit)
    return data


def _private_dir(path):
    mode = path.lstat().st_mode
    _stored(stat.S_ISDIR(mode) and is_private(path, mode))


def _publication_fields(parent):
    from storage.mobile_store_file import UnsupportedPublication, require_directory_publication

    try:
        require_directory_publication(parent)
    except UnsupportedPublication:
        return {'publication': 'retained-baseline'}
    return {}


def _retained(record):
    _require('publication' not in record or record['publication'] == 'retained-baseline')
    return 'publication' in record


def _absent(path, cut, *, install=True, retained=False):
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
            if retained:
                try:
                    stage.rename(path)  # Directory source: cannot overwrite a regular Health file.
                except OSError:
                    # A remote filesystem may have completed the rename despite the error.
                    if os.path.lexists(stage) or _absent(path, cut, install=False) is not None:
                        raise
            else:
                from storage.mobile_store_file import rename_exclusive
                rename_exclusive(stage, path)
            _fsync_directory(path.parent)
    _private_dir(path)
    _require(not any(os.path.lexists(p) for p in _sidecars(path)))
    raw = _small(path / cut, 128)
    if raw:
        _stored(raw == b'lazy')
        return True
    return None


def _digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _capture(stage, main, private, record):
    from storage import device_evidence_slice as fmt
    from storage.device_evidence_domains import VERSION

    with ExitStack() as stack:
        def snapshot(path, *, private=False):
            identity = _check_file(path, private=private)
            conn = stack.enter_context(closing(_connect(path, 'ro')))
            conn.execute('BEGIN')
            conn.execute('SELECT rootpage FROM sqlite_schema LIMIT 1').fetchone()
            _require(_check_file(path, private=private) == identity)
            return conn

        reg = snapshot(main)
        _main_names(reg)
        _, sealed_epoch = _sealing_epochs(main)
        _require(_phase(reg) == record and read_compatibility_epoch(reg) == sealed_epoch)
        revisions = [r[0] for r in reg.execute('SELECT version_num FROM alembic_version ORDER BY version_num')]
        store = None
        if private is not None:
            store = snapshot(private, private=True)
            _check_private(store, record['cut'])
        elif record.get('empty_move') is True:
            # The cut writer witnessed absence. A later released constructor
            # cannot become input to this projection; never open its file.
            _require(record['file'] is None and not _registered(reg) and not any(
                reg.execute(f'SELECT 1 FROM {PREFIX}{name} LIMIT 1').fetchone() for name in MAIN_TABLES))
        else:
            _require(record['file'] is None and _absent(main.parent / 'mobile' / 'mobile.sqlite3', record['cut'], install=False) is None)
        images = {}
        for role in (('private','main') if store is not None else ('main',)):
            target = stage / (role + '.sqlite3')
            target.touch(mode=0o600, exist_ok=False)
            with closing(_connect(target, 'rw')) as out:
                sections = fmt.extract(role, reg, store, out)
            _fsync_file(target)
            images[role] = dict(domain=fmt.domain(role), sections=sections, sha256=_digest(target))
    source = dict(epoch=sealed_epoch, revisions=revisions,
                  private_version=ns.VERSION if store is not None else None)
    return dict(version=VERSION, cut=record['cut'], source=source,
                layout='present' if store is not None else 'witnessed-empty', images=images)


@dataclass(frozen=True)
class SealedSource:
    cut: str
    main: Path
    private: Path | None
    baseline: Path
    file_identity: tuple[int, int] | None
    manifest_digest: str

    @contextmanager
    def evidence(self, role):
        # Keep only the receipt anchor; do not take an expected image digest
        # from a manifest that no longer matches the admitted raw bytes.
        with _not_ready():
            value, digest = _manifest(self.baseline, self.cut, self.private is not None)
            _require(digest == self.manifest_digest and role in ('main', 'private'))
            expected = value['images'][role]['sha256']
        with open_verified_image(role=role, expected_sha256=expected, path=self.baseline / (role + '.sqlite3')) as db:
            yield db

    def existing_store(self):
        """None only for a witnessed empty root; never touch the constructor lock."""
        old = self.main.parent / 'mobile' / 'mobile.sqlite3'
        with _not_ready():
            _private_dir(old.parent)
            if self.private is not None:
                return SealedMobileStore(self.private, self.cut, self.file_identity, source=self)
            new = old.with_name('device-v1.sqlite3')
            witness = _absent(old, self.cut, install=False)
            if witness is None:
                _require(not any(os.path.lexists(p) for p in [new, *_sidecars(new)]))
                return None
            return SealedMobileStore(new, self.cut, self.file_identity or _check_file(new, private=True), source=self)

    def mobile_store(self, *, create=False):
        """Only a separately admitted real operation may request lazy creation."""
        if not create or self.private is not None:
            existing = self.existing_store()
            _require(existing is not None)
            return existing
        old = self.main.parent / 'mobile' / 'mobile.sqlite3'
        new = old.with_name('device-v1.sqlite3')
        with _not_ready():
            _private_dir(old.parent)
            # A completed lazy publication is already witnessed. Read it as an
            # existing store; only a creator/recoverer needs the constructor lock.
            if _absent(old, self.cut, install=False) is not None:
                return SealedMobileStore(new, self.cut, self.file_identity or _check_file(new, private=True), source=self)
            with _constructor(old):
                witness = _absent(old, self.cut, install=False)
                if witness is None:
                    with closing(_connect(self.main, 'ro')) as reg:
                        _require(not _registered(reg))
                    if not os.path.lexists(new):
                        _require(not any(os.path.lexists(p) for p in _sidecars(new)))
                        with tempfile.TemporaryDirectory(dir=old.parent, prefix='.device-store-') as tmp:
                            staged = Path(tmp) / new.name
                            staged.touch(mode=0o600, exist_ok=False)
                            with closing(_connect(staged, 'rw')) as db:
                                db.execute('PRAGMA foreign_keys=ON')
                                db.execute('BEGIN IMMEDIATE')
                                install_mobile_schema(db)
                                _seal_private(db, self.cut)
                                db.commit()
                            _fsync_file(staged)
                            staged.rename(new)
                            _fsync_directory(new.parent)
                    witness = _witness_lazy_file(new, old, self.cut)
                return SealedMobileStore(new, self.cut, self.file_identity or _check_file(new, private=True), source=self)


def _witness_lazy_file(new, old, cut):
    # Publication without its marker means a crash before handing out *any*
    # handle. Only the authorized creator/recoverer completes it under the lock.
    witness = _check_file(new, private=True)
    with closing(_connect(new, 'ro')) as db:
        db.execute('BEGIN')
        _check_private(db, cut)
        _require(witness == _check_file(new, private=True))
    write_atomic(old / cut, 'lazy')
    _fsync_directory(old)
    return witness


class SealedMobileStore(MobileStore):
    """Use channel Health's existing transaction/upload API over the new physical names."""
    connection_factory = ns.SealedConnection

    def __init__(self, path: Path, cut: str, identity, *, source=None):
        self.source = source
        self.path, self.cut, self.identity = path, cut, tuple(identity)
        _require(tuple(_check_file(path, private=True)) == self.identity)

    def _check_transaction(self, db):
        with _not_ready():
            _require(tuple(_check_file(self.path, private=True)) == self.identity)
            _check_private(db, self.cut)
            # Shared catalog consumers receive only the transaction. Carry the already
            # admitted capability after verification, never select policy from a path or schema.
            db.paired_source = self.source

    def open_reader(self, timeout):
        db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=timeout, factory=self.connection_factory)
        try:
            db.execute('BEGIN')
            self._check_transaction(db)
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def transaction(self, **options):
        with super().transaction(**options) as db:
            self._check_transaction(db)
            yield db


def _stage_prefix(record):
    return ('baseline-' if _retained(record) else '.pair-') + record['cut'] + '-'


def _bound_stage(parent, record):
    name = record.get('stage')
    _stored(isinstance(name, str) and re.fullmatch(re.escape(_stage_prefix(record)) + '[a-zA-Z0-9_]+', name))
    return parent / name


def _baseline(parent, record):
    return _bound_stage(parent, record) if _retained(record) else parent / ('baseline-' + record['cut'])


def _publish_pair(main, private, path, record, db, check):
    check()
    # Register the cut-scoped scratch name before writing either image.
    cut = record['cut']
    if 'stage' not in record:
        _require(not os.path.lexists(path))
        stage = Path(tempfile.mkdtemp(dir=path.parent, prefix=_stage_prefix(record)))
        ensure_private_directory(stage)
        _fsync_directory(path.parent)
        record.update(stage=stage.name)
        db.execute('BEGIN IMMEDIATE')
        _record(db, record)
        check()
        db.commit()
    stage = _bound_stage(path.parent, record)
    published = not _retained(record) and os.path.lexists(path)
    target = path if published else stage
    _private_dir(target)
    from storage.mobile_store_file import rename_exclusive

    if published:
        _stored('manifest' in record)
        _require(not os.path.lexists(stage))
        _fsync_directory(path.parent)  # previous process may have died immediately after rename
        return  # Final promotion compares the anchor even in sealed phase.
    def publish():
        check()
        if _retained(record):
            # Paired receipt publication is the visibility boundary for these bytes.
            _fsync_directory(stage)
        else:
            rename_exclusive(stage, path)
        _fsync_directory(path.parent)

    if 'manifest' in record:
        _verify_pair(stage, cut, private is not None, expected_manifest=record['manifest'])
        publish()
        return
    inputs = {'main.sqlite3': main}
    if private is not None:
        inputs['private.sqlite3'] = private
    allowed = {stage / name for name in inputs}
    allowed.update(p for name in inputs for p in _sidecars(stage / name))
    allowed.add(stage / 'manifest')
    remnants = list(stage.iterdir())
    _require(set(remnants) <= allowed)
    for p in remnants:
        _check_file(p, private=True)
    for p in remnants:
        p.unlink()
    publication = _capture(stage, main, private, record)
    manifest = stage / 'manifest'
    manifest.touch(mode=0o600, exist_ok=False)
    raw = json.dumps(publication, sort_keys=True, separators=(',', ':')).encode('ascii')
    manifest.write_bytes(raw)
    _fsync_file(manifest)
    _fsync_directory(stage)
    digest = _verify_pair(stage, cut, private is not None)
    _require(digest == hashlib.sha256(raw).hexdigest())
    db.execute('BEGIN IMMEDIATE')
    _require(_phase(db) == record)
    anchored = {**record, 'manifest': digest}
    _record(db, anchored)
    check()
    db.commit()
    record.update(anchored)
    publish()


def _manifest(path, cut, present, *, expected=None):
    from storage import device_evidence_slice as fmt

    _private_dir(path)
    raw = _small(path / 'manifest', fmt.LIMIT)
    if expected is not None:
        # Check the committed bytes before parsing: a malformed old manifest
        # is a stored mismatch, not a general JSON or programming error.
        _stored(hashlib.sha256(raw).hexdigest() == expected)
    with _not_ready():
        value, digest = fmt.manifest(raw, cut, present, sealed_epoch=_sealing_epochs(paths.get_sqlite_state_path())[1])
        for role in value['images']:
            _check_file(path / (role + '.sqlite3'), private=True)
    return value, digest


def _verify_pair(path, cut, present, *, expected_manifest=None):
    # Physical seals and the declared epoch are checked on the live snapshots;
    # the slices certify only the closed evidence domains.
    from storage import device_evidence_slice as fmt

    value, digest = _manifest(path, cut, present, expected=expected_manifest)
    images = value['images']
    _require({p.name for p in path.iterdir()} == {role+'.sqlite3' for role in images} | {'manifest'})
    with _not_ready():
        for role, image in images.items():
            file = path / (role + '.sqlite3')
            with open_verified_image(role=role, expected_sha256=image['sha256'], path=file) as db:
                fmt.verify(db, role, image['sections'])
    return digest


def _registry_transaction(registry):
    if not isinstance(registry, sqlite3.Connection):
        from sqlalchemy import Connection as _SAConnection

        if isinstance(registry, _SAConnection):
            # Asking for .connection on an invalidated idle handle can reconnect.
            _require(not registry.closed and not registry.invalidated and registry.in_transaction())
            registry = registry.connection.driver_connection
    _require(isinstance(registry, sqlite3.Connection) and registry.in_transaction)
    return registry


def _completed_main(db, main=None):
    """Only the final receipt on the supported, sealed, physical registry counts."""
    from storage.compatibility import require_recognized_storage_epoch
    from storage.installed_head import HEAD_EPOCH, matches_unpatched_startup_head

    main = paths.get_sqlite_state_path() if main is None else main
    _require(Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(main))
    record = _phase(db)
    _require(record['phase'] == 'paired')
    _check_file(main.resolve(strict=True))
    matched = None
    if 'storage.migrations' in sys.modules:
        import storage.migrations as migrations_mod

        match_fn = getattr(migrations_mod, '_matches_startup_head', None)
        if match_fn is not None:
            matched = match_fn(db, main)
    if matched is None:
        matched = matches_unpatched_startup_head(db, main)
    if matched:
        require_recognized_storage_epoch(HEAD_EPOCH)
    else:
        _check_main_revision(db, main)
    _main_names(db)
    for name in MAIN_TABLES:
        _require(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (PREFIX + name,)).fetchone())
    _stored(isinstance(record.get('manifest'), str)
            and re.fullmatch('[a-f0-9]{64}', record['manifest']))
    return record


def _check_main_revision(db, main):
    from storage.compatibility import require_recognized_storage_epoch
    from storage.device_migration_target import cut_epoch, device_boundary, _descendants
    from storage.migrations import alembic_config, _script_directory, declared_compatibility_epoch

    graph = _script_directory(alembic_config(main))
    boundary = device_boundary(graph)
    stamps = db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
    _require(boundary is not None and len(stamps) == 1)
    epoch = read_compatibility_epoch(db)
    require_recognized_storage_epoch(epoch)  # format evidence, not ordinary application admission
    first = cut_epoch(boundary)
    stamp = stamps[0][0]
    if stamp in _descendants(graph, boundary):
        expected = first if stamp == boundary.revision else declared_compatibility_epoch(graph, {stamp})
        _require(epoch >= first and epoch == expected)
    else:
        from storage.compatibility import require_supported_compatibility_epoch
        from storage.migrations import _compatible_schema_problem
        _require(isinstance(stamp, str) and re.fullmatch(r'\d{8}_\d{4}', stamp) and epoch == first)
        _require(all(r.revision != stamp for r in graph.walk_revisions()))
        require_supported_compatibility_epoch(epoch)
        _require(_compatible_schema_problem(db, script=graph) is None)


def _baseline_contents(record, baseline, *, check_bytes):
    _private_dir(baseline)
    if check_bytes:
        _verify_pair(baseline, record['cut'], record['file'] is not None, expected_manifest=record['manifest'])
    else:
        _manifest(baseline, record['cut'], record['file'] is not None, expected=record['manifest'])


def _missing_entry(path):
    # lexists()/exists() collapse access errors into absence. Inspect the parent
    # separately before calling this, so a dangling ancestor cannot do the same.
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def verified_predecessor(registry) -> bool:
    """Classify this serving transaction, never open private state or authorize a move."""
    from storage.device_migration_target import cut_epoch, device_boundary
    from storage.migrations import _compatible_schema_problem, _script_directory, alembic_config

    with _not_ready(), _serving_main_sql():
        db = _registry_transaction(registry)
        main = paths.get_sqlite_state_path()
        _require(Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(main))
        graph = _script_directory(alembic_config(main))
        cut = device_boundary(graph)
        _require(cut is not None)
        epoch = read_compatibility_epoch(db)
        if epoch != cut_epoch(cut) - 1:
            _completed_main(db, main)
            return False
        stamps = db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
        _require(len(stamps) == 1)
        stamp = stamps[0][0]
        _require(stamp == cut.down_revision or (isinstance(stamp, str) and re.fullmatch(r'\d{8}_\d{4}', stamp)
                 and all(rev.revision != stamp for rev in graph.walk_revisions())))
        _require(not db.execute('SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone())
        names = _names(db)
        _require(all(name in names and PREFIX + name not in names for name in MAIN_TABLES))
        _require(_compatible_schema_problem(db, script=graph) is None)
        return True


def require_completed_main(registry: sqlite3.Connection | Connection, *, path=None) -> None:
    """Format evidence only. No private store, baseline handle or authority escapes."""
    with _not_ready():
        _completed_main(_registry_transaction(registry), path)


def completed_main_generation(registry):
    """Committed generation, even if the corresponding private file is unavailable."""
    with _not_ready():
        return _completed_main(_registry_transaction(registry))['cut']


def _paired_paths(db, record):
    main = Path(db.execute('PRAGMA database_list').fetchone()[2]).resolve(strict=True)
    old = main.parent / 'mobile' / 'mobile.sqlite3' if record.get('empty_move') else _legacy_path()
    return main, old


class _MissingPairedStore(StoredDeviceDefect):
    """The paired receipt promises a live store, absent on first inspection."""


def _confirm_queue_contradiction(main, private, path, pin, expected):
    """Start only. A serving refusal alone is not evidence for offering Clear."""
    # require_incarnation already read this snapshot: a required table was absent,
    # or the singleton was absent or different. SQLite read errors do not enter here.
    version = private.execute('PRAGMA data_version').fetchone()
    private.rollback()  # End our pinned read; observe intervening WAL commits too.
    with closing(_connect(main, 'ro')) as current:
        marker = current.execute("SELECT value_json FROM state_meta WHERE key='device_channel_queue_incarnation_v1'").fetchone()
        _require(marker and json.loads(marker[0]) == expected)
    _require(private.execute('PRAGMA data_version').fetchone() == version)
    try:
        _require(_released_file(path) == pin)
    except StoredDeviceDefect:
        raise CutoverNotReady('Private file changed during the queue identity check') from None
    raise StoredDeviceDefect('Stored device queue identity does not match the paired registry')


def _live_pin(reg, record, old, *, main_sql=nullcontext, diagnostic_main=None):
    """None for witnessed absence; otherwise pin this verified private snapshot for the caller."""
    path = old
    if record['file'] is None:
        witness = _absent(old, record['cut'], install=False)
        path = old.with_name('device-v1.sqlite3')
        if witness is None:
            _require(not any(os.path.lexists(p) for p in (path, *_sidecars(path))))
            with main_sql():
                _require(not _registered(reg))
            return None
    pin = _released_file(path)
    if pin is None:
        raise _MissingPairedStore('Stored pairing has no live file')
    with closing(_connect(path, 'ro')) as db:
        db.execute('BEGIN')
        _check_private(db, record['cut'])
        with main_sql():
            marker = reg.execute("SELECT value_json FROM state_meta WHERE key='device_channel_queue_incarnation_v1'").fetchone()
        if marker:
            from core.mobile_health_contract import MobileError
            from storage import device_request_store as queue
            expected = None
            try:
                expected = queue.marker_identity(marker[0])
                queue.require_incarnation(db, expected)
            except MobileError:
                if diagnostic_main is not None and expected is not None:
                    _confirm_queue_contradiction(diagnostic_main, db, path, pin, expected)
                raise CutoverNotReady('device queue incarnation not verified') from None
        _require(_released_file(path) == pin)
    return tuple(pin)


def completed_start_private_available(registry: sqlite3.Connection, *, cached=None, verified=None) -> bool:
    """Start diagnostic, never a private handle or permission to erase or serve.

    The expected digest in main does not verify the bytes. Check a present
    baseline here, not on ordinary main-only connections. Loss of the whole
    original generation is not authority to recreate or replay it.
    """
    with _not_ready():
        db = _registry_transaction(registry)
        record = _completed_main(db)  # failures here must never become degraded success
        # Reads of this main must succeed independently of private availability.
        main, old = _paired_paths(db, record)
        if _missing_entry(old.parent):
            return False
        _private_dir(old.parent)
        baseline = _baseline(old.parent, record)
        if _missing_entry(baseline):
            lazy = old.with_name('device-v1.sqlite3')
            _stored(all(_missing_entry(p) for p in (*_sidecars(old), lazy, *_sidecars(lazy))))
            if not _missing_entry(old):
                # A surviving sentinel can identify a lost late-created store;
                # an original populated store or intact empty layout cannot.
                _stored(record['file'] is None and _absent(old, record['cut'], install=False) is not None)
            return False
        # Cache immutable proof verification, never the live-file check. Include
        # directory membership/permissions and each file's physical change
        # identity. Windows without a trustworthy change clock simply rehashes.
        def fingerprint(*, first):
            # A missing member on first inspection contradicts the receipt.
            # Different membership on recheck only tells us the image changed.
            check_members = _stored if first else _require
            with os.scandir(baseline) as entries:
                names = []
                for entry in entries:
                    names.append(entry.name)
                    check_members(len(names) <= 3)
            expected = ['main.sqlite3', 'manifest'] + (['private.sqlite3'] if record['file'] else [])
            check_members(sorted(names) == sorted(expected))
            if os.name == 'nt':
                return None
            ids = []
            for path in (baseline, *(baseline / n for n in expected)):
                st = path.lstat()
                ids.append([st.st_dev, st.st_ino, st.st_nlink, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns])
            return [record['manifest'], ids]

        before = fingerprint(first=True) if verified is not None else None
        _baseline_contents(record, baseline, check_bytes=before is None or cached != before)
        if before is not None and verified is not None:
            _require(before == fingerprint(first=False))
            verified.append(before)
        try:
            _live_pin(db, record, old, diagnostic_main=main)
        except _MissingPairedStore:
            # False is reserved for observed loss, never a failed proof read.
            return False
        return True


def open_paired_source(registry: sqlite3.Connection | Connection) -> SealedSource:
    """Resolve on the caller's admitted live transaction, without acquiring one.

    This is file-format evidence, not permission to read Health or run work.
    Startup verifies the baseline images. Serving checks the anchored manifest and
    reads the private seal and queue from one pinned snapshot, without a writer.
    """
    with _not_ready():
        with _serving_main_sql():
            db = _registry_transaction(registry)
            # A committed handover may be waiting for the OS to release the
            # old directory. No new producer may enter the condemned pool.
            _require(not db.execute("SELECT 1 FROM state_meta WHERE key='device.health.handover.v1'").fetchone())
            record = _completed_main(db)
            main, old = _paired_paths(db, record)
        cut, file = record['cut'], record['file']
        baseline = _baseline(old.parent, record)
        _private_dir(old.parent)
        _baseline_contents(record, baseline, check_bytes=False)
        pin = _live_pin(db, record, old, main_sql=_serving_main_sql)
        return SealedSource(cut, main, old if file is not None else None, baseline, pin, record['manifest'])


@_retry_on_contention()
def verify_sealed_source(*, guard: CutoverAdmissionGuard) -> SealedSource:
    """Finish or recover the seals before S1b. No lookup by PID or stale phase alone."""
    CutoverAdmissionGuard.require_live(guard)
    main, path = guard._registry.path, _legacy_path()
    _require(tuple(_check_file(main)) == guard._registry.identity)
    with MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0), closing(guard._open_registry(isolation_level=None)) as db:
        guard.require_live()
        db.execute('BEGIN IMMEDIATE')
        _main_names(db)
        from storage.installed_head import HEAD_EPOCH, matches_unpatched_startup_head

        if 'storage.migrations' not in sys.modules and matches_unpatched_startup_head(db, main):
            sealed_epoch = HEAD_EPOCH
        else:
            _, sealed_epoch = _sealing_epochs(main)
        _require(read_compatibility_epoch(db) == sealed_epoch)
        record = _phase(db)
        cut = record['cut']
        pair = path.parent / ('baseline-' + cut)
        with _constructor(path):
            guard.require_live()
            if record['phase'] == 'uninspected':
                # Unlike an rc1 'main' receipt, the ordinary migration did not
                # witness a file. Inspect only while earlier writers are gone.
                # Persist the observation before the first private commit. A
                # crash on either side of that commit resumes the rc1 protocol.
                with _private_input(path, db, guard=guard) as (identity, private):
                    guard._private_pins[cut] = _released_file(path)
                    _require(identity is None or guard._private_pins[cut] == identity)
                    record = {**record, 'phase': 'main', 'file': True if private is not None else None,
                              **_publication_fields(path.parent)}
                    _record(db, record)
                    guard.require_live()
                    db.commit()
                    db.execute('BEGIN IMMEDIATE')
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                mode = None
            present = mode is not None and not stat.S_ISDIR(mode)
            if present:
                pin = _released_file(path)
                if cut in guard._private_pins:
                    _input(pin == guard._private_pins[cut])
                zero = path.stat().st_size == 0
                _input((record['file'] is None) == zero)
                if zero:
                    _input(record['phase'] == 'main' and guard._private_pins.get(cut) == pin)
                with _private_input(path, db, guard=guard, expected=None if zero else pin, cut=cut,
                                    sealed=record['phase'] != 'main') as (identity, private):
                    if identity is None:
                        guard.require_live()
                        path.unlink()  # rechecked empty first open, not registered
                        guard._private_pins[cut] = None  # This worker removed the pinned entry.
                        present = False
                    elif record['phase'] == 'main' and PRIVATE_SEAL not in _names(private):
                        _require(_released_file(path) == identity)
                        _commit_private(private, cut, guard)
            if not present:
                # Disappearance after this worker sampled the file is a race. A
                # prior committed receipt promising a file that was absent on
                # first inspection is instead a defect in the stored layout.
                if guard._private_pins.get(cut) is not None:
                    raise CutoverBusy('Private entry changed during verification.')
                _stored(record['file'] is None)
                if record['phase'] == 'main':
                    _stored(not _registered(db))
                _require(record['phase'] == 'main' or os.path.lexists(path))
                _require(not any(os.path.lexists(p) for p in _sidecars(path)))
                guard.require_live()
                witness = _absent(path, cut, retained=_retained(record))
                new = path.with_name('device-v1.sqlite3')
                if witness is not None:
                    _require(record['phase'] == 'paired')
                    with _private_input(new, db, guard=guard, expected=_check_file(new, private=True), cut=cut, sealed=True):
                        pass
                elif os.path.lexists(new):
                    _require(record['phase'] == 'paired' and not _registered(db))
                    _witness_lazy_file(new, path, cut)
                else:
                    _require(not _registered(db) and not any(os.path.lexists(p) for p in _sidecars(new)))
            if record['phase'] == 'main':
                record['phase'] = 'sealed'
                _record(db, record)
                guard.require_live()
                db.commit()
                db.execute('BEGIN IMMEDIATE')
            # A potentially large online copy must not stall shared sign-in,
            # sign-out or transcript writers. Only the device inputs are sealed.
            db.commit()
            private_path = path if present else None
            if record['phase'] == 'sealed':
                _publish_pair(main, private_path, pair, record, db, guard.require_live)
            pair = _baseline(path.parent, record)
            digest = _verify_pair(pair, cut, present, expected_manifest=record['manifest'])
            db.execute('BEGIN IMMEDIATE')
            _require(_phase(db) == record and record.get('manifest') == digest)
            if record['phase'] != 'paired':
                _record(db, {**record, 'phase': 'paired'})
            guard.require_live()
            db.commit()
            if record['phase'] != 'paired':
                request_backup_pass()
            pin = tuple(_check_file(private_path, private=True)) if private_path else None
            return SealedSource(cut, main, private_path, pair, pin, digest)
