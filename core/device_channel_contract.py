"""Canonical intent and evidence shared by CLI service and native ingress."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from core.mobile_health_contract import METRICS, MobileError, metrics, object_fields, text, timezone_name, validate_result

SCHEDULE = frozenset({'alarm.create', 'alarm.cancel', 'reminder.create', 'reminder.cancel'})
HEALTH = frozenset({'health.connect', 'health.refresh'})
ALREADY_CONNECTED = 'already_connected'
_CALLBACK_REASONS = frozenset({'deadline_elapsed', 'withdrawn', 'permission_denied', 'user_denied',
                               'failed', 'expired', 'cancelled'})


def callback_facts(req):
    facts = {k: req[k] for k in ('id', 'operation', 'state')}
    reason = req['reason']
    if reason in _CALLBACK_REASONS or (req['operation'],req['state'],reason) == (
            'health.connect','canceled',ALREADY_CONNECTED):
        facts['reason'] = reason
    return facts


def manifest(body: dict) -> dict:
    object_fields(body, {'contract','app_version','os_version','timezone','capabilities'})
    if type(body['contract']) is not int or body['contract'] != 1:
        raise MobileError('contract_unsupported', 426)
    for key in ('app_version', 'os_version'):
        text(body[key], limit=80)
    timezone_name(body['timezone'])
    caps = object_fields(body['capabilities'], set(), {'alarm','reminder','health'})
    for cap, perm in caps.items():
        states = {'available'} if cap == 'health' else {'authorized','not_determined','denied','restricted'}
        if not isinstance(perm, str) or perm not in states:
            raise MobileError('invalid_payload')
    return body


def schedule_args(args, default_zone):
    object_fields(args, {'at','title'}, {'time_zone'})
    title = text(args['title']).strip()
    zone = timezone_name(args.get('time_zone', default_zone))
    tz = ZoneInfo(zone)
    try:
        raw = text(args['at'], limit=60)
        if 'T' not in raw:
            raise ValueError
        local = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if local.tzinfo is None:
            matches = set()
            for fold in (0, 1):
                utc = local.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc)
                if utc.astimezone(tz).replace(tzinfo=None) == local:
                    matches.add(utc)
            if len(matches) != 1:
                raise MobileError('ambiguous_or_nonexistent_time')
            instant = matches.pop()
        else:
            instant = local.astimezone(timezone.utc)
            if 'time_zone' in args and local.utcoffset() != instant.astimezone(tz).utcoffset():
                raise MobileError('time_zone_offset_mismatch')
    except (ValueError, OverflowError):
        raise MobileError('invalid_time') from None
    return {'title':title, 'fire_at':instant.isoformat(timespec='milliseconds').replace('+00:00','Z'), 'time_zone':zone}


def health_args(operation, args, confirmed):
    if operation == 'health.connect':
        object_fields(args,set())
        additions = [m for m in METRICS if m not in confirmed]
        return {'metrics':additions,'confirmed_metrics':[m for m in METRICS if m in confirmed]}
    object_fields(args,set(),{'metrics'})
    if not confirmed:
        raise MobileError('not_connected',409)
    requested = metrics(args.get('metrics', confirmed))
    if not set(requested) <= set(confirmed):
        raise MobileError('confirmation_required',409)
    return {'metrics':[m for m in METRICS if m in requested]}


def parse_schedule_receipt(receipt):
    """Validate the input-only grammar before an attempt lookup can disclose anything."""
    from storage.system_schedule_service import _canonical_receipt, SystemScheduleServiceError
    if (not isinstance(receipt, dict) or type(receipt.get('contract')) is not int
            or not all(isinstance(receipt.get(field), str) for field in ('kind', 'state', 'authorization'))):
        raise MobileError('invalid_receipt')
    try:
        return _canonical_receipt(receipt).payload
    except (SystemScheduleServiceError, ValueError, OverflowError):
        # ZoneInfo rejects non-relative keys; UTC normalization can overflow.
        raise MobileError('invalid_receipt') from None


def schedule_outcome(row, item, receipt):
    receipt = parse_schedule_receipt(receipt)
    op = row['operation']
    cap, verb = op.split('.')
    if (receipt['operationId'], receipt['requestId'], receipt['kind']) != (row['item_id'],row['id'],cap):
        raise MobileError('receipt_mismatch',409)
    for key, source in [('fireAt','fire_at'),('timeZone','time_zone')]:
        if receipt[key] != item[source] and not (verb == 'cancel' and receipt[key] is None):
            raise MobileError('receipt_mismatch',409)
    state = receipt['state']
    if verb == 'cancel' and state in {'scheduled','user_denied'}:
        raise MobileError('receipt_mismatch',409)
    if (receipt['error'] or {}).get('code') == 'local_state_write_failed':
        raise MobileError('recovery_required',409)
    mapped = {'scheduled':'done','cancelled':'done' if verb=='cancel' else 'canceled','permission_denied':'declined',
              'user_denied':'declined','expired':'expired'}.get(state,'failed')
    return receipt, mapped, None if mapped == 'done' else state


def health_outcome(row, args, receipt, *, recent_acked):
    # Existing value-safe result grammar includes a claim_token; the new wire carries it outside the receipt.
    object_fields(receipt,{'outcome'},{'result','error'})
    validate_result({**receipt, 'claim_token':row['lease_token']}, args['metrics'])
    if receipt['outcome']=='succeeded':
        if not recent_acked:
            raise MobileError('incomplete_window',409)
        return receipt,'done',None
    reason = receipt['error']['code']
    return receipt,'declined' if reason=='user_declined' else 'failed',reason
