"""Read-only eligibility for moving a device-empty registry without process handoff."""
import sqlite3
import stat
from pathlib import Path

from storage.device_cutover import MAIN_TABLES, _registered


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


def empty_at_parent(db: sqlite3.Connection, registry: Path) -> bool:
    """Called on the actual parent snapshot; missing or unreadable tables are not proof."""
    if not db.in_transaction:
        raise RuntimeError('Device-empty admission needs a physical SQLite transaction')
    return (not _registered(db)
            and not any(db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in MAIN_TABLES)
            and released_health_absent(registry))


class DeviceDataAppeared(Exception):
    """Rollback the optimistic cut and select ordinary guarded admission instead."""


def candidate(db, registry):
    from core import device_channel_release
    if not device_channel_release.SHIPS_V1 or not released_health_absent(registry):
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
    if not empty_at_parent(db, main):
        raise DeviceDataAppeared()
    for table in MAIN_TABLES:
        db.execute(f'ALTER TABLE {table} RENAME TO {cut.PREFIX}{table}')
    record = dict(cut=secrets.token_hex(16), phase='main', file=None, main_file=list(binding.identity))
    cut._record(db, record)
    advance_compatibility_epoch(conn, after)
    binding.check()
    cfg.attributes['empty_move_record'] = (record, revision, after)


def finish_empty(binding, sealed):
    """Publish only witnessed absence, never open a private DB or adopt a late file."""
    from contextlib import closing
    from storage import device_cutover as cut
    from storage.compatibility import read_compatibility_epoch
    from storage.mobile_store_file import require_directory_publication

    record, revision, epoch = sealed
    main = binding.path
    old = main.parent / 'mobile' / 'mobile.sqlite3'
    cut.ensure_private_directory(old.parent)
    require_directory_publication(old.parent)
    pair = old.parent / ('baseline-' + record['cut'])
    with closing(binding.open_writer(sqlite3.connect, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        binding.check()
        cut._main_names(db)
        cut._require(cut._phase(db) == record and not cut._registered(db) and
                     read_compatibility_epoch(db) == epoch and
                     [r[0] for r in db.execute('SELECT version_num FROM alembic_version')] == [revision])
        cut._require(released_health_absent(main) and cut._absent(old, record['cut']) is None)
        record['phase'] = 'sealed'
        cut._record(db, record)
        db.commit()
        cut._publish_pair(main, None, pair, record, db, binding.check)
        digest = cut._verify_pair(pair, record['cut'], False, expected_manifest=record['manifest'])
        db.execute('BEGIN IMMEDIATE')
        binding.check()
        cut._require(cut._phase(db) == record and record['manifest'] == digest)
        cut._record(db, {**record, 'phase':'paired'})
        db.commit()
