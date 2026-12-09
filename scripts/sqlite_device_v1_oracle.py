"""Independent format-v1 row oracle for the released, populated proof fixture.

Read the original, unsealed names before launching the candidate. Compare
SQLite storage types and row multiplicities, not the extractor's ordering,
queries, schema registry or receipt. Malformed UTF-8 is not fixture data.
"""
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3


# Fixed on-disk layout: section -> (columns, index columns).
LAYOUT = {
    'main': {
        'schedule': ('op,alias,installed,operation_id,registry_binding,registry_subject,registry_device,'
                     'registry_activity_id,schedule_probe_binding,readable', 'op'),
        'schedule_notice': ('request_id,operation_id,session_id,kind,destination,status', 'request_id'),
        'health': ('mid,mobile_id,binding,subject,device_id,linked_at,cleanup_pending,code_hash,'
                   'readable,installed,disconnected', 'mid'),
        'health_notice': ('request_id,callback_run,callback_session,destination,status', 'request_id'),
        'callback_runs': ('request_id,id,run_type,source_kind,source_actor,session_id', 'request_id'),
    },
    'private': {
        'devices': ('id,instance_id,credential_hash,revoked_at,created_at', 'instance_id,created_at DESC,id'),
        'pairings': ('code_hash', 'code_hash'),
        'requests': ('id,state,callback_run,callback_session,callback_state', 'id'),
    },
}


def _released_main(db, phones, requests):
    def one(sql, args, width):
        rows = db.execute(sql, args).fetchall()
        if len(rows) > 1:
            raise RuntimeError('Non-unique released device fixture key')
        return rows[0] if rows else (None,) * width

    def installed(binding, subject, device, *, schedule=None):
        sql = ("SELECT schedule_alias FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
               "AND kind='iphone_app' AND identity_source='installation'")
        rows = db.execute(sql, (binding, subject, device)).fetchall()
        return int(bool(rows) if schedule is None else (schedule,) in rows)

    def session(key):
        return one('SELECT id,status FROM agent_sessions WHERE id=?', (key,), 2)

    schedule, schedule_notice, health, health_notice, runs = [], [], [], [], []
    operations = {}
    for key, alias, dest, kind in db.execute('SELECT operation_id,bound_device_id,session_id,kind FROM system_schedule_operations'):
        operations[key] = (key, dest, kind)
        # Verify all visible TEXT is readable via SELECT *, rather than borrowing
        # the candidate's dynamically generated row-readability predicate.
        db.row_factory = sqlite3.Row
        try:
            row = db.execute('SELECT * FROM device_schedule_links WHERE operation_id=?', (key,)).fetchone()
            if row is not None:
                tuple(row)
                link = tuple(row[name] for name in ('operation_id', 'registry_binding', 'registry_subject', 'registry_device',
                                                    'registry_activity_id', 'schedule_probe_binding'))
            else:
                link = (None,) * 6
        finally:
            db.row_factory = None
        schedule.append((key, alias, installed(*link[1:4], schedule=alias) if alias is not None else 0, *link, 1))
    for req, op in db.execute('SELECT request_id,operation_id FROM system_schedule_attempts'):
        link = operations.get(op, (None, None, None))
        schedule_notice.append((req, *link, *session(link[1])))
    for mid, *_ in phones:
        db.row_factory = sqlite3.Row
        try:
            row = db.execute('SELECT * FROM device_health_links WHERE mobile_id=?', (mid,)).fetchone()
            if row is not None:
                tuple(row)
                link = tuple(row[name] for name in ('mobile_id', 'binding', 'subject', 'device_id', 'linked_at',
                                                    'cleanup_pending', 'code_hash'))
            else:
                link = (None,) * 7
        finally:
            db.row_factory = None
        marker = db.execute('SELECT 1 FROM state_meta WHERE key=?', ('device.health.disconnect.' + mid,)).fetchone()
        health.append((mid, *link, 1, installed(*link[1:4]), int(marker is not None)))
    for req, _, run, dest, _ in requests:
        health_notice.append((req, run, dest, *session(dest)))
        if dest is not None:
            rows = db.execute('SELECT id,run_type,source_kind,source_actor,session_id FROM agent_runs '
                              'WHERE id=? OR (source_kind=? AND source_actor=?)', (run, 'callback', f'mobile:{req}'))
            runs.extend((req, *row) for row in rows)
    return dict(schedule=schedule, schedule_notice=schedule_notice, health=health, health_notice=health_notice,
                callback_runs=runs)


def released_rows(main: Path, private: Path, paired_device: str) -> dict:
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        private_rows = {
            'devices': db.execute('SELECT id,instance_id,credential_hash,revoked_at,created_at FROM devices').fetchall(),
            'pairings': db.execute('SELECT code_hash FROM pairings').fetchall(),
            'requests': db.execute('SELECT id,state,callback_run,callback_session,callback_state FROM requests').fetchall(),
        }
    if not any(row[0] == paired_device and row[3] is None for row in private_rows['devices']) or not private_rows['requests']:
        raise RuntimeError('Projection comparison requires the released live phone and request rows')
    with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        return {'main': _released_main(db, private_rows['devices'], private_rows['requests']), 'private': private_rows}


def _typed_rows(rows):
    return Counter(tuple((type(value), value) for value in row) for row in rows)


class MissingProjectionRow(RuntimeError):
    pass


def _verify_rows(db, role, sections):
    layout = LAYOUT[role]
    expected = {(kind, name, sql) for section, (columns, index) in layout.items()
                for kind, name, sql in [('table', section, f'CREATE TABLE {section}({columns})'),
                                        ('index', f'idx_{section}', f'CREATE INDEX idx_{section} ON {section}({index})')]}
    if sections.keys() != layout.keys() or set(db.execute('SELECT type,name,sql FROM sqlite_schema')) != expected:
        raise RuntimeError(f'{role} projection does not match the independent format-v1 layout')
    for section, (columns, _) in layout.items():
        if _typed_rows(db.execute(f'SELECT {columns} FROM {section}')) != _typed_rows(sections[section]):
            raise MissingProjectionRow(f'{role} projection dropped or changed released rows in {section}')


def verify_rows(image: Path, role: str, sections: dict, *, omit_device: str | None = None) -> None:
    with closing(sqlite3.connect(image.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        _verify_rows(db, role, sections)
        if omit_device is not None:
            # Run the control against an in-memory mutation of the real small
            # image, never against the cut home or the committed projection.
            with closing(sqlite3.connect(':memory:')) as control:
                db.backup(control)
                if control.execute('DELETE FROM devices WHERE id=?', (omit_device,)).rowcount != 1:
                    raise RuntimeError('Projection omission control did not remove exactly one paired device')
                try:
                    _verify_rows(control, role, sections)
                except MissingProjectionRow:
                    return
                raise RuntimeError('Projection oracle accepted a missing paired device')
