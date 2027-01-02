"""Instance-side device operations. Callers pass signed request facts, not body-supplied identity."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import time

from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from core import device_channel_release
from core import device_channel_contract as wire
from core.handlers.mobile_health import live_owner
from core.mobile_health_contract import MobileError, metrics, object_fields, text
from storage import device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from vibe.connection_settings import suspend_elapsed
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


def require_health_instance():
    if V2Config.load().remote_access.vibe_cloud.instance_kind == 'organization':
        raise MobileError('health_unavailable_on_organization', 409)


@contextmanager
def _preflight_read():
    # SQLite does not pin a physical snapshot for SELECT on a plain connection.
    # Release it before any Cloud I/O; the live writer rechecks independently.
    with get_cached_sqlite_engine().connect() as db:
        db.exec_driver_sql('BEGIN')
        yield db


@contextmanager
def _scope_write(expected, *, callback=False, guard=None):
    from storage.background import run_update_event_transaction
    engine = get_cached_sqlite_engine()
    with config_file_lock(), (run_update_event_transaction(engine) if callback else engine.begin()) as db:
        db.exec_driver_sql('BEGIN IMMEDIATE')
        if expected != _scope(V2Config.load()) or registry.device_registry.binding_retired(db, expected[1]):
            raise MobileError('instance_eligibility_unavailable', 503)
        if guard is not None:
            guard(db, expected)
        yield db


def _live_observation(*, exact: bool = False, guard=None):
    """Commit the ordered owner observation before trying any operation."""
    _enabled()
    config = V2Config.load()
    expected = _scope(config)
    with _scope_write(expected, **({"guard": guard} if guard is not None else {})) as db:
        if exact:
            ticket, anchor = registry.reserve_observation(db, expected[1], expected[0]), None
        else:
            ticket, anchor = registry.reserve_release(db, expected[1], expected[0])
    started = suspend_elapsed()
    observed = live_owner(config)
    if not observed.get('owner_subject') or observed['id'] != expected[0]:
        raise MobileError('instance_not_eligible', 403)
    owner = registry.Owner(
        expected[1], expected[0], observed['owner_subject'], expected[2],
        observed.get('owner') or '', observed.get('name') or '',
    )
    # Commit the transition separately: refusing the operation must never roll it back.
    with _scope_write(expected, **({"guard": guard} if guard is not None else {})) as db:
        accepted = registry.observe(db, owner, ticket, int(time.time()), anchor=anchor)
    if not accepted:
        # Refuse only after the observation transaction commits its revocations.
        raise MobileError('instance_eligibility_unavailable', 503)
    return owner, (ticket, anchor), started


@contextmanager
def _observed_transaction(observation, *, callback=False, guard=None):
    owner, _, started = observation
    expected = owner.instance, owner.binding, owner.pairing_epoch
    with _scope_write(expected, callback=callback, **({"guard": guard} if guard is not None else {})) as db:
        _require_current_observation(db, observation)
        yield db, owner, int(time.time()), started


def _require_current_observation(db, observation):
    owner, (ticket, anchor), started = observation
    if not registry.observation_current(db, owner, ticket, anchor=anchor) or not 0 <= suspend_elapsed() - started < 180:
        raise MobileError('instance_eligibility_unavailable', 503)


@contextmanager
def _live_transaction(*, callback=False, exact: bool = False):
    observation = _live_observation(exact=True) if exact else _live_observation()
    with _observed_transaction(observation, callback=callback) as result:
        yield result


def run_with_output(write, command, *args, **kwargs):
    """CLI adapter: write(response) renders and flushes once; do not print the return value."""
    _enabled()
    from core.handlers.device_schedule_admission import run_with_output as deliver
    return deliver(write, command, *args, **kwargs)


def invocation():
    _enabled()
    from core.handlers import device_schedule
    from storage.device_cutover import open_paired_source
    return device_schedule.invocation(open_source=open_paired_source)


def require_ready_storage(ctx, command):
    """Report known storage unavailability only after proving this caller may learn it.

    This is not an operation grant. If a floor or scope is uncertain, let the
    original command return its own refusal (including its own envelope).
    """
    from core.handlers import device_health_service as health, device_schedule as schedule
    from vibe.binding_admission import reset_in_progress
    from vibe.device_storage_state import DeviceStorageState, recheck_state
    from vibe.internal_client import health_identity_sync

    if command not in {'health', 'alarm', 'reminder', 'request'} or reset_in_progress():
        return
    sample = health_identity_sync()  # IPC must precede both locks.
    if not isinstance(sample, dict) or sample.get('device_storage') not in ('ready', 'waiting', 'unusable'):
        return
    state = DeviceStorageState.from_health(sample)
    try:
        if command != 'health':
            schedule._caller(ctx)
        # A request's actual operation is private. Disclose nothing here to a
        # caller eligible for just one of its two possible policies.
        admission = health.admitted(ctx) if command in {'health', 'request'} else nullcontext()
        with config_file_lock(), admission, _preflight_read() as reg:
            if reset_in_progress():
                return
            if command != 'health':
                schedule._session(reg, ctx.session_id, ctx.authority, edit=True)
            if command in {'health', 'request'}:
                health._session(reg, ctx)
            instance, binding, _ = _scope(V2Config.load())
            if registry.device_registry.binding_retired(reg, binding) or (
                    ctx.authority.is_remote and ctx.authority.instance_id != instance):
                return
            state = recheck_state(state, reg)
    except MobileError:
        return  # Preserve the command's own authority, session and scope failures.
    if state.state == 'unusable':
        raise MobileError('device_storage_unusable', 503)
    if state.state == 'waiting':
        if state.restart_helps:
            details = {'reason': 'low_space'} if state.wait_reason == 'low_space' else None
            raise MobileError('device_storage_waiting', 503, details=details)
        if state.windows_unavailable():
            raise MobileError('device_storage_waiting', 503, details={'reason': 'windows_unavailable'})
        raise MobileError('private_storage_unavailable', 503)


def create_request(ctx, operation, args, *, device=None, wait=0):
    _enabled()
    from core.handlers import device_schedule
    return device_schedule.create_request(ctx, operation, args, device=device, wait=wait)


def health_people(ctx):
    _enabled()
    from core.handlers.device_health_service import people
    return people(ctx)


def health_status(ctx, *, person=None):
    _enabled()
    from core.handlers.device_health_service import status
    return status(ctx, person=person, open_source=ctx.open_source)


def health_read(ctx, names, *, period=None, start=None, end=None, by=None, max_age=None, person=None):
    _enabled()
    from core.handlers.device_health_service import read
    return read(ctx,names,period=period,start=start,end=end,by=by,max_age=max_age,person=person,open_source=ctx.open_source)


def disconnect_health(ctx, *, device=None):
    _enabled()
    from core.handlers.device_health_service import disconnect
    return disconnect(ctx,device=device,open_source=ctx.open_source)


def erase_health(ctx, *, device=None):
    _enabled()
    from core.handlers.device_health_service import erase
    return erase(ctx,device=device,open_source=ctx.open_source)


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


def issue_paired_link(viewer, instance, data):
    from storage.device_cutover import open_paired_source
    return issue_link(viewer, instance, data, open_source=open_paired_source)


def issue_link(viewer, instance, data, *, open_source=None):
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
    from storage.device_legacy_health import prepared_health_index
    from storage.device_health_source import health_serving_pending
    from storage.device_legacy_provider import serving_errors
    with serving_errors():
        with _preflight_read() as db:
            registry.issuer(db, binding, subject, sid, int(time.time()))
            selected = open_source(db) if open_source is not None else None
            may_index = selected is not None and not health_serving_pending(db)
        # Hash/borrow evidence before the writer. Only index on a live owner
        # observation and an admitted code issuance in the same transaction.
        indexing = prepared_health_index(selected) if may_index else nullcontext()
        with indexing as index, _live_transaction() as (db, owner, now, _):
            if expected != (owner.instance, owner.binding, owner.pairing_epoch):
                raise MobileError('instance_not_eligible', 403)
            if open_source is not None and open_source(db) != selected:
                raise MobileError('private_storage_unavailable', 503)
            issued = registry.issue(db, owner, subject, sid, now, challenge=data['challenge'], rotate='mode' in data)
            if index is not None and subject == owner.subject:
                # The installation code is not Health consent. Recheck any
                # retirement owed since preflight without refusing code issuance.
                if not health_serving_pending(db):
                    index(db, owner)
            return issued


def redeem_link(data, prior, *, open_source=None):
    _enabled()
    if 'device_kind' in data:
        from core.browser_tab_holds import BROWSER_DEVICE_KIND

        object_fields(data, {'code', 'device_kind', 'credential_digest'})
        if data['device_kind'] != BROWSER_DEVICE_KIND:
            raise MobileError('invalid_payload')
        if not device_channel_release.SHIPS_BROWSER_CONNECTION or device_channel_release.browser_account_channel_enabled():
            raise MobileError('not_found', 404)
        options = {'device_kind': BROWSER_DEVICE_KIND, 'digest_only': True}
        with _preflight_read() as db:
            registry.precheck_redeem(db, data['code'], data['credential_digest'], prior, int(time.time()), **options)
        with _live_transaction() as (db, owner, now, _):
            return registry.redeem(db, owner, data['code'], data['credential_digest'], prior, now, **options)
    object_fields(data, {'code', 'credential'})
    registry.digest(data['credential'])
    with _preflight_read() as db:
        code, _ = registry.precheck_redeem(db, data['code'], data['credential'], prior, int(time.time()), adoption=True)
        adoption = prior is not None and code['prior_digest'] is None
    if adoption:
        from core.handlers.device_health_transaction import live_writer
        with live_writer(open_source=open_source) as w:
            return w.adopt(data['code'], data['credential'], prior)
    with _live_transaction() as (db, owner, now, _):
        return registry.redeem(db, owner, data['code'], data['credential'], prior, now)


def _existing_store():
    if not mobile_store_path().is_file():
        raise MobileError('registry_unavailable', 503)
    return MobileStore(existing_only=True)


def report_manifest(token, data, *, open_source=None):
    _enabled()
    with _preflight_read() as db:
        registry.known_device(db, token, int(time.time()))
    from core.handlers.device_health_transaction import changed, private_writer
    from storage import mobile_health_history
    manifest = wire.manifest(data)
    w = None
    with _live_transaction() as (db, owner, now, started):
        row = registry.known_device(db, token, now)
        registry.require_pairing(row, owner)
        result = {'device_channel': 1, 'device_id': row['device_id'], 'link_epoch': row['epoch'],
                  'accepted_at': datetime.fromtimestamp(now, timezone.utc).isoformat()}
        from storage.device_health_access import closed
        if (row['grant_id'] is not None and V2Config.load().remote_access.vibe_cloud.instance_kind != 'organization'
                and not closed(db, owner, row['subject'])):
            from storage.device_health_retirement import paired
            with private_writer(db, owner, started=started, token=token, source=paired(db, open_source)) as w:
                try:
                    grant, _, _ = w.recover(token, row['grant_id'])
                except MobileError as exc:
                    if exc.code == 'grant_retired':  # registry and proposal disagree; never report an absent grant
                        raise MobileError('registry_unavailable', 503) from None
                    raise
                cursor, seq = mobile_health_history.progress(w.private, grant.mobile)
                result.update(grant_id=grant.id, history={'version': 1, 'accepted_seq': seq,
                                                          **(cursor or {'from': None, 'complete': False})})
        db.execute(registry.links.update().where(registry.scoped(registry.links, owner, row['device_id'], link_subject=row['subject']),
            registry.links.c.epoch == row['epoch'], registry.links.c.pairing_epoch == owner.pairing_epoch,
            registry.links.c.credential_hash == row['credential_hash']).values(
            manifest=json.dumps(manifest, separators=(',', ':')), **({'last_seen':now} if w is None else {})))
    if w and w.work_changed:
        changed()
    return result


def request_self_health_connect(context, viewer, *, open_source=None):
    _enabled()
    require_health_instance()
    from core.handlers import device_schedule
    from core.mobile_health_authority import require_health_authority
    require_health_authority(context)
    if not viewer or not context.is_remote or not viewer[3] or viewer[1] != context.subject:
        raise MobileError('instance_not_eligible', 403)
    with _preflight_read() as db:
        device_id = registry.issuer(db, viewer[0], viewer[1], viewer[3], int(time.time()))['device_id']

    def check_issuer(reg, now):
        if registry.issuer(reg, viewer[0], viewer[1], viewer[3], now)['device_id'] != device_id:
            raise MobileError('instance_not_eligible', 403)

    ctx = device_schedule.Invocation(session_id=None, authority=context, open_source=open_source)
    return device_schedule.create_request(
        ctx, 'health.connect', {}, device=device_id, wait=0, reuse_open=True, check_device=check_issuer,
    )


def issue_health_approval(context, viewer, data, *, open_source=None):
    _enabled()
    require_health_instance()
    from core.handlers.device_health_transaction import live_writer
    from core.mobile_health_authority import require_health_authority, require_health_owner
    object_fields(data, {'id', 'metrics', 'display_id'})
    text(data['id']); metrics(data['metrics'])
    if not registry.usable_epoch(data['display_id']):
        raise MobileError('invalid_payload')
    require_health_authority(context)
    if not viewer or not context.is_remote or not viewer[3] or viewer[1] != context.subject:
        raise MobileError('instance_not_eligible', 403)
    require_health_owner(context, 'connect')  # also a request that was open before this rule
    with _preflight_read() as db:
        registry.issuer(db, viewer[0], viewer[1], viewer[3], int(time.time()))
    with live_writer(open_source=open_source, new_health_work=True) as w:
        return w.approve(context, viewer, data['id'], data['metrics'], data['display_id'])


def consume_health_consent(token, data, *, open_source=None):
    _enabled()
    require_health_instance()
    from core.handlers.device_health_transaction import live_writer
    from core.handlers.device_schedule import _lease_input
    from storage.device_health_consent import precheck_consent
    object_fields(data, {'id', 'lease_token', 'metrics', 'approval'})
    text(data['id']); metrics(data['metrics']); _lease_input(data['lease_token'])
    with _preflight_read() as db:
        precheck_consent(db, token, data['approval'], int(time.time()))
    with live_writer(token=token, open_source=open_source, new_health_work=True) as w:
        return w.consume(token, data['id'], data['lease_token'], data['metrics'], data['approval'])


def upload_health_days(token, data, *, open_source=None, on_link=None):
    _enabled()
    require_health_instance()
    from core.handlers.device_health_transaction import live_writer
    with _preflight_read() as db:
        link = registry.known_device(db, token, int(time.time()))
        if on_link is not None:
            on_link(link)
    with live_writer(token=token, upload=data, open_source=open_source, new_health_work=True) as w:
        return w.upload(token, data)
