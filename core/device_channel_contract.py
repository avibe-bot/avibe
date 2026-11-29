"""Validate the native device capability manifest."""
from core.mobile_health_contract import MobileError, object_fields, text, timezone_name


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
