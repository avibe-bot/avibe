"""Erase only the current instance's device pool, without opening Health.

The caller holds binding admission (or the sealed reset) and the existing
migration lock. Each registry stage commits before the next begins. Nothing
infers consent, a quarantine name, or a sealed generation from directory names.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import stat

from config import paths
from storage import device_cutover as cut
from storage.device_detach import Detachment, DetachUnavailable, owned_parent
from storage.lock import MigrationFileLock, migration_lock_path_for
from vibe.device_storage_state import BASELINE_KEY, RESTAGE_KEY, UNUSABLE_KEY

INTENT = 'device.storage.detach.v1'
RETIRED = 'device.storage.retired.v1:'
LAST_RESET = 'device.storage.last-reset.v1'
CLEANUP_ONLY = 'device.storage.clear-cleanup.v1'

# Positive list: browser sessions, authorization and sign-out tombstones,
# instance-address state, push subscriptions and ordinary backups are not ours.
_DEVICE_TABLES = ('device_channel_codes', 'device_channel_links', 'device_channel_link_kinds', 'device_channel_digests',
                  'device_channel_observations', 'device_health_links', 'device_health_owner_checks',
                  'device_schedule_links',
                  *reversed(cut.MAIN_TABLES), *(cut.PREFIX + t for t in reversed(cut.MAIN_TABLES)))


def _get(reg, key):
    row = reg.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?', (key,)).first()
    return json.loads(row[0]) if row else None


def _set(reg, key, record):
    reg.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) '
                        'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
                        (key, json.dumps(record, separators=(',', ':'))))


def _remove(reg, key):
    reg.exec_driver_sql('DELETE FROM state_meta WHERE key=?', (key,))


def _parent(reg):
    main = Path(reg.exec_driver_sql('PRAGMA database_list').first()[2])
    configured = paths.get_sqlite_state_path()
    if not main.samefile(configured):
        raise DetachUnavailable('Registry changed during erasure')
    return owned_parent(paths.get_state_dir(), configured)


@contextmanager
def exclude_move():
    main = paths.get_sqlite_state_path()
    owned_parent(paths.get_state_dir(), main)
    with MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0):
        yield


def begin(reg, *, reset=False):
    """Capture the exact old entry before any rename. No device rows change."""
    parent = _parent(reg)
    if not reset and _get(reg, CLEANUP_ONLY) is not None:
        return None  # Never recapture a live name during a cleanup-only replay.
    record = _get(reg, INTENT)
    item = Detachment.capture(parent) if record is None else Detachment.from_record(record)
    if not reset and item.entry_id is not None:
        # Clear promises to erase an owned directory, not merely unlink an alias.
        # Unlink/reset instead fences the old name without following it.
        if not stat.S_ISDIR(item.entry_id[2]):
            raise DetachUnavailable('Device storage is not an owned directory')
        # A directory junction is not necessarily a POSIX-style symlink. Inspect
        # the entry itself; after an interrupted rename the live name is absent.
        try:
            info = (parent / 'mobile').lstat()
        except FileNotFoundError:
            pass
        else:
            if getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
                raise DetachUnavailable('Device storage is not an owned directory')
    if record is None:
        _set(reg, INTENT, item.to_record())
    return item


def _repair_sealed_schedule(reg):
    """Restore missing sealed objects only at a known post-cut revision, under the writer."""
    from sqlalchemy import MetaData
    from sqlalchemy.schema import CreateTable
    from storage.compatibility import read_compatibility_epoch
    from storage.device_migration_target import _descendants, device_boundary
    from storage.migrations import _script_directory, alembic_config, declared_compatibility_epoch
    from storage.models import metadata

    graph = _script_directory(alembic_config(paths.get_sqlite_state_path()))
    boundary = device_boundary(graph)
    stamps = set(reg.exec_driver_sql('SELECT version_num FROM alembic_version').scalars())
    if boundary is None or len(stamps) != 1 or not stamps.issubset(_descendants(graph, boundary)):
        raise DetachUnavailable('Cannot establish the sealed registry revision')
    if read_compatibility_epoch(reg.connection.driver_connection) != declared_compatibility_epoch(graph, stamps):
        raise DetachUnavailable('Cannot establish the sealed registry epoch')
    schema = reg.exec_driver_sql('SELECT name,type,rootpage FROM main.sqlite_master').all()
    objects = {name: kind for name, kind, _ in schema}
    # Virtual tables have no root b-tree. An ordinary b-tree under a virtual
    # table's name plus '_' may be its shadow; never rebuild one. This also
    # works on SQLite releases without PRAGMA table_list.
    virtual = {name.casefold() for name, kind, page in schema if kind == 'table' and not page}
    # These are the only two tables owned in full by this erase. Rebuild
    # from the schema that the next start actually consumes: a table existing
    # by name proves nothing about its columns, keys, defaults or indexes.
    # DROP TABLE can cascade through incoming FKs; never touch another
    # owner's rows to repair our schedule. A virtual table is not ours either.
    for name in cut.MAIN_TABLES:
        sealed = cut.PREFIX + name
        if name in objects:
            raise DetachUnavailable('Ambiguous schedule namespace')
        kind = objects.get(sealed)
        if kind == 'table':
            folded = sealed.casefold()
            plain = folded not in virtual and not any(folded.startswith(v + '_') for v in virtual)
            referenced = reg.exec_driver_sql('SELECT 1 FROM sqlite_schema AS s, pragma_foreign_key_list(s.name) AS f '
                                             'WHERE s.type=\'table\' AND f."table"=? COLLATE NOCASE LIMIT 1',
                                             (sealed,)).first()
            if not plain or referenced:
                raise DetachUnavailable('Cannot replace a shared or virtual schedule object')
            reg.exec_driver_sql(f'DROP TABLE {sealed}')
        elif kind == 'view':
            reg.exec_driver_sql(f'DROP VIEW {sealed}')  # Never modify what the view selected.
        elif kind is not None:
            raise DetachUnavailable('Unrecognized sealed schedule object')
        definition = metadata.tables[name].to_metadata(MetaData(), name=sealed)
        reg.execute(CreateTable(definition))
        for index in sorted(definition.indexes, key=lambda i: i.name):
            # A retained unrelated object may own the old global index name.
            # Its index is not ours to drop or rename.
            if not reg.exec_driver_sql('SELECT 1 FROM sqlite_schema WHERE name=?', (index.name,)).first():
                index.create(reg)


def _fence(reg, item, *, clear=False):
    if Detachment.from_record(_get(reg, INTENT)) != item:
        raise DetachUnavailable('Device erase decision changed')
    parent = _parent(reg)
    # A reset can also run on a real predecessor. Never create the sealed
    # namespace there. For post-cut/partial layouts the repair independently
    # proves the exact revision and epoch before touching a schedule object.
    from storage.device_migration_target import check_connection_cut
    if clear or check_connection_cut(reg.connection.driver_connection, paths.get_sqlite_state_path()):
        _repair_sealed_schedule(reg)
    item.detach(parent)
    present = set(reg.exec_driver_sql("SELECT name FROM sqlite_schema WHERE type='table'").scalars())
    for table in _DEVICE_TABLES:
        if table in present:
            reg.exec_driver_sql(f'DELETE FROM {table}')
    # The notification gate defaults to ON if its preference is absent. Even
    # the instance owner cannot change someone else's gate. Reset only the
    # phone schedule columns, never the notification switch or its identity.
    if 'device_function_settings' in present:
        reg.exec_driver_sql('UPDATE device_function_settings SET schedule_on=1,schedule_capable=0 '
                            'WHERE schedule_on<>1 OR schedule_capable<>0')
    # These extensions also hold per-session rate limits, not just schedule
    # authority. Neither those limits nor ordinary sign-in history are ours.
    if 'device_session_extensions' in present:
        reg.exec_driver_sql('UPDATE device_session_extensions SET schedule_principal=NULL '
                            'WHERE schedule_principal IS NOT NULL')
    if 'remote_device_sessions' in present:
        reg.exec_driver_sql('UPDATE remote_device_sessions SET health_alias_hash=NULL,schedule_alias=NULL '
                            'WHERE health_alias_hash IS NOT NULL OR schedule_alias IS NOT NULL')
    reg.exec_driver_sql("DELETE FROM state_meta WHERE key GLOB 'device.health.*' OR key GLOB 'device.legacy.*' "
                        "OR key='device_channel_queue_incarnation_v1' OR key=?", (BASELINE_KEY,))
    if cut.PREFIX + cut.MAIN_TABLES[0] in present:
        # No claim about private bytes. Only an ordinary service start may stage the new generation.
        _set(reg, cut.PHASE_KEY, {'cut': secrets.token_hex(16), 'phase': 'uninspected'})
    _set(reg, RETIRED + item.token, item.to_record())
    _remove(reg, INTENT)


def fence(item, *, reset=None):
    from storage.device_channel_registry import settings_writer
    with settings_writer() as reg:
        if item is None:
            if reset is not None or _get(reg, CLEANUP_ONLY) is None:
                raise DetachUnavailable('No committed device cleanup')
            return
        _fence(reg, item, clear=reset is None)
        if reset is not None:
            _set(reg, LAST_RESET, reset)
            _remove(reg, UNUSABLE_KEY)
            _remove(reg, CLEANUP_ONLY)
            _set(reg, RESTAGE_KEY, True)
        else:
            _set(reg, CLEANUP_ONLY, item.token)
            _set(reg, UNUSABLE_KEY, True)


def cleanup(*, clear=False):
    """Clean only witnessed quarantines. Never hold the main writer during recursive I/O."""
    from storage.db import get_cached_sqlite_engine
    from storage.device_channel_registry import settings_writer
    with get_cached_sqlite_engine().connect() as reader:
        parent = _parent(reader)
        rows = reader.exec_driver_sql('SELECT key,value_json FROM state_meta WHERE key GLOB ?', (RETIRED + '*',)).all()
    for key, raw in rows:
        item = Detachment.from_record(json.loads(raw))
        if key != RETIRED + item.token:
            raise DetachUnavailable('Detached entry receipt changed')
        item.purge(parent)
        with settings_writer() as reg:
            if _parent(reg) != parent:
                raise DetachUnavailable('Detached entry parent changed')
            reg.exec_driver_sql('DELETE FROM state_meta WHERE key=? AND value_json=?', (key, raw))
    if clear:
        with settings_writer() as reg:
            if _get(reg, CLEANUP_ONLY) is None or reg.exec_driver_sql(
                    'SELECT 1 FROM state_meta WHERE key GLOB ? LIMIT 1', (RETIRED + '*',)).first():
                raise DetachUnavailable('Device cleanup is incomplete')
            _remove(reg, UNUSABLE_KEY)
            _remove(reg, CLEANUP_ONLY)
            _set(reg, RESTAGE_KEY, True)


def reset_pool(record):
    from storage.device_channel_registry import settings_writer
    from vibe.binding_admission import owns_reset_admission, reset_in_progress
    if not (record['phase'] == 'health' and owns_reset_admission() and reset_in_progress()):
        raise DetachUnavailable('No admitted reset')
    with exclude_move():
        with settings_writer() as reg:
            already_fenced = _get(reg, LAST_RESET) == record['operation']
            if not already_fenced:
                item = begin(reg, reset=True)
        if not already_fenced:
            fence(item, reset=record['operation'])
    try:
        cleanup()
    except OSError:
        pass  # Once the registry and released paths are fenced, removal can retry independently.
