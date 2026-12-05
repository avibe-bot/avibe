"""Read-only eligibility for moving a device-empty registry without process handoff."""
import sqlite3
import stat
from pathlib import Path

from storage.device_cutover import MAIN_TABLES, PREFIX, _registered
from storage.device_private_namespace import TABLES as SEALED_PRIVATE


def released_health_absent(registry: Path) -> bool:
    """Use the physical registry's sibling directory, not the current process's home."""
    directory = registry.parent / 'mobile'
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return False  # Includes dangling and live directory symlinks.
    except FileNotFoundError:
        return True
    except OSError:
        return False
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            (directory / ('mobile.sqlite3' + suffix)).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def released_health_protected(registry, *, uncertain=True):
    """Visibility only. No handles escape, and no result grants a writer."""
    from contextlib import closing
    for parent in {registry.parent, registry.resolve().parent}:
        if released_health_absent(parent / registry.name):
            continue
        private = parent / 'mobile' / 'mobile.sqlite3'
        try:
            if not stat.S_ISDIR(private.parent.lstat().st_mode) or not stat.S_ISREG(private.lstat().st_mode):
                if uncertain:
                    return True
                continue
            with closing(sqlite3.connect(private.absolute().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
                db.execute('BEGIN')
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                for name in ('devices', 'health_days'):
                    table = name if name in tables else SEALED_PRIVATE[name]
                    if table in tables and db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                        return True
                    if uncertain and table not in tables:
                        return True
        except (sqlite3.DatabaseError, OSError):
            if uncertain:
                return True
    return False


def main_has_device_data(registry):
    """Positive evidence in the main registry alone. It never opens the private Health file, which a serving
    process must not do before the move."""
    from contextlib import closing
    try:
        with closing(sqlite3.connect(registry.absolute().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            return _main_data_present(db)
    except (sqlite3.DatabaseError, OSError, RuntimeError, ValueError):
        # Missing/busy/unreadable main alone is not positive device evidence.
        return False


def has_device_data(registry):
    """Positive evidence for device-only waits and messages. Never seal admission."""
    try:
        if released_health_protected(registry, uncertain=False):
            return True
    except (sqlite3.DatabaseError, OSError, RuntimeError, ValueError):
        return False
    return main_has_device_data(registry)


def _main_data_present(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type IN ('table','view')")}
    return any(t in names and db.execute(f'SELECT 1 FROM {t} LIMIT 1').fetchone()
               for t in (*MAIN_TABLES, *(PREFIX + t for t in MAIN_TABLES), 'device_health_links')) or bool('state_meta' in names and db.execute(
        "SELECT 1 FROM state_meta WHERE key='device_channel_queue_incarnation_v1' "
        "OR key GLOB 'device.health.source.v1:*' LIMIT 1").fetchone())


def both_siblings_absent(registry):
    return all(released_health_absent(p) for p in {registry, registry.resolve()})


def empty_at_parent(db: sqlite3.Connection, registry: Path) -> bool:
    """Called on the actual parent snapshot; missing or unreadable tables are not proof."""
    if not db.in_transaction:
        raise RuntimeError('Device-empty admission needs a physical SQLite transaction')
    return (not _registered(db)
            and not any(db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in MAIN_TABLES)
            and both_siblings_absent(registry))


class EmptyPublicationUnavailable(Exception):
    """The parent remains usable; retry the empty move on the next service start."""


class DeviceDataAppeared(Exception):
    """Rollback the optimistic cut and select ordinary guarded admission instead."""


def candidate(db, registry):
    from core import device_channel_release
    if not device_channel_release.SHIPS_V1 or not both_siblings_absent(registry):
        return False
    if db is None:
        return True  # Newly created registry; the revision must check all tables again.
    if not db.in_transaction:
        return False
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type IN ('table','view')")}
    if {'state_meta', 'device_health_links', *MAIN_TABLES} <= names:
        return empty_at_parent(db, registry)
    # Before those tables shipped, only inspect what exists. This is a hint,
    # never the evidence used by the mutation at the cut's actual parent.
    if any(t in names and db.execute(f'SELECT 1 FROM {t} LIMIT 1').fetchone()
           for t in (*MAIN_TABLES, 'device_health_links')):
        return False
    return not ('state_meta' in names and db.execute(
        "SELECT 1 FROM state_meta WHERE key='device_channel_queue_incarnation_v1' "
        "OR key GLOB 'device.health.source.v1:*' LIMIT 1").fetchone())


def seal_empty(conn, cfg, revision, parent):
    """The ordinary migrator owns the file lock and Alembic owns BEGIN/stamp/commit."""
    from storage import device_cutover as cut
    from storage.compatibility import read_compatibility_epoch, advance_compatibility_epoch
    from storage.device_cutover_admission import CutoverNotReady
    import secrets

    binding = cfg.attributes.get('empty_move_binding')
    if binding is None:
        raise CutoverNotReady('Device storage migration requires the migration lock or service handoff')
    binding.check()
    db = cut._registry_transaction(conn)
    main = binding.path
    cut._require(Path(db.execute('PRAGMA database_list').fetchone()[2]).samefile(main))
    before, after = cut._sealing_epochs(main)
    cut._require(read_compatibility_epoch(db) == before and
                 [r[0] for r in db.execute('SELECT version_num FROM alembic_version')] == [parent])
    from storage.device_move_space import move_has_space
    directory = main.parent / 'mobile'
    try:
        cut.ensure_private_directory(directory)
        publication = cut._publication_fields(directory)
        if not move_has_space(main, directory):
            raise EmptyPublicationUnavailable()
    except OSError as exc:
        raise EmptyPublicationUnavailable() from exc
    if not empty_at_parent(db, binding.original):
        raise DeviceDataAppeared()
    for table in MAIN_TABLES:
        db.execute(f'ALTER TABLE {table} RENAME TO {cut.PREFIX}{table}')
    record = dict(cut=secrets.token_hex(16), phase='main', empty_move=True, file=None, **publication)
    cut._record(db, record)
    advance_compatibility_epoch(conn, after)
    binding.check()
    cfg.attributes['empty_move_record'] = (record, revision, after)


def resume_empty(registry, *, script_location=None):
    """Only finish a verified unfinished empty move under the ordinary migration lock."""
    from contextlib import closing
    from storage import device_cutover as cut
    from storage.compatibility import read_compatibility_epoch
    from storage.device_migration_target import cut_epoch, device_boundary, _descendants
    from storage.lock import MigrationFileLock, migration_lock_path_for
    from storage.migrations import _script_directory, alembic_config, declared_compatibility_epoch
    from storage.registry_binding import RegistryBinding

    binding = RegistryBinding(registry)
    with MigrationFileLock(migration_lock_path_for(binding.path), timeout_seconds=0):
        binding.check()
        if binding.identity is None:
            return False  # No main to finish under this lock; only guarded admission can proceed.
        from storage.migrations import set_literal_main_option
        cfg = alembic_config(registry, binding=binding)
        if script_location is not None:
            set_literal_main_option(cfg, 'script_location', script_location)
        graph = _script_directory(cfg)
        boundary = device_boundary(graph)
        with closing(sqlite3.connect(binding.path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='state_meta' AND type='table'").fetchone() or not db.execute(
                    'SELECT 1 FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone():
                return False  # A phase observation before the lock is not an empty-move receipt.
            record = cut._phase(db)
            if record['phase'] not in ('main', 'sealed') or record['file'] is not None:
                return False
            if cut._registered(db) or any(db.execute(f'SELECT 1 FROM {cut.PREFIX}{name} LIMIT 1').fetchone()
                                          for name in MAIN_TABLES):
                return False
            old = binding.path.parent / 'mobile' / 'mobile.sqlite3'
            if not released_health_absent(binding.path) and not record.get('empty_move'):
                if not old.is_dir() or cut._absent(old, record['cut'], install=False) is not None:
                    return False
            stamps = db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
            cut._require(boundary is not None and len(stamps) == 1 and stamps[0][0] in _descendants(graph, boundary))
            revision = stamps[0][0]
            epoch = declared_compatibility_epoch(graph, {revision})
            cut._require(epoch >= cut_epoch(boundary) and read_compatibility_epoch(db) == epoch)
            cut._main_names(db)
        finish_empty(binding, (record, revision, epoch))
        return True


def finish_empty(binding, sealed):
    """Publish only witnessed absence, never open a private DB or adopt a late file."""
    from contextlib import closing
    from storage import device_cutover as cut
    from storage.compatibility import read_compatibility_epoch
    record, revision, epoch = sealed
    main = binding.path
    old = main.parent / 'mobile' / 'mobile.sqlite3'
    pair = old.parent / ('baseline-' + record['cut'])
    with closing(binding.open_writer(sqlite3.connect, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        binding.check()
        cut._main_names(db)
        cut._require(cut._phase(db) == record and not cut._registered(db) and
                     read_compatibility_epoch(db) == epoch and
                     [r[0] for r in db.execute('SELECT version_num FROM alembic_version')] == [revision])
        cut._require(record['file'] is None and not any(
            db.execute(f'SELECT 1 FROM {cut.PREFIX}{name} LIMIT 1').fetchone() for name in MAIN_TABLES))
        # Never open, move, or unlink a released file. The writer's committed
        # absence observation authorizes a main-only slice, not this late file.
        if released_health_absent(main):
            try:
                cut._require(cut._absent(old, record['cut'], retained=cut._retained(record)) is None)
            except (OSError, cut.CutoverNotReady):
                # It may have appeared after lstat, but before the exclusive
                # rename (or before _absent's own lstat). Only tolerate the
                # competing regular file, not a broken sentinel or link.
                if not stat.S_ISREG(old.lstat().st_mode):
                    raise
        elif not (old.exists() and stat.S_ISREG(old.lstat().st_mode)):
            cut._require(cut._absent(old, record['cut'], install=False) is None)
        record.update(phase='sealed', empty_move=True)
        cut._record(db, record)
        db.commit()
        cut._publish_pair(main, None, pair, record, db, binding.check)
        pair = cut._baseline(old.parent, record)
        digest = cut._verify_pair(pair, record['cut'], False, expected_manifest=record['manifest'])
        db.execute('BEGIN IMMEDIATE')
        binding.check()
        cut._require(cut._phase(db) == record and record['manifest'] == digest)
        cut._record(db, {**record, 'phase':'paired'})
        db.commit()
