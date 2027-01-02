"""Schedule commands and native receipts share one owner, registry and private-store fence."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
import re
import secrets
import threading
import time

from typing import TYPE_CHECKING

from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from storage.device_cutover import SealedSource

from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from core import device_channel_contract as wire, device_poll_wake
from core.handlers.device_schedule_admission import Admission, AcceptedReceipt, EvidenceRefusal, LeaseDeadline, checked, command_output, selected_link
from core.mobile_health_contract import HeldPollStillLocked, MobileError, PairedSourceLocked, at_field, integer, object_fields, text
from storage import device_channel_registry as links, device_request_store as queue, workbench_sessions_service as sessions
from storage.browser_account_links import BROWSER_DEVICE_ID_PREFIX
from storage.resource_access_service import metadata_with_resource_user_context
from storage import device_legacy_attach as legacy
from storage.device_legacy_provider import serving_errors, serving_resolver
from storage import mobile_read_proof
from storage.db import get_cached_sqlite_engine
from storage.lock import MigrationFileLock, probe_lock_holder, remove_unheld_lock, try_shared_file_lease
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import device_function_settings as settings, state_meta
from vibe.connection_settings import suspend_elapsed
from vibe.authorization import AuthorizationContext, current_invocation_authority, instance_owner_context


@dataclass(frozen=True)
class Invocation:
    session_id: str | None
    authority: AuthorizationContext
    # A resolver, not a cached selection. Re-run it inside each releasing transaction.
    open_source: Callable[[Connection], SealedSource] | None = None


def invocation(*, open_source=None):
    authority = current_invocation_authority()
    return Invocation(os.environ.get('AVIBE_SESSION_ID') or None,
                      instance_owner_context() if authority is None else authority, open_source)


def _caller(ctx):
    active = current_invocation_authority()
    if not isinstance(ctx, Invocation) or (active is not None and active != ctx.authority) or not ctx.authority.has_role('member'):
        raise MobileError('instance_access_forbidden', 403)
    if ctx.authority.is_remote and not (ctx.authority.subject and ctx.authority.instance_id):
        raise MobileError('instance_access_forbidden', 403)
    return ctx.authority


def _session(db, sid, authority, *, edit=False):
    if sid is None:
        return
    try:
        getter = sessions.require_session_chat_access if edit else sessions.get_active_session
        getter(db, sid, authorization_context=authority)
    except (LookupError, PermissionError):
        raise MobileError('session_not_found', 404) from None


def acting_subject(caller, owner):
    return caller.subject if caller.is_remote else owner.subject


def _local_links(db, instance, binding, pairing, now, *, subject=None, browsers=False):
    """The linked phones, or the linked browsers: a browser sets no alarm and syncs no Health, so it never counts as a phone."""
    c = links.links.c
    browser = c.device_id.startswith(BROWSER_DEVICE_ID_PREFIX, autoescape=True)
    scope = ((c.instance_id == instance) & (c.binding == binding) & (c.pairing_epoch == pairing)
             & c.credential_hash.is_not(None) & (browser if browsers else ~browser))
    if subject is not None:
        scope &= c.subject == subject
    return [r for r in links.read_links(db, scope, now) if r['link_state'] in ('usable', 'indeterminate')]


def _rows(db, owner, now, *, subject):
    return _local_links(db, owner.instance, owner.binding, owner.pairing_epoch, now, subject=subject)


def _usable(row, now):
    return row['link_state'] == 'usable'


def _used(row):
    if row['link_state'] != 'usable':
        raise MobileError('instance_eligibility_unavailable', 503)
    return selected_link(row, row['last_seen'] + links.IDLE)


_QUEUE_KEY = 'device_channel_queue_incarnation_v1'


def _incarnation(db):
    return db.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _QUEUE_KEY))


def _command_scope():
    from core.handlers.devices import _scope
    return _scope(V2Config.load())


class _NoAccountLink(MobileError):
    def __init__(self):
        super().__init__('device_unavailable', 409)


@contextmanager
def _release(*, ctx=None, token=None, existing_queue=False, registry_write=False, registry_only=False, prepared=False, selected=None, callback=False, attachment=None, admission=None, receipt=None, open_source=None, first_work=None, allow_empty=False):
    from core.handlers.devices import _enabled, _scope
    _enabled()
    auth = _caller(ctx) if token is None else None
    if ctx is not None and open_source is None:
        open_source = ctx.open_source
    open_source = serving_resolver(open_source)
    # A local refusal discloses signed registry facts. Pin Session ACL, link
    # absence and any signed-device projection to one physical read snapshot.
    with config_file_lock(), get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('BEGIN')
        if token is not None:
            links.known_device(db, token, int(time.time()))
        else:
            _session(db, ctx.session_id, auth, edit=True)
            instance, binding, pairing = _command_scope()
            if (links.device_registry.binding_retired(db, binding) or
                    (auth.is_remote and auth.instance_id != instance)):
                raise MobileError('instance_access_forbidden', 403)
            local = _local_links(db, instance, binding, pairing, int(time.time()),
                                 subject=auth.subject if auth.is_remote else None)
            if not local:
                if selected and auth.is_remote and auth.is_instance_owner:
                    from core.handlers.device_discovery import refuse_unlinked
                    refuse_unlinked(db, binding, auth.subject, selected)
                if auth.is_remote:
                    raise _NoAccountLink()
                raise MobileError('device_unavailable', 409)
        initialize = (not registry_only and not existing_queue and _incarnation(db) is None and
                      (open_source is None or first_work is not None))
    if initialize:
        # Establish the independent witness BEFORE admitting any request. A crash
        # after private initialization but before the registry commit admits no work.
        with _release(ctx=ctx, token=token, registry_only=True, registry_write=True,
                      open_source=open_source) as (registry, _, owner, stamp, _):
            if _incarnation(registry) is None:
                # Only an admitted create may materialize a queue. In particular,
                # an unknown or foreign target must not create private state.
                if first_work is not None:
                    cap, args = first_work
                    _, canonical = _select_args(registry, owner, stamp, selected, cap, args, auth)
                    queue.new_deadline(cap + '.create', canonical, time.time())
                if open_source is None:
                    store = MobileStore()
                else:
                    source = open_source(registry)
                    legacy.require_empty_queue(registry, source, initializing=True)
                    store = source.mobile_store(create=True)
                identity = queue.install(store)
                registry.execute(state_meta.insert().values(key=_QUEUE_KEY, value_json=json.dumps(identity),
                                                           updated_at=queue._instant(stamp)))
    if not prepared:
        hint = mobile_read_proof.prepare_schedule_proof()
        if not hint:
            stage = 'precheck_no_witness' if hint is None else 'precheck_refresh_failed'
            raise MobileError('instance_eligibility_unavailable', 503, details={'stage': stage})
    engine = get_cached_sqlite_engine()
    if callback:
        from storage.background import run_update_event_transaction
        transaction = run_update_event_transaction(engine)
    else:
        transaction = engine.begin()
    with (serving_errors() if open_source is not None else nullcontext()), config_file_lock(), transaction as db:
        config = V2Config.load()
        instance, binding, pairing = _scope(config)
        db.exec_driver_sql('BEGIN IMMEDIATE' if registry_write or not registry_only else 'BEGIN')
        started = suspend_elapsed()
        proof = mobile_read_proof.validate_schedule_proof_locked(config, db)
        if not proof or (proof.instance_id, proof.binding, proof.pairing_epoch) != (instance, binding, pairing) or not (
                proof.owner_subject and 0 <= proof.age_seconds < 180):
            raise MobileError('instance_eligibility_unavailable', 503, details={'stage': 'locked_proof_unavailable'})
        owner = links.Owner(binding, instance, proof.owner_subject, pairing)
        admission = admission or Admission()
        now = time.time()
        row = None
        if token is not None:
            row = links.known_device(db, token, now)
            links.require_pairing(row, owner)
            admission.bearer_until = links.require_idle_cutoff(row['last_seen'], now)
        else:
            if auth.is_remote and auth.instance_id != owner.instance:
                raise MobileError('instance_access_forbidden', 403)
            _session(db, ctx.session_id, auth, edit=True)
        def confirm(attachment=None):
            return admission.decide(wall=time.time, monotonic=suspend_elapsed, proof=proof,
                                    started=started, attachment=attachment)

        if registry_only:
            with admission.bind():
                yield db, None, owner, now, row
            confirm()
            return
        marker = _incarnation(db)
        if marker is None:
            if open_source is not None and allow_empty:
                legacy.require_empty_queue(db, open_source(db))
                with admission.bind():
                    try:
                        yield db, None, owner, confirm(), row
                    finally:
                        admitted_at = confirm(attachment)
                if row is not None and admission.empty_poll_replied:
                    _refresh_link_activity(db, owner, row, admitted_at)
                return
            raise MobileError('private_storage_unavailable', 503)
        store = open_source(db).mobile_store() if open_source is not None else MobileStore(existing_only=True)
        with (ExitStack() as commit_guard, admission.bind(),
              store.transaction(exclusive=True, before_commit=receipt.attempting_commit if receipt else None,
                                after_commit=receipt.committed if receipt else None) as private):
            queue.require_incarnation(private, json.loads(marker))
            stamp = confirm()
            # The outer writers own both snapshots. Neither inner release commits.
            # No network or callback publication is allowed inside this boundary.
            main_operation = db.begin_nested()
            private.execute('SAVEPOINT channel_operation')
            try:
                yield db, private, owner, stamp, row
            except EvidenceRefusal as refusal:
                # Roll back both inner operations without ending either outer
                # transaction. Do not query from a closed SQLAlchemy context.
                private.execute('ROLLBACK TO channel_operation')
                private.execute('RELEASE channel_operation')
                main_operation.rollback()
                if receipt is not None:
                    receipt.pending = None
                admission.idle_from = admission.idle_until = admission.first_deadline = admission.push_deadline = None
                try:
                    refusal.predicate()
                except MobileError as restored:
                    confirm(attachment)
                    raise restored from None
                raise MobileError('instance_eligibility_unavailable', 503) from None
            else:
                private.execute('RELEASE channel_operation')
                main_operation.commit()
            # BEGIN EXCLUSIVE acquired the rollback-journal commit lock before
            # selection. Hold the attachment mutex from the last check through
            # the private COMMIT. Detach cannot pass this admission in between.
            if attachment is not None:
                commit_guard.enter_context(attachment.guard)
                if attachment.is_set():
                    raise MobileError('poll_detached', 409)
            admitted_at = confirm(attachment)
            if row is not None:
                _refresh_link_activity(db, owner, row, admitted_at)


def _refresh_link_activity(db, owner, row, admitted_at):
    db.execute(links.links.update().where(_link_key(owner, row),
        links.links.c.credential_hash == row['credential_hash']).values(last_seen=int(admitted_at)))


def _link_key(owner, row):
    return (links.scoped(links.links, owner, row['device_id'], link_subject=row['subject']) & (links.links.c.epoch == row['epoch']) &
            (links.links.c.pairing_epoch == owner.pairing_epoch))


def _check_for(row):
    def check(predicate):
        def scoped():
            _used(row)
            return predicate()
        return checked(scoped)
    return check


def _target(row):
    return queue.Target(row['epoch'], row['device_id'], row['display_name'] or 'iPhone',row['instance_id'],row['subject'],row['grant_revision'],row['binding'])


def _on(db, row):
    return db.scalar(select(settings.c.schedule_on).where(settings.c.binding == row['binding'],
        settings.c.subject == row['subject'],settings.c.device_id == row['device_id'])) != 0


def _wait_bound(seconds):
    if type(seconds) not in (int, float) or not 0 <= seconds <= 300:
        raise MobileError('invalid_wait')
    return time.monotonic() + seconds if seconds > 0 else None


class PollAttachment:
    """A request-scoped OS handle. A disconnect or worker death withdraws presence."""
    def __init__(self):
        self.guard = threading.Lock()
        self.detached = threading.Event()
        self.handle = None

    def is_set(self):
        return self.detached.is_set()

    def attach(self, path):
        with self.guard:
            if self.is_set():
                return False
            self.handle = try_shared_file_lease(path)
            return self.handle is not None

    def signal(self):
        # Visible immediately even if every worker is occupied by a held poll.
        self.detached.set()
        device_poll_wake.detached()

    def set(self):
        self.signal()
        with self.guard:
            if self.handle is not None:
                self.handle.close()
                self.handle = None


def _poll_path(poll):
    return mobile_store_path().parent / 'polls' / (poll.split(':')[1]+'.lock')


def present(row, operation, now):
    poll = row['poll_id'] or ''
    return bool(re.fullmatch(r'(all|remove):[0-9a-f]{32}', poll) and (row['poll_until'] or 0) > now and
                (poll.startswith('all:') or operation.endswith('.cancel')) and probe_lock_holder(_poll_path(poll)) == 'held')


def _reserve_wait(stack, private, row, request, ctx, until):
    if (until is None or request['session_id'] != ctx.session_id or request['waiter']
            or request['continuation'] not in ('none', 'pending')):
        return None
    left = max(0, until - time.monotonic())
    if request['state'] in queue.PENDING:
        if not left or not present(row, request['operation'], time.time()):
            return None
    elif command_output() is None or request['continuation'] != 'pending':
        # An already-terminal result needs no phone presence, but only its
        # origin's real output writer may take an outstanding continuation.
        return None
    waiter = secrets.token_hex(16)
    path = mobile_store_path().parent / 'waiters' / (waiter + '.lock')
    stack.callback(remove_unheld_lock, path)
    stack.enter_context(MigrationFileLock(path, timeout_seconds=0))
    queue.update_request(private, request, 'waiter=?,waiter_until=?', (waiter, time.time() + left))
    return waiter


_wait_sleep = time.sleep


def _finish_wait(ctx, rid, waiter, until, *, status_only=False):
    from core.handlers.device_health_commands import stored
    output = command_output()
    while True:
        with stored(ctx,rid) as (db, private, owner, now, _, req):
            terminal = req['state'] not in queue.PENDING
            remaining = until - time.monotonic()
            if terminal or remaining <= 0 or waiter != req['waiter']:
                public = queue.public(req)
                if req['operation'] in ('alarm.create', 'reminder.create'):
                    item = queue.find_item(private, req['item_id'], instance=req['instance_id'], subject=req['subject'],
                                           device_id=req['device_id'], epoch=req['epoch'])
                    public = queue.with_item_state(public, item)
                response = {'request': AcceptedReceipt.facts(public) if status_only else public}
                if not (terminal and output is not None and waiter == req['waiter']
                        and req['session_id'] == ctx.session_id and req['continuation'] == 'pending'):
                    queue.update_request(private, req, 'waiter=NULL,waiter_until=NULL', guard='waiter=?', guard_args=(waiter,))
                    return response
                written_request = req
                break
        _wait_sleep(min(0.2, remaining))
    # Keep the waiter file lease, not either DB transaction, across the actual
    # write and flush. Recovery can take the obligation as soon as this process dies.
    output.deliver(response)
    try:
        with stored(ctx,rid) as (db, private, owner, now, _, req):
            if req['session_id'] == ctx.session_id and req['state'] == response['request']['state']:
                queue.update_request(private, written_request, "continuation='consumed',waiter=NULL,waiter_until=NULL",
                                     guard="waiter=? AND continuation='pending'", guard_args=(waiter,))
    except Exception:
        # Output already succeeded. If consumption did not, recovery still owes a Run.
        pass
    return response


def wait_request(ctx, request_id, seconds):
    from core.handlers.device_health_commands import stored
    until = _wait_bound(seconds)
    with ExitStack() as stack:
        with stored(ctx,request_id) as (db, private, owner, now, row, req):
            waiter = _reserve_wait(stack, private, row, req, ctx, until)
            if waiter is None:
                return {'request': queue.public(req)}
        return _finish_wait(ctx, request_id, waiter, until)


def create_request(ctx, operation, args, *, device=None, wait=0, reuse_open=False, check_device=None):
    if operation in wire.HEALTH:
        from functools import partial
        from core.handlers.device_health_commands import create_command
        return AcceptedReceipt.run(
            partial(create_command, reuse_open=reuse_open, check_device=check_device),
            ctx, operation, args, device, _wait_bound(wait),
        )
    return AcceptedReceipt.run(_create_command, ctx, operation, args, device, _wait_bound(wait))


def _create_command(receipt, ctx, operation, args, device, until):
    with ExitStack() as stack:
        req, waiter = _create_schedule(stack, ctx, operation, args, device, until, receipt)
        return receipt.observed(_follow_up(ctx, req, waiter, until))


def _follow_up(ctx, request, waiter, until, *, status_only=False, observation=None):
    _schedule_changed()
    if waiter:
        return _finish_wait(ctx, request['id'], waiter, until, status_only=status_only)
    return _after_enqueue(ctx, request, observation=observation) if observation else _after_enqueue(ctx, request)

def _schedule_changed():
    from core.handlers.device_schedule_recovery import changed
    changed()


def _encryption_target(sub):
    return tuple(sub[k] for k in ('id','_delivery_generation','user_key','endpoint','auth','p256dh'))


def _after_enqueue(ctx, request, *, observation=None):
    if request['state'] not in queue.PENDING or request['notified'] or request['operation'] == 'health.refresh':
        return {'request': request}
    from core.web_push import send_web_push, serialize_notification_payload
    from storage.device_push_registry import exact_native_target
    from vibe.i18n import t

    health = request['operation'] == 'health.connect'
    live = observation

    @contextmanager
    def release(*, handoff=None):
        nonlocal live
        if not health:
            with _release(ctx=ctx, existing_queue=True, prepared=handoff is not None, admission=handoff) as (db, private, owner, now, _):
                row, req = _stored_schedule(private,db,owner,now,request['id'],
                                            subject=acting_subject(ctx.authority, owner))
                yield db, private, owner, now, row, req
            return
        from core.handlers.device_health_commands import alert_release
        with alert_release(ctx,request['id'],live) as (db,private,owner,now,row,req,observation):
            live = observation
            yield db, private, owner, now, row, req
            if handoff is not None:
                handoff.ttl = int(req['deadline'] - time.time())
                if handoff.ttl <= 0:
                    raise MobileError('push_delivery_unavailable',409)

    def deliverable(db, owner, row, req):
        if health:
            from core.handlers.device_native_delivery import _eligible
            return req['operation'] == 'health.connect' and req['grant_revision'] == row['grant_revision'] and _eligible(db,row,req)
        return _deliverable(db,owner,row,req)

    # Re-read disclosure facts under the operation's admission, not from enqueue.
    with release() as (db, private, owner, now, row, req):
        if (req['state'] not in queue.PENDING or req['lease_token'] or req['alert_reserved']
                or req['deadline'] <= now or present(row, req['operation'], now)
                or not deliverable(db, owner, row, req)):
            return {'request': queue.public(req)}
        sub = exact_native_target(db, owner.binding, row['subject'], row['device_id'])
        if sub is None:
            return {'request': queue.public(req)}
        private.execute('DELETE FROM channel_pushes WHERE at<=?', (now - 3600,))
        if private.execute('SELECT count(*) FROM channel_pushes WHERE device_id=?', (row['device_id'],)).fetchone()[0] >= 12:
            return {'request': queue.public(req)}
        private.execute('INSERT INTO channel_pushes(device_id,at) VALUES(?,?)', (row['device_id'], now))
        queue.update_request(private, req, 'alert_reserved=1')
        reserved_target = (row['epoch'], row['credential_hash'], _encryption_target(sub))
    # The reservation commit may block. It prevents duplicate sends; it is not
    # permission to disclose the title. Prepare again without holding any lock.
    with release() as (db, private, owner, now, row, req):
        sub = exact_native_target(db, owner.binding, row['subject'], row['device_id'])
        if (sub is None or (row['epoch'], row['credential_hash'], _encryption_target(sub)) != reserved_target
                or req['state'] not in queue.PENDING or req['lease_token'] or not req['alert_reserved']
                or req['deadline'] <= now or present(row, req['operation'], now)
                or not deliverable(db, owner, row, req)):
            return {'request': queue.public(req)}
        payload = dict(kind='device.request', operation=req['operation'], request_id=req['id'],
                       device_id=row['device_id'], link_epoch=row['epoch'], instance_id=owner.instance,
                       expires_at=queue._instant(req['deadline']), tag='device:' + req['id'])
        if not health:
            payload.update(title='Avibe', body=t('mobile.health.notificationBody', getattr(V2Config.load(), 'language', 'en')))
        if req['operation'].endswith('.create'):
            args = json.loads(req['args'])
            payload['intent'] = dict(kind=req['operation'].split('.')[0], title=args['title'], fire_at=args['fire_at'],
                                     time_zone=args['time_zone'], session_id=req['session_id'], instance_id=owner.instance,
                                     link_epoch=row['epoch'])
        try:
            encoded = serialize_notification_payload(payload)
        except ValueError:
            return {'request': queue.public(req)}
        intent_facts = (req['operation'], req['args'], req['session_id'], req['deadline'])
        push_request = req

    # Only the bounded proof fetch happens here, outside transport/config/DB locks.
    # The transport receives no title until it calls admit at its local handoff.
    def admit():
        admission = Admission()
        from vibe.binding_health import member_push_held
        with release(handoff=admission) as (db, private, owner, now, row, req):
            # An organization's recorded owner is also a remote principal.
            if member_push_held(epoch=owner.pairing_epoch) and (
                row['subject'] != owner.subject or V2Config.load().remote_access.vibe_cloud.instance_kind != 'personal'
            ):
                raise MobileError('push_delivery_unavailable', 409)
            target = exact_native_target(db, owner.binding, row['subject'], row['device_id'])
            admission.push_deadline = req['deadline']
            if (not target or (row['epoch'], row['credential_hash'], _encryption_target(target)) != reserved_target
                    or (req['operation'], req['args'], req['session_id'], req['deadline']) != intent_facts
                    or req['state'] not in queue.PENDING or req['lease_token'] or not req['alert_reserved']
                    or present(row, req['operation'], now) or not deliverable(db, owner, row, req)):
                raise MobileError('push_delivery_unavailable', 409)
        return encoded, admission.ttl

    if health or mobile_read_proof.prepare_schedule_proof():
        try:
            send_web_push(subscription=sub, payload=None, admit_payload=admit)
        except Exception:
            # Unknown delivery is not acceptance; never duplicate an attempted alert.
            pass
        else:
            try:
                with release() as (db, private, owner, now, row, req):
                    queue.update_request(private, push_request, 'notified=1')
                    return {'request': {**queue.public(req), 'notified': True}}
            except Exception:
                return {'request':{**AcceptedReceipt.facts(request), 'notified':True}}
    return show_request(ctx, request['id'])


def _create_schedule(stack, ctx, operation, args, device, until, receipt):
    if operation not in {'alarm.create','reminder.create'}:
        raise MobileError('invalid_operation')
    cap = operation.split('.')[0]
    with _release(ctx=ctx, selected=device, receipt=receipt, first_work=(cap,args)) as (db, private, owner, now, _):
        row, canonical = checked(lambda: _select_args(db, owner, now, device, cap, args, ctx.authority))
        legacy.publish(db, private, owner, row, now)
        request, _ = queue.create(private, _target(row), operation, canonical, ctx.session_id, now, check=_check_for(row), metadata=metadata_with_resource_user_context(None, ctx.authority))
        public = queue.public(request)
        receipt.stage({'request':public})
        return public, _reserve_wait(stack, private, row, request, ctx, until)


def _select_args(db, owner, now, device, capability, args, caller):
    eligible = []
    matched = False
    for row in _rows(db, owner, now, subject=acting_subject(caller, owner)):
        if device is not None and device != row['device_id']:
            continue
        matched = True
        if not _usable(row, now):
            if device is not None:
                raise MobileError('instance_eligibility_unavailable', 503)
            continue
        manifest = json.loads(row['manifest']) if row['manifest'] else {}
        capabilities = manifest.get('capabilities', {})
        eligible_capability = (capabilities.get('health') == 'available' if capability == 'health' else
                               capability in capabilities and _on(db,row))
        if eligible_capability:
            eligible.append((_used(row), manifest['timezone']))
        elif device is not None:
            _used(row)
    if not eligible:
        if device and not matched:
            from core.handlers.device_discovery import onboarding_subject, refuse_unlinked
            refuse_unlinked(db, owner.binding, onboarding_subject(caller, owner), device)
        raise MobileError('device_unavailable', 409)
    if len(eligible) != 1:
        raise MobileError('device_required', 409, details={'candidates': [
            {'id': r['device_id'], 'name': r['display_name'] or 'iPhone'} for r, _ in eligible]})
    row, zone = eligible[0]
    return row, (None if capability == 'health' else wire.schedule_args(args, zone))


def list_items(ctx, capability, *, device=None):
    if capability not in {'alarm','reminder'}:
        raise MobileError('invalid_operation')
    items = []
    try:
        with _release(ctx=ctx, allow_empty=True) as (db, private, owner, now, _):
            for row in _rows(db, owner, now, subject=acting_subject(ctx.authority, owner)):
                if device is None and not _usable(row, now):
                    continue
                if device is None or row['device_id'] == device:
                    row = _used(row)
                    if private is not None:
                        legacy.publish(db, private, owner, row, now)
                        items.extend(queue.items(private, _target(row), capability, now))
    except _NoAccountLink:
        pass
    return {'items': items}


def _stored_schedule(private, db, owner, now, request_id, *, subject, show=False):
    text(request_id)
    if private is None:
        raise MobileError('request_not_found', 404)
    if show and queue.find_request(private, request_id, instance=owner.instance, subject=subject) is None:
        target = legacy.staged_target(db, private, owner, request_id, subject=subject)
        if target:
            device, kind = target
            for candidate in _rows(db, owner, now, subject=subject):
                if candidate['device_id'] == device:
                    legacy.publish(db, private, owner, _used(candidate), now)
            row = checked(lambda: _item_target(private, db, owner, now, device, kind, request_id, subject=subject))
            t = _target(row)
            item = queue.find_item(private, request_id, **queue._scope(t))
            if item is not None and item['legacy_identifier'] is not None:
                return row, queue.retained_create(item, t)
    row = checked(lambda: _stored_target(private, db, owner, now, request_id, subject=subject))
    queue.expire(private, _target(row), now, schedule_only=True)
    req = queue.lookup(private, row['epoch'], request_id, instance=owner.instance,
                       subject=subject, device_id=row['device_id'])
    if show and req['operation'].endswith('.create'):
        req = queue.with_item_state(req, queue._related_item(private, req))
    return row, req


def _matching_link(db, owner, now, record):
    c = links.links.c
    scope = (links.scoped(links.links, owner, record['device_id'], link_subject=record['subject']) & (c.pairing_epoch == owner.pairing_epoch)
             & c.credential_hash.is_not(None))
    for row in links.read_links(db, scope, now, expected_epoch=record['epoch']):
        if row['link_state'] == 'indeterminate':
            raise MobileError('instance_eligibility_unavailable', 503)
        if row['link_state'] == 'usable':
            return _used(row)
    return None


def _stored_target(private, db, owner, now, request_id, *, subject):
    request = queue.find_request(private, request_id, instance=owner.instance, subject=subject)
    if request is not None and request['operation'] in wire.SCHEDULE:
        row = _matching_link(db, owner, now, request)
        if row is not None:
            return row
    raise MobileError('request_not_found', 404)


def show_request(ctx, request_id):
    from core.handlers.device_health_commands import stored
    with stored(ctx,request_id,show=True) as (_, _, _, _, _, request):
        return {'request': queue.public(request)}


def cancel_request(ctx, request_id):
    return AcceptedReceipt.run(_withdraw_command, ctx, request_id)


def _withdraw_command(receipt, ctx, request_id):
    from core.handlers.device_health_commands import stored
    with stored(ctx,request_id,receipt=receipt) as (db,private,owner,now,row,req):
        health = req['operation'] in wire.HEALTH
        receipt.stage(queue.withdraw(private, _target(row), request_id, ctx.session_id, now,
            **({} if health else {'check':_check_for(row)}), metadata=metadata_with_resource_user_context(None, ctx.authority)))
        if health and req['state'] in queue.PENDING:
            c = links.codes.c
            db.execute(links.codes.update().where(c.binding == owner.binding, c.subject == row['subject'],
                c.device_id == row['device_id'], c.epoch == row['epoch'], c.request_id == request_id, c.kind == 'consent').values(digest=None))
    if health:
        from core.handlers.device_health_transaction import changed
        changed()
    else:
        _schedule_changed()
    if 'cleanup_request' in receipt.accepted:
        cleanup = _after_enqueue(ctx, receipt.accepted['cleanup_request'])['request']
        receipt.observed({'cleanup_request':cleanup})
    return receipt.accepted


def cancel_item(ctx, capability, item_id, *, device=None, wait=0):
    if capability not in {'alarm', 'reminder'}:
        raise MobileError('invalid_operation')
    return AcceptedReceipt.run(_cancel_command, ctx, capability, item_id, device, _wait_bound(wait))


def _cancel_command(receipt, ctx, capability, item_id, device, until):
    with ExitStack() as stack:
        try:
            req, waiter, reused = _cancel_schedule(stack, ctx, capability, item_id, device, until, receipt)
        except _NoAccountLink:
            raise MobileError('item_not_found', 404) from None
        return {'request': AcceptedReceipt.facts(receipt.observed(_follow_up(ctx, req, waiter, until, status_only=True))['request']),
                **({'reused': True} if reused else {})}


def _cancel_schedule(stack, ctx, capability, item_id, device, until, receipt):
    text(item_id)
    with _release(ctx=ctx, existing_queue=True, receipt=receipt, allow_empty=True) as (db, private, owner, now, _):
        if private is None:
            raise MobileError('item_not_found', 404)
        subject = acting_subject(ctx.authority, owner)
        staged = legacy.staged_target(db, private, owner, item_id, subject=subject)
        target = staged[0] if staged and staged[1] == capability and device in (None, staged[0]) else None
        if target is not None:
            for candidate in _rows(db, owner, now, subject=subject):
                if candidate['device_id'] == target:
                    legacy.publish(db, private, owner, _used(candidate), now)
        row = checked(lambda: _item_target(private, db, owner, now, device, capability, item_id, subject=subject))
        req, fresh = queue.cancel_item(private, _target(row), capability, item_id, ctx.session_id, now, check=_check_for(row), metadata=metadata_with_resource_user_context(None, ctx.authority))
        public = AcceptedReceipt.facts(queue.public(req))
        # An existing pending removal may belong to another Session: say so, so its callback is not promised here.
        reused = not fresh and req['operation'].endswith('.cancel')
        receipt.stage({'request':public, **({'reused': True} if reused else {})})
        return public, _reserve_wait(stack, private, row, req, ctx, until), reused


def _item_target(private, db, owner, now, device, capability, item_id, *, subject):
    item = queue.find_item(private, item_id, instance=owner.instance, subject=subject, device_id=device)
    if item is not None and item['capability'] == capability:
        row = _matching_link(db, owner, now, item)
        if row is not None:
            return row
    raise MobileError('item_not_found', 404)


@dataclass
class _HeldPoll:
    id: str
    epoch: str
    target: object
    presenting: bool = False
    seal_retry_until: float | None = None


def _claim_hint(token, options, *, open_source, detached, poll, until, recheck):
    from core.handlers import device_native_delivery as native
    retry_until = poll.seal_retry_until if poll is not None else None
    retried = False
    while True:
        try:
            selected = native.hint(token, claim=options, open_source=open_source)
            break
        except PairedSourceLocked:
            if poll is None and 'request_id' not in options:
                raise
            # hint() has closed its snapshot. An exact claim retries only this
            # read; it never parks for work. Held polls share one budget across scans.
            now = time.monotonic()
            if retry_until is None:
                retry_until = now + 1.0
                if poll is not None:
                    retry_until = poll.seal_retry_until = min(until, retry_until)
            remaining = retry_until - now
            if detached.detached.wait(min(.05, max(0, remaining))):
                raise MobileError('poll_detached', 409) from None
            if time.monotonic() >= retry_until:
                raise HeldPollStillLocked() from None
            retried = True
    if retried and recheck is not None:
        recheck()  # No snapshot/lock held; the writer still proves pairing and first-lease deadline.
    return selected


def _claim_scan(token, data, *, detached, poll, until, open_source=None, recheck=None):
    """One admitted scan: return a wire reply, or (None, next wall-clock deadline)."""
    if detached.is_set():
        raise MobileError('poll_detached', 409)
    from core.handlers import device_native_delivery as native
    from core.handlers.mobile_health import LiveOwnerUnavailable
    fallback = False
    options = {k: data[k] for k in ('allow_create', 'exclude', 'request_id') if k in data}
    selected = _claim_hint(token, options, open_source=open_source, detached=detached, poll=poll, until=until, recheck=recheck)
    if selected and selected.operation in wire.HEALTH:
        try:
            return native.health_scan(token, options, selected, detached=detached, poll=poll, until=until, open_source=open_source)
        except LiveOwnerUnavailable:
            if 'request_id' in data:
                raise
            fallback = True  # one fresh schedule-only pass; never spend the failed GET's hint
    admission = Admission()
    with _release(token=token, attachment=detached, admission=admission, open_source=open_source, allow_empty=True) as (db, private, owner, now, row):
        if _superseded(poll, row):
            admission.empty_poll_replied = private is None
            return {'requests': []}, None  # superseded; even this empty reply needs admission
        if private is None:
            # The final writer proved the original pair and the absence of its queue.
            # Polling may wait for first work, but may never materialize it.
            if selected is not None:
                raise MobileError('private_storage_unavailable', 503)
            reply, deadline = _scan_reply(db, None, now, {'requests': []}, detached, poll, until)
            admission.empty_poll_replied = reply is not None  # a parked scan is not a successful response
            return reply, deadline
        target = _target(row)
        claimed = queue.claim(private, target, now, schedule_only=True, **options, first_lease=admission.first_lease,
                              select_head=None if fallback else lambda rows: native.mixed_head(
                                  db, private, row, target, now, rows, exact='request_id' in options),
                              allowed=lambda req: (fallback or selected is not None and selected.matches(db,target,req))
                              and _deliverable(db, owner, row, req))
        return _scan_reply(db, private, now, claimed, detached, poll, until)


def _superseded(poll, row):
    return poll is not None and (row['poll_id'] != poll.id or row['epoch'] != poll.epoch)


def _scan_reply(db, private, now, claimed, detached, poll, until):
    if detached.is_set():
        raise MobileError('poll_detached', 409)
    remaining = until - time.monotonic()
    if claimed['requests'] or remaining <= 0 or poll is None:
        return claimed, None
    deadline = queue.next_deadline(private, poll.epoch) if private is not None else None
    if not poll.presenting:
        if not detached.attach(_poll_path(poll.id)):
            raise MobileError('poll_detached', 409)
        db.execute(links.links.update().where(poll.target, links.links.c.poll_id == poll.id).values(
            poll_until=now + remaining + 1))
        poll.presenting = True
    return None, deadline if isinstance(deadline, (float, int)) and deadline > now else None


def claim_once(token, data, *, detached=None, open_source=None, recheck=None):
    object_fields(data, {'wait_seconds','allow_create','exclude'}, {'request_id'})
    wait = integer(data['wait_seconds'], 0, 25)
    exclude = data['exclude']
    if (type(data['allow_create']) is not bool or not isinstance(exclude,list) or len(exclude)>64
            or any(not isinstance(t, str) or not re.fullmatch(r'(?:[A-Za-z0-9_-]{43}|ssl_[A-Za-z0-9_-]{32})', t)
                   for t in exclude) or len(set(exclude)) != len(exclude)):
        raise MobileError('invalid_payload')
    if 'request_id' in data:
        text(data['request_id'])
        if wait:
            raise MobileError('invalid_payload')

    poll_id = (('all:' if data['allow_create'] else 'remove:') + secrets.token_hex(16)) if wait else None
    if detached is None:
        detached = PollAttachment()
    until = time.monotonic() + wait
    poll = None
    try:
        if poll_id:
            # This commit fences the predecessor even if no candidate can be
            # admitted, or the worker dies before its first scan. NULL expiry
            # means not presenting: replacement is not evidence of reach.
            with _release(token=token, registry_only=True, registry_write=True, open_source=open_source) as (db, _, owner, _, row):
                if detached.is_set():
                    raise MobileError('poll_detached', 409)
                epoch = row['epoch']
                replacing = row['poll_id'] is not None
                poll_target = _link_key(owner, row)
                db.execute(links.links.update().where(poll_target).values(
                    poll_id=poll_id, poll_until=None))
            poll = _HeldPoll(poll_id, epoch, poll_target)
            if replacing:
                device_poll_wake.changed()
        while True:
            generation = device_poll_wake.generation() if wait else None
            reply, deadline = _claim_scan(token, data, detached=detached, poll=poll, until=until,
                                          open_source=open_source, recheck=recheck)
            if reply is not None:
                return reply
            # IPC or replacement during the scan is visible before sleeping. Never
            # retain either writer or reuse its authority after a wake.
            timeout = min(_POLL_FALLBACK_SECONDS, until - time.monotonic())
            if deadline is not None:
                timeout = min(timeout, deadline - time.time())
            device_poll_wake.wait(generation, detached, timeout)
            if recheck is not None:
                recheck()  # Outside both writers; a parked HTTP poll cannot spend its pre-wait proof.
    except LeaseDeadline:
        # The failed lease admits nothing. Admit the empty response separately;
        # if proof or attachment was lost, do not substitute a successful poll.
        with _release(token=token, existing_queue=True, attachment=detached, open_source=open_source):
            return {'requests': []}
    finally:
        detached.set()
        if poll is not None:
            remove_unheld_lock(_poll_path(poll.id))
            with get_cached_sqlite_engine().begin() as db:
                db.execute(links.links.update().where(poll.target, links.links.c.poll_id == poll.id).values(poll_id=None, poll_until=None))


_POLL_FALLBACK_SECONDS = 5.0


def _deliverable(db, owner, row, request):
    if (request['operation'] not in wire.SCHEDULE or
            (request['epoch'], request['instance_id'], request['subject'], request['device_id']) !=
            (row['epoch'], owner.instance, row['subject'], row['device_id'])):
        return False
    return _schedule_allowed(db, row, request)


def _schedule_allowed(db, row, request):
    if request['operation'].endswith('.create') and not request['lease_token']:
        manifest = json.loads(row['manifest']) if row['manifest'] else {}
        if not _on(db, row) or request['operation'].split('.')[0] not in manifest.get('capabilities', {}):
            return False
    if not request['operation'].endswith('.create'):
        return True  # Original-device removal carries no create title.
    return _target_can_read(db, row, request['session_id'])


def _target_can_read(db, row, session_id):
    from sqlalchemy.exc import SQLAlchemyError
    from storage.remote_access_authorization_service import instance_binding_generation, load_scoped_in_transaction
    from vibe.remote_access import accepted_link_account_context

    instance = row['instance_id']
    try:
        config = V2Config.load()
        kind = config.remote_access.vibe_cloud.instance_kind
        ready = instance_binding_generation(instance_id=instance, instance_kind=kind, conn=db) is not None
        record = load_scoped_in_transaction(db, instance_id=instance, subject=row['subject'],
                                            scope_kind='instance', scope_ref=instance)
        phone = accepted_link_account_context(config, record, binding_gate=ready)
    except SQLAlchemyError:
        raise MobileError('instance_eligibility_unavailable', 503) from None
    except Exception:
        # Uninterpretable local account evidence grants nothing; a later row can admit this same request.
        return False
    if phone is None:
        return False
    try:
        _session(db, session_id, phone)
    except MobileError as exc:
        if exc.code != 'session_not_found':
            raise
        return False
    return True


def _lease_input(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[A-Za-z0-9_-]{43}|ssl_[A-Za-z0-9_-]{32})', value):
        raise MobileError('invalid_payload')


def progress(token, data, *, open_source=None):
    object_fields(data, {'id', 'lease_token', 'phase'})
    text(data['id'])
    _lease_input(data['lease_token'])
    if data['phase'] != 'waiting_for_user':
        raise MobileError('invalid_payload')
    from core.handlers import device_native_delivery as native
    selected = native.hint(token, request_id=data['id'], open_source=open_source)
    if selected and selected.operation in wire.HEALTH:
        return native.health_status_update(token, data, selected, progress=True, open_source=open_source)
    with _release(token=token, existing_queue=True, open_source=open_source) as (_, private, _, now, row):
        queue.expire(private, _target(row), now, schedule_only=True)
        def progress_target():
            req = queue.require_lease(private, _target(row), data['id'], data['lease_token'])
            if req['operation'] not in wire.SCHEDULE:
                # The earlier hint is not proof of invisibility or of this operation.
                raise MobileError('instance_eligibility_unavailable', 503)
            return req
        req = checked(progress_target)
        if req['state'] == 'waiting_for_device':
            queue.update_request(private, req, "state='waiting_for_user'")
            return {'state': 'waiting_for_user'}
        return {'state': req['state']}


def result(token, data, *, open_source=None, on_link=None):
    object_fields(data, {'id','lease_token','operation','item_id','generation','receipt'})
    at_field('id', text, data['id'])
    at_field('generation', integer, data['generation'], 1, 2**31-1)
    at_field('lease_token', _lease_input, data['lease_token'])
    if not isinstance(data['operation'], str) or data['operation'] not in wire.SCHEDULE | wire.HEALTH:
        raise MobileError('invalid_operation', field='operation')
    if data['operation'] in wire.SCHEDULE:
        at_field('item_id', text, data['item_id'])
        receipt = wire.parse_schedule_receipt(data['receipt'])
        if (receipt['requestId'], receipt['operationId'], receipt['kind']) != (
                data['id'], data['item_id'], data['operation'].partition('.')[0]):
            raise MobileError('receipt_mismatch', 409)
        data = {**data, 'receipt':receipt}
    else:
        wire.parse_health_receipt(data['receipt'], data['lease_token'])
        if data['item_id'] is not None:
            raise MobileError('invalid_payload', field='item_id')
    from core.handlers import device_native_delivery as native
    selected = native.hint(token, request_id=data['id'], open_source=open_source, on_link=on_link)
    if selected and selected.operation in wire.HEALTH:
        return native.health_status_update(token, data, selected, progress=False, open_source=open_source)
    with _release(token=token, existing_queue=True, open_source=open_source) as (_, private, _, now, row):
        req, receipt, state, reason = checked(lambda: _result_evidence(private, row, data))
        queue.expire(private, _target(row), now, schedule_only=True)
        response = queue.settle(private, req, receipt=receipt, state=state, reason=reason, now=now)
    _schedule_changed()
    return response


def _result_evidence(private, row, data):
    req = queue.lookup(private, request_id=data['id'], **queue._scope(_target(row)))
    if req['operation'] not in wire.SCHEDULE:
        raise MobileError('instance_eligibility_unavailable', 503)
    item = queue.find_item(private, req['item_id'], instance=row['instance_id'], subject=row['subject'],
                           device_id=row['device_id'], epoch=row['epoch'])
    if not item:
        raise MobileError('private_storage_unavailable', 503)
    try:
        args = json.loads(item['args'])
        if not isinstance(args, dict) or not all(isinstance(args.get(k), str) for k in ('fire_at', 'time_zone')):
            raise ValueError
        if req['receipt'] is not None:
            _, prior_state, _ = wire.schedule_outcome(req, args, json.loads(req['receipt']))
            if req['state'] != prior_state and not (req['state'] == 'canceled' and req['operation'].endswith('.create')):
                raise ValueError
    except (TypeError, ValueError, KeyError, RecursionError, MobileError):
        raise MobileError('private_storage_unavailable', 503) from None
    queue.require_result_lease(req, data)
    receipt, state, reason = wire.schedule_outcome(req, args, data['receipt'])
    queue.check_settlement(req, receipt)
    return req, receipt, state, reason
