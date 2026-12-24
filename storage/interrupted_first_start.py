"""Post-failure evidence only. An empty observation is never authority to move a database."""
from __future__ import annotations

import json
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path

from config import paths
from storage.registry_binding import RegistryBinding


class InterruptedFirstStartError(RuntimeError):
    code = 'interrupted_first_start'

    def __init__(self, path: Path, cause: Exception):
        super().__init__(str(cause))
        self.path = path


_MISSING_INDEX = 'compatible schema is missing required index ix_message_deliveries_turn'
_INCOMPLETE_DELIVERY = (
    'pre-existing durable Message delivery tables indicate an interrupted '
    '0044 migration; incomplete: one operational table is missing'
)


def _expected_stamp(error: Exception, cfg) -> str | None:
    # Match the driver diagnosis, never the SQL statement, parameters or traceback.
    from sqlalchemy import exc

    if type(error) is exc.OperationalError and type(error.orig) is sqlite3.OperationalError:
        return {
            'duplicate column name: queue_hold_state': '20260731_0043',
            'table _alembic_tmp_show_session_events already exists': '20260731_0043',
            'table _alembic_tmp_remote_access_authorizations already exists': '20260812_0053',
            'duplicate column name: access_mode': '20260815_0054',
            'no such table: message_deliveries': '20260819_0056',
        }.get(str(error.orig))
    if type(error) is exc.NoSuchTableError:
        return {'agent_sessions': '20260804_0047', 'message_deliveries': '20260809_0049'}.get(str(error))
    if type(error) is RuntimeError:
        if str(error) == _INCOMPLETE_DELIVERY:
            return '20260731_0043'
        if str(error) == _MISSING_INDEX:
            # Only final validation notices this lost index. Alembic rolls back
            # the last step, leaving the installed head's immediate parent.
            from storage.migrations import _script_directory

            parent = _script_directory(cfg).get_revision('head').down_revision
            return parent if isinstance(parent, str) else None
    return None


def _snapshot(binding: RegistryBinding) -> tuple[int, int, int] | None:
    from storage.device_empty_move import both_siblings_absent

    path = binding.path
    if binding.original != path or path != paths.get_sqlite_state_path() or not both_siblings_absent(path):
        return None
    for suffix in ('-wal', '-shm', '-journal'):
        try:
            Path(f'{path}{suffix}').lstat()
        except FileNotFoundError:
            continue
        return None
    info = binding.check()
    if not info or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        return None
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _empty(db: sqlite3.Connection, stamp: str, *, final_validation: bool) -> bool:
    tables = set()
    for schema, name, kind, *_ in db.execute('PRAGMA table_list'):
        if schema != 'main' or name == 'sqlite_schema':
            continue
        if kind != 'table':  # Not a view, virtual table or shadow table.
            return False
        tables.add(name)
    if not {'alembic_version', 'state_meta', 'agents', 'messages', 'scopes', 'agent_runs'} <= tables:
        return False
    if [col[1] for col in db.execute('PRAGMA table_xinfo(alembic_version)')] != ['version_num']:
        return False
    if db.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall() != [(stamp,)]:
        return False
    if [col[1] for col in db.execute('PRAGMA table_xinfo(state_meta)')] != ['key', 'value_json', 'updated_at']:
        return False
    markers = db.execute('SELECT key,value_json,updated_at FROM state_meta LIMIT 5').fetchall()
    expected = {'device.storage.new-registry.v1': 'true'}
    if final_validation:
        from storage.device_cutover import PHASE_KEY, _phase

        record = _phase(db)
        if record['phase'] != 'uninspected':
            return False
        expected.update({
            'compatibility_epoch': '4', 'vault_audit_snapshot_high_water': '0', PHASE_KEY: json.dumps(record),
        })
    if len(markers) != len(expected) or {k: v for k, v, _ in markers} != expected:
        return False
    for key, _, updated_at in markers:
        # Only the two timestamp layouts written by the bootstrap migrations.
        pattern = '%Y-%m-%d %H:%M:%S' if key == 'device.storage.cut.v1' else '%Y-%m-%dT%H:%M:%S.%fZ'
        datetime.strptime(updated_at, pattern)
    for table in tables - {'alembic_version', 'state_meta'}:
        quoted = table.replace('"', '""')
        if db.execute(f'SELECT 1 FROM main."{quoted}" NOT INDEXED LIMIT 1').fetchone():
            return False
    return db.execute('PRAGMA integrity_check(1)').fetchall() == [('ok',)]


def interrupted_first_start(binding: RegistryBinding, error: Exception, cfg) -> bool:
    """Called under migration.lock. Immutable avoids recovery and even creating -shm.

    It also ignores WAL contents, so require a standalone, unchanged file on both sides.
    Outside writers do not share the lock: this is only a diagnosis of the snapshot.
    """
    try:
        stamp = _expected_stamp(error, cfg)
        if not stamp or binding.identity is None:
            return False
        before = _snapshot(binding)
        if before is None:
            return False
        with closing(sqlite3.connect(binding.path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            db.execute('BEGIN')
            if not _empty(db, stamp, final_validation=str(error) == _MISSING_INDEX):
                return False
        return before == _snapshot(binding)
    except Exception:
        # No inspection failure may replace the migration error.
        return False
