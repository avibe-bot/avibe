"""Decode an individual released schedule using its writer's contract, not v1 admission."""
import json
import re

from storage import system_schedule_service as released


class Unproved(ValueError):
    """Readable rows cannot prove this item's facts. Not an I/O or schema error."""


def expect(ok):
    if not ok:
        raise Unproved()


BAD_VALUE = (ValueError, TypeError, OverflowError, RecursionError, released.SystemScheduleServiceError)
REQUEST_ID = re.compile(r'ssr_(?:[A-Za-z0-9_-]{24}|[0-9a-f]{32})')


def schedule_args(args):
    expect(set(args) == {'title', 'fire_at', 'time_zone'})
    expect(released._title(args['title']) == args['title'])
    expect(released._time_zone(args['time_zone']) == args['time_zone'])
    expect(released._iso(released._parse_instant(args['fire_at'], field='fire_at')) == args['fire_at'])


def identifier(value, name):
    expect(released._bounded_identifier(value, field=name) == value)


def receipt(row, op):
    if row['receipt_json'] is None:
        return None
    value = released._canonical_receipt(json.loads(row['receipt_json'])).payload
    expect(row['lease_token'] and row['claim_state'] == 'settled' and
           (value['requestId'], value['operationId'], value['kind']) ==
           (row['request_id'], op['operation_id'], op['kind']) and
           row['device_id'] == op['bound_device_id'])
    return value


def timeline(db, table, op):
    attempts = list(db.execute(f'SELECT * FROM {table} WHERE operation_id=? ORDER BY generation', (op['operation_id'],)))
    creates = [a for a in attempts if a['action'] == 'create']
    expect(len(creates) == 1 and creates[0]['generation'] == 1)
    for a in attempts:
        expect(a['action'] in ('create', 'cancel') and a['instance_id'] == op['instance_id'] and
               type(a['generation']) is int and 1 <= a['generation'] < 2**31 - 1 and REQUEST_ID.fullmatch(a['request_id']) and
               a['claim_state'] in ('pending', 'claimed', 'settled') and (a['claim_state'] != 'claimed' or a['lease_token']))
    return [(a, receipt(a, op)) for a in attempts]
