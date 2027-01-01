"""Decode an individual released schedule using its writer's contract, not v1 admission."""
from contextlib import contextmanager
import json
import re


def _released():
    from storage import system_schedule_service as mod

    globals()["released"] = mod
    return mod


def _bad_value():
    value = (ValueError, TypeError, OverflowError, RecursionError, _released().SystemScheduleServiceError)
    globals()["BAD_VALUE"] = value
    return value


def __getattr__(name: str):
    if name == "released":
        return _released()
    if name == "BAD_VALUE":
        return _bad_value()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class Unproved(ValueError):
    """Readable rows cannot prove this item's facts. Not an I/O or schema error."""


def expect(ok):
    if not ok:
        raise Unproved()


REQUEST_ID = re.compile(r'ssr_(?:[A-Za-z0-9_-]{24}|[0-9a-f]{32})')


def schedule_args(args):
    rel = _released()
    expect(set(args) == {'title', 'fire_at', 'time_zone'})
    expect(rel._title(args['title']) == args['title'])
    expect(rel._time_zone(args['time_zone']) == args['time_zone'])
    expect(rel._iso(rel._parse_instant(args['fire_at'], field='fire_at')) == args['fire_at'])


def identifier(value, name):
    expect(_released()._bounded_identifier(value, field=name) == value)


class _StoredText(bytes):
    """Undecoded SQLite TEXT. A SQLite BLOB stays ordinary bytes."""


@contextmanager
def _undecoded(db):
    original = db.text_factory
    try:
        db.text_factory = _StoredText
        yield
    finally:
        db.text_factory = original


def raw_rows(db, sql, params=()):
    # Some supported sqlite3 versions materialize the first row during execute,
    # others during fetch. Never leak the factory into the caller's other SQL.
    with _undecoded(db):
        cursor = db.execute(sql, params)
    try:
        while True:
            with _undecoded(db):
                row = cursor.fetchone()
            if row is None:
                return
            yield row
    finally:
        cursor.close()


def decode(value):
    return value.decode('utf-8') if isinstance(value, _StoredText) else value


def decoded(row):
    return {key:decode(row[key]) for key in row.keys()}


def item_key(raw):
    try:
        key = decode(raw['operation_id'])
        identifier(key, 'operation_id')
        return key
    except _bad_value():
        # Stable, addressable quarantine identity in the private disposition table.
        # A BLOB never aliases a valid public (TEXT) operation ID.
        return b'invalid-operation:' + str(raw['source_rowid']).encode('ascii')


def receipt(row, op):
    if row['receipt_json'] is None:
        return None
    expect(isinstance(row['receipt_json'],str))
    value = _released()._canonical_receipt(json.loads(row['receipt_json'])).payload
    expect(row['lease_token'] and row['claim_state'] == 'settled' and
           (value['requestId'], value['operationId'], value['kind']) ==
           (row['request_id'], op['operation_id'], op['kind']) and
           row['device_id'] == op['bound_device_id'])
    expect(row['instance_id'] == op['instance_id'] and row['operation_id'] == op['operation_id'])
    for name in ('device_id', 'lease_token'):
        identifier(row[name], name)
    # record_receipt permits null schedule details only for cancellation, and
    # cannot write a create-only result onto a removal. A previously withdrawn
    # claimed create retains its cancelled terminal even if a late receipt differs.
    state = value['state']
    if row['action'] == 'create':
        expect((value['fireAt'], value['timeZone']) == (op['fire_at'], op['time_zone']))
        expect(row['terminal_state'] in (state, 'cancelled'))
    else:
        expect(row['action'] == 'cancel' and state not in ('scheduled','user_denied'))
        expect(value['fireAt'] in (None, op['fire_at']) and value['timeZone'] in (None, op['time_zone']))
        expect(row['terminal_state'] == state)
    return value


def removal_effect(attempt, receipt):
    if receipt is None:
        return 'uncertain' if attempt['lease_token'] else 'no_effect'
    if receipt['state'] == 'cancelled':
        return 'removed'
    if receipt['state'] in ('permission_denied', 'unsupported', 'expired', 'stale_context'):
        return 'no_effect'  # refused before OS removal
    return 'uncertain'  # a generic native failure does not prove the OS result


def timeline(db, table, op):
    attempts = [decoded(row) for row in raw_rows(db, f'SELECT * FROM {table} WHERE operation_id=? ORDER BY generation',
                                                 (op['operation_id'],))]
    creates = [a for a in attempts if a['action'] == 'create']
    expect(len(creates) == 1 and creates[0]['generation'] == 1)
    for a in attempts:
        expect(a['action'] in ('create', 'cancel') and a['instance_id'] == op['instance_id'] and
               type(a['generation']) is int and 1 <= a['generation'] < 2**31 - 1 and REQUEST_ID.fullmatch(a['request_id']) and
               a['claim_state'] in ('pending', 'claimed', 'settled') and (a['claim_state'] != 'claimed' or a['lease_token']))
    return [(a, receipt(a, op)) for a in attempts]
