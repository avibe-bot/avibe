"""Device evidence v1 questions. Connections are borrowed for a single admitted role.

Only the three unfiltered private projections admit arbitrary keys as negative
lookups. For all filtered main facts first establish membership, including the
saved callback Run and destination. Never expose a generic historical SELECT.
"""
from __future__ import annotations

import sqlite3

from storage import device_legacy_schedule_evidence as values
from storage.device_evidence_domains import RUN_FIELDS


def _covered(row):
    if row is None:
        raise ValueError('outside device evidence domain')
    return row


def schedule(db, op):
    row = _covered(next(values.raw_rows(db, 'SELECT operation_id,registry_binding,registry_subject,registry_device,'
                        'registry_activity_id,schedule_probe_binding,installed,readable FROM schedule WHERE op=? AND alias IS ?',
                        (op['operation_id'],op['bound_device_id'])), None))
    if row['operation_id'] is None:
        return None, False
    if not row['readable']:
        raise ValueError('unreadable historical schedule link')  # existing item-level quarantine
    proof = values.decoded(row)
    del proof['readable']
    installed = proof.pop('installed')
    return proof, bool(installed)


def enrollment(db, instance):
    return db.execute('SELECT id,credential_hash FROM devices WHERE instance_id=? AND revoked_at IS NULL '
                      'ORDER BY created_at DESC,id LIMIT 1', (instance,)).fetchone()


def association(db, mid):
    row = _covered(db.execute('SELECT mobile_id,binding,subject,linked_at,cleanup_pending,device_id,code_hash,'
                              'readable,installed,disconnected FROM health WHERE mid=?', (mid,)).fetchone())
    if not row['readable']:
        raise sqlite3.OperationalError('unreadable historical association')
    return row if row['mobile_id'] is not None else None, bool(row['installed']), bool(row['disconnected'])


def pairing(db, code):
    return db.execute('SELECT 1 FROM pairings WHERE code_hash=? LIMIT 1', (code,)).fetchone()


def requests(db):
    # Consume only inside the borrowed context, one row at a time: a bad
    # sibling must not undo the earlier request's independently committed end.
    return db.execute('SELECT id,state,callback_run,callback_session,callback_state FROM requests ORDER BY rowid')


def _schedule_kind(kind):
    # A new family cannot inherit a negative from an existing section.
    if kind not in ('alarm','reminder'):
        raise ValueError('outside device evidence domain')


def prior_notice(db, kind, request):
    if kind == 'health':
        row = db.execute('SELECT callback_session,callback_run FROM requests WHERE id=?', (request,)).fetchone()
        return None if row is None else tuple(row)
    _schedule_kind(kind)
    return tuple(_covered(db.execute('SELECT session_id,kind FROM schedule_notice WHERE request_id=?',
                                     (request,)).fetchone()))


def destination(db, kind, request, session):
    if kind != 'health':
        _schedule_kind(kind)
    table, key = ('health_notice','callback_session') if kind=='health' else ('schedule_notice','session_id')
    row = _covered(db.execute(f'SELECT destination,status FROM {table} WHERE request_id=? AND {key} IS ?',
                              (request,session)).fetchone())
    return None if row[0] is None else (row[1],)


def runs(db, request, run):
    _covered(db.execute('SELECT 1 FROM health_notice WHERE request_id=? AND callback_run IS ? '
                        'AND callback_session IS NOT NULL', (request,run)).fetchone())
    return db.execute(f'SELECT {RUN_FIELDS} FROM callback_runs WHERE request_id=? LIMIT 2', (request,)).fetchall()
