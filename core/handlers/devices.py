"""Instance-side device operations. Callers pass signed request facts, not body-supplied identity."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import time

from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
from core import device_channel_contract as wire
from core.handlers.mobile_health import live_owner
from core.mobile_health_contract import MobileError, object_fields
from storage import device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_intent_path
from vibe.remote_access import device_binding


def _scope(config):
    # Only a missing marker is clean. An unreadable, dangling or malformed one
    # is not permission to use a freshly observed owner.
    try:
        reset_intent_path().lstat()
    except FileNotFoundError:
        pass
    else:
        raise MobileError('instance_not_eligible', 403)
    cloud = config.remote_access.vibe_cloud
    scope = cloud.instance_id, device_binding(config), pairing_epoch(config)
    if not all(scope) or not cloud.runtime_credentials():
        raise MobileError('instance_not_eligible', 403)
    return scope


def _enabled():
    if not device_channel_release.SHIPS_V1:
        raise MobileError('not_found', 404)


@contextmanager
def _preflight_read():
    # SQLite does not pin a physical snapshot for SELECT on a plain connection.
    # Release it before any Cloud I/O; the live writer rechecks independently.
    with get_cached_sqlite_engine().connect() as db:
        db.exec_driver_sql('BEGIN')
        yield db


@contextmanager
def _scope_write(expected):
    with config_file_lock(), get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('BEGIN IMMEDIATE')
        if expected != _scope(V2Config.load()) or registry.device_registry.binding_retired(db, expected[1]):
            raise MobileError('instance_eligibility_unavailable', 503)
        yield db


@contextmanager
def _live_transaction():
    _enabled()
    config = V2Config.load()
    expected = _scope(config)
    with _scope_write(expected) as db:
        ticket = registry.reserve_observation(db, expected[1], expected[0])
    started = time.monotonic()
    observed = live_owner(config)
    if not observed.get('owner_subject') or observed['id'] != expected[0]:
        raise MobileError('instance_not_eligible', 403)
    owner = registry.Owner(expected[1], expected[0], observed['owner_subject'], expected[2])
    # Commit the transition separately: refusing the operation must never roll it back.
    with _scope_write(expected) as db:
        accepted = registry.observe(db, owner, ticket, int(time.time()))
    if not accepted:
        # Refuse only after the observation transaction commits its revocations.
        raise MobileError('instance_eligibility_unavailable', 503)
    with _scope_write(expected) as db:
        if not registry.observation_current(db, owner, ticket) or not 0 <= time.monotonic() - started < 180:
            raise MobileError('instance_eligibility_unavailable', 503)
        yield db, owner, int(time.time())


def run_with_output(write, command, *args, **kwargs):
    """CLI adapter: write(response) renders and flushes once; do not print the return value."""
    _enabled()
    from core.handlers.device_schedule_admission import run_with_output as deliver
    return deliver(write, command, *args, **kwargs)


def invocation():
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.invocation()


def create_request(ctx, operation, args, *, device=None, wait=0):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.create_request(ctx, operation, args, device=device, wait=wait)


def list_devices(ctx):
    _enabled()
    from core.handlers.device_discovery import list_devices as discover
    return discover(ctx)


def list_items(ctx, capability, *, device=None):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.list_items(ctx, capability, device=device)


def show_request(ctx, request_id):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.show_request(ctx, request_id)


def wait_request(ctx, request_id, seconds):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.wait_request(ctx, request_id, seconds)


def cancel_request(ctx, request_id):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.cancel_request(ctx, request_id)


def cancel_item(ctx, capability, item_id, *, device=None, wait=0):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.cancel_item(ctx, capability, item_id, device=device, wait=wait)


def issue_link(viewer, instance, data):
    _enabled()
    object_fields(data, {'challenge'}, {'mode'})
    if ('mode' in data and data['mode'] != 'rotate') or not isinstance(data['challenge'], str) or not registry.TOKEN.fullmatch(data['challenge']):
        raise MobileError('invalid_payload')
    if not viewer or not viewer[1] or not viewer[3] or not instance:
        raise MobileError('instance_not_eligible', 403)
    binding, subject, _, sid = viewer
    expected = _scope(V2Config.load())
    if (instance, binding) != expected[:2]:
        raise MobileError('instance_not_eligible', 403)
    with _preflight_read() as db:
        registry.issuer(db, binding, subject, sid, int(time.time()))
    with _live_transaction() as (db, owner, now):
        if expected != (owner.instance, owner.binding, owner.pairing_epoch):
            raise MobileError('instance_not_eligible', 403)
        return registry.issue(db, owner, subject, sid, now, challenge=data['challenge'], rotate='mode' in data)


def redeem_link(data, prior):
    _enabled()
    object_fields(data, {'code', 'credential'})
    registry.digest(data['credential'])
    with _preflight_read() as db:
        registry.precheck_redeem(db, data['code'], data['credential'], prior, int(time.time()))
    with _live_transaction() as (db, owner, now):
        return registry.redeem(db, owner, data['code'], data['credential'], prior, now)


def _existing_store():
    if not mobile_store_path().is_file():
        raise MobileError('registry_unavailable', 503)
    return MobileStore(existing_only=True)


def report_manifest(token, data):
    _enabled()
    with _preflight_read() as db:
        registry.known_device(db, token, int(time.time()))
    manifest = wire.manifest(data)
    with _live_transaction() as (db, owner, now):
        row = registry.known_device(db, token, now)
        registry.require_pairing(row, owner)
        result = {'device_channel': 1, 'device_id': row['device_id'], 'link_epoch': row['epoch'],
                  'accepted_at': datetime.fromtimestamp(now, timezone.utc).isoformat()}
        if row['grant_id']:
            result.update(grant_id=row['grant_id'], history=_history(row))
        db.execute(registry.links.update().where(registry.scoped(registry.links, owner, row['device_id'], link_subject=row['subject']),
            registry.links.c.epoch == row['epoch'], registry.links.c.pairing_epoch == owner.pairing_epoch,
            registry.links.c.credential_hash == row['credential_hash']).values(
            manifest=json.dumps(manifest, separators=(',', ':')), last_seen=now))
        return result


def _history(row):
    # The Health history expansion owns its private schema and frontier. Never
    # substitute a default frontier when its storage/implementation is absent.
    try:
        from storage import mobile_health_history
    except ImportError:
        raise MobileError('registry_unavailable', 503) from None
    with _existing_store().transaction() as private:
        current = private.execute('SELECT instance_id,owner_subject,revoked_at FROM devices WHERE id=?',
                                  (row['health_device_id'],)).fetchone()
        if not current or tuple(current) != (row['instance_id'], row['subject'], None):
            raise MobileError('instance_not_eligible', 403)
        cursor, seq = mobile_health_history.progress(private, row['health_device_id'])
        return {'version': 1, 'accepted_seq': seq, **(cursor or {'from': None, 'complete': False})}
