"""Schedule commands and native receipts share one owner, registry and private-store fence."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import os
import secrets
import time

from sqlalchemy import select

from config.v2_config import V2Config, config_file_lock
from core import device_channel_contract as wire
from core.mobile_health_contract import MobileError, integer, object_fields, text
from storage import device_channel_registry as links, device_request_store as queue, workbench_sessions_service as sessions
from storage import mobile_read_proof
from storage.db import get_cached_sqlite_engine
from storage.lock import MigrationFileLock, remove_unheld_lock
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import device_function_settings as settings
from vibe.authorization import AuthorizationContext, current_invocation_authority, instance_owner_context


@dataclass(frozen=True)
class Invocation:
    session_id: str | None
    authority: AuthorizationContext


def invocation():
    authority = current_invocation_authority()
    return Invocation(os.environ.get('AVIBE_SESSION_ID') or None,
                      instance_owner_context() if authority is None else authority)


def _caller(ctx):
    active = current_invocation_authority()
    if not isinstance(ctx, Invocation) or (active is not None and active != ctx.authority) or not ctx.authority.has_role('editor'):
        raise MobileError('instance_access_forbidden', 403)
    if ctx.authority.is_remote and not ctx.authority.is_instance_owner:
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


def _rows(db, owner, now):
    return db.execute(select(links.links).where(links.scoped(links.links, owner), links.links.c.pairing_epoch == owner.pairing_epoch,
        links.links.c.credential_hash.is_not(None), links.links.c.revoked_at.is_(None),
        links.links.c.last_seen > now-links.IDLE).order_by(links.links.c.device_id)).mappings().all()


@contextmanager
def _release(*, ctx=None, token=None, existing_queue=False, registry_write=False, registry_only=False):
    from core.handlers.devices import _enabled, _scope
    _enabled()
    auth = _caller(ctx) if token is None else None
    with get_cached_sqlite_engine().connect() as db:
        if token is not None:
            links.known_device(db, token, int(time.time()))
        else:
            _session(db, ctx.session_id, auth, edit=True)
            if db.scalar(select(links.links.c.epoch).where(links.links.c.revoked_at.is_(None),
                    links.links.c.last_seen > int(time.time())-links.IDLE).limit(1)) is None:
                raise MobileError('device_unavailable', 409)
    if not mobile_read_proof.prepare_schedule_proof():
        raise MobileError('instance_eligibility_unavailable', 503)
    with config_file_lock(), get_cached_sqlite_engine().begin() as db:
        config = V2Config.load()
        instance, binding, pairing = _scope(config)
        db.exec_driver_sql('BEGIN IMMEDIATE' if registry_write else 'BEGIN')
        started = time.monotonic()
        proof = mobile_read_proof.validate_schedule_proof_locked(config, db)
        if not proof or (proof.instance_id, proof.binding, proof.pairing_epoch) != (instance, binding, pairing) or not (
                proof.owner_subject and 0 <= proof.age_seconds < 180):
            raise MobileError('instance_eligibility_unavailable', 503)
        owner = links.Owner(binding, instance, proof.owner_subject, pairing)
        now = int(time.time())
        row = None
        if token is not None:
            row = links.known_device(db, token, now)
            links.require_owner(row, owner)
        else:
            if auth.is_remote and (auth.subject, auth.instance_id) != (owner.subject, owner.instance):
                raise MobileError('instance_access_forbidden', 403)
            _session(db, ctx.session_id, auth, edit=True)
        if not links.active_link_locked(db, instance_id=instance, binding=binding, owner_subject=owner.subject,
                                        pairing_epoch=pairing, now=now):
            raise MobileError('device_unavailable', 409)
        if registry_only:
            yield db, None, owner, now, row
            return
        store = MobileStore(existing_only=existing_queue)
        if not existing_queue:
            queue.install(store)
        with store.transaction() as private:
            # A blocked private writer cannot extend the proof or the idle window.
            if proof.age_seconds + time.monotonic() - started >= 180:
                raise MobileError('instance_eligibility_unavailable', 503)
            now = int(time.time())
            if row is not None and row['last_seen'] <= now-links.IDLE:
                raise MobileError('link_revoked', 403)
            yield db, private, owner, now, row


def _target(row):
    return queue.Target(row['epoch'], row['device_id'], row['display_name'] or 'iPhone',row['instance_id'],row['subject'],row['grant_revision'])


def _on(db, row):
    return db.scalar(select(settings.c.schedule_on).where(settings.c.binding == row['binding'],
        settings.c.subject == row['subject'],settings.c.device_id == row['device_id'])) != 0


def _wait_bound(seconds):
    if type(seconds) not in (int, float) or not 0 <= seconds <= 300:
        raise MobileError('invalid_wait')
    return time.monotonic() + seconds


def _reserve_wait(stack, private, row, request, ctx, until):
    left = until - time.monotonic()
    if (left <= 0 or not row['poll_id'] or (row['poll_until'] or 0) <= time.time()
            or request['state'] not in queue.PENDING or request['session_id'] != ctx.session_id
            or request['continuation'] not in ('none', 'pending') or request['waiter']):
        return None
    waiter = secrets.token_hex(16)
    path = mobile_store_path().parent / 'waiters' / (waiter + '.lock')
    stack.callback(remove_unheld_lock, path)
    stack.enter_context(MigrationFileLock(path, timeout_seconds=0))
    private.execute('UPDATE channel_requests SET waiter=?,waiter_until=? WHERE id=?',
                    (waiter, time.time() + left, request['id']))
    return waiter


_wait_sleep = time.sleep


def _finish_wait(ctx, rid, waiter, until):
    while True:
        with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
            _, req = _stored_schedule(private, db, owner, now, rid)
            terminal = req['state'] not in queue.PENDING
            remaining = until - time.monotonic()
            if terminal or remaining <= 0 or waiter != req['waiter']:
                private.execute("UPDATE channel_requests SET waiter=NULL, waiter_until=NULL, continuation="
                                "CASE WHEN ? AND continuation='pending' THEN 'consumed' ELSE continuation END "
                                "WHERE id=? AND waiter=?", (terminal, rid, waiter))
                return {'request': queue.public(req)}
        _wait_sleep(min(0.2, remaining))


def wait_request(ctx, request_id, seconds):
    until = _wait_bound(seconds)
    with ExitStack() as stack:
        with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
            row, req = _stored_schedule(private, db, owner, now, request_id)
            waiter = _reserve_wait(stack, private, row, req, ctx, until)
            if waiter is None:
                return {'request': queue.public(req)}
        return _finish_wait(ctx, request_id, waiter, until)


def create_request(ctx, operation, args, *, device=None, wait=0):
    until = _wait_bound(wait)
    with ExitStack() as stack:
        req, waiter = _create_schedule(stack, ctx, operation, args, device, until)
        _schedule_changed()
        return _finish_wait(ctx, req['id'], waiter, until) if waiter else _after_enqueue(ctx, req)


def _schedule_changed():
    from core.handlers.device_schedule_recovery import changed
    changed()


def _after_enqueue(ctx, request):
    if request['state'] not in queue.PENDING or request['notified']:
        return {'request': request}
    from core.web_push import send_web_push, serialize_notification_payload
    from storage.device_push_registry import exact_native_target

    # Pass only an ID from enqueue. Re-read all disclosure facts, including
    # the exact target subscription and the title, under a fresh release.
    with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
        row, req = _stored_schedule(private, db, owner, now, request['id'])
        if (req['state'] not in queue.PENDING or req['lease_token'] or req['alert_reserved']
                or req['deadline'] <= now or (row['poll_id'] and (row['poll_until'] or 0) > now)
                or not _deliverable(db, owner, row, req)):
            return {'request': queue.public(req)}
        sub = exact_native_target(db, owner.binding, owner.subject, row['device_id'])
        if sub is None:
            return {'request': queue.public(req)}
        private.execute('DELETE FROM channel_pushes WHERE at<=?', (now - 3600,))
        if private.execute('SELECT count(*) FROM channel_pushes WHERE device_id=?', (row['device_id'],)).fetchone()[0] >= 12:
            return {'request': queue.public(req)}
        private.execute('INSERT INTO channel_pushes(device_id,at) VALUES(?,?)', (row['device_id'], now))
        private.execute('UPDATE channel_requests SET alert_reserved=1 WHERE id=?', (req['id'],))
        reserved_target = (row['epoch'], row['credential_hash'], sub['id'], sub['_delivery_generation'])
    # The reservation commit may block. It prevents duplicate sends; it is not
    # permission to disclose the title. Prepare again without holding any lock.
    with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
        row, req = _stored_schedule(private, db, owner, now, request['id'])
        sub = exact_native_target(db, owner.binding, owner.subject, row['device_id'])
        if (sub is None or (row['epoch'], row['credential_hash'], sub['id'], sub['_delivery_generation']) != reserved_target
                or req['state'] not in queue.PENDING or req['lease_token'] or not req['alert_reserved']
                or req['deadline'] <= now or (row['poll_id'] and (row['poll_until'] or 0) > now)
                or not _deliverable(db, owner, row, req)):
            return {'request': queue.public(req)}
        payload = dict(kind='device.request', operation=req['operation'], request_id=req['id'],
                       device_id=row['device_id'], link_epoch=row['epoch'], instance_id=owner.instance,
                       expires_at=queue._instant(req['deadline']), tag='device:' + req['id'],
                       title='Avibe', body='Open Avibe to review this request.')
        if req['operation'].endswith('.create'):
            args = json.loads(req['args'])
            payload['intent'] = dict(kind=req['operation'].split('.')[0], title=args['title'], fire_at=args['fire_at'],
                                     time_zone=args['time_zone'], session_id=req['session_id'], instance_id=owner.instance,
                                     link_epoch=row['epoch'])
        try:
            serialize_notification_payload(payload)
        except ValueError:
            return {'request': queue.public(req)}
        deadline = req['deadline']
    ttl = int(deadline - time.time())
    if ttl > 0:
        try:
            send_web_push(subscription=sub, payload=payload, ttl=ttl)
        except Exception:
            # Unknown delivery is not acceptance; never duplicate an attempted alert.
            pass
        else:
            with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
                _, req = _stored_schedule(private, db, owner, now, request['id'])
                private.execute('UPDATE channel_requests SET notified=1 WHERE id=?', (req['id'],))
                return {'request': {**queue.public(req), 'notified': True}}
    return show_request(ctx, request['id'])


def _create_schedule(stack, ctx, operation, args, device, until):
    if operation not in {'alarm.create','reminder.create'}:
        raise MobileError('invalid_operation')
    cap = operation.split('.')[0]
    with _release(ctx=ctx) as (db, private, owner, now, _):
        eligible = []
        for row in _rows(db, owner, now):
            if device is not None and device != row['device_id']:
                continue
            manifest = json.loads(row['manifest']) if row['manifest'] else {}
            if cap in manifest.get('capabilities', {}) and _on(db, row):
                eligible.append((row, manifest['timezone']))
        if not eligible:
            raise MobileError('device_unavailable',409)
        if len(eligible) != 1:
            raise MobileError('device_required',409,details={'candidates':[{'id':r['device_id'],'name':r['display_name'] or 'iPhone'} for r,_ in eligible]})
        row, zone = eligible[0]
        args = wire.schedule_args(args, zone)
        request, _ = queue.create(private, _target(row), operation, args, ctx.session_id, now)
        return queue.public(request), _reserve_wait(stack, private, row, request, ctx, until)


def list_items(ctx, capability, *, device=None):
    if capability not in {'alarm','reminder'}:
        raise MobileError('invalid_operation')
    with _release(ctx=ctx) as (db, private, owner, now, _):
        items = []
        for row in _rows(db, owner, now):
            if device is None or row['device_id'] == device:
                items.extend(queue.items(private, _target(row), capability, now))
        return {'items':items}


def _stored_schedule(private, db, owner, now, request_id):
    text(request_id)
    request = private.execute('SELECT * FROM channel_requests WHERE id=?', (request_id,)).fetchone()
    if request is not None and request['operation'] in wire.SCHEDULE:
        for row in _rows(db, owner, now):
            if (request['epoch'], request['device_id'], request['instance_id'], request['subject']) == (
                    row['epoch'], row['device_id'], owner.instance, owner.subject):
                queue.expire(private, row['epoch'], now, schedule_only=True)
                return row, queue.lookup(private, row['epoch'], request_id)
    raise MobileError('request_not_found', 404)


def show_request(ctx, request_id):
    with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
        _, request = _stored_schedule(private, db, owner, now, request_id)
        return {'request': queue.public(request)}


def cancel_request(ctx, request_id):
    with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
        row, _ = _stored_schedule(private, db, owner, now, request_id)
        response = queue.withdraw(private, _target(row), request_id, ctx.session_id, now)
    _schedule_changed()
    if 'cleanup_request' in response:
        response['cleanup_request'] = _after_enqueue(ctx, response['cleanup_request'])['request']
    return response


def cancel_item(ctx, capability, item_id, *, device=None, wait=0):
    if capability not in {'alarm', 'reminder'}:
        raise MobileError('invalid_operation')
    until = _wait_bound(wait)
    with ExitStack() as stack:
        req, waiter = _cancel_schedule(stack, ctx, capability, item_id, device, until)
        _schedule_changed()
        return _finish_wait(ctx, req['id'], waiter, until) if waiter else _after_enqueue(ctx, req)


def _cancel_schedule(stack, ctx, capability, item_id, device, until):
    text(item_id)
    with _release(ctx=ctx, existing_queue=True) as (db, private, owner, now, _):
        item = private.execute('SELECT * FROM channel_items WHERE id=? AND capability=?', (item_id, capability)).fetchone()
        if item is not None:
            for row in _rows(db, owner, now):
                if device is not None and device != row['device_id']:
                    continue
                if (item['epoch'], item['device_id'], item['instance_id'], item['subject']) == (
                        row['epoch'], row['device_id'], owner.instance, owner.subject):
                    req, _ = queue.cancel_item(private, _target(row), capability, item_id, ctx.session_id, now)
                    return queue.public(req), _reserve_wait(stack, private, row, req, ctx, until)
        raise MobileError('item_not_found', 404)


def claim_once(token, data):
    object_fields(data, {'wait_seconds','allow_create','exclude'}, {'request_id'})
    wait = integer(data['wait_seconds'], 0, 25)
    exclude = data['exclude']
    if (type(data['allow_create']) is not bool or not isinstance(exclude,list) or len(exclude)>64
            or any(not isinstance(t,str) or not links.TOKEN.fullmatch(t) for t in exclude) or len(set(exclude))!=len(exclude)):
        raise MobileError('invalid_payload')
    if 'request_id' in data:
        text(data['request_id'])
        if wait:
            raise MobileError('invalid_payload')

    poll_id = secrets.token_hex(16) if wait else None
    until = time.monotonic() + wait
    installed = False
    try:
        while True:
            with _release(token=token, registry_write=bool(poll_id and not installed)) as (db, private, owner, now, row):
                if installed and row['poll_id'] != poll_id:
                    return {'requests': []}  # superseded by a more recent foreground poll
                claimed = queue.claim(private, _target(row), now, schedule_only=True, allow_create=data['allow_create'], exclude=exclude,
                                      request_id=data.get('request_id'), allowed=lambda req: _deliverable(db, owner, row, req))
                remaining = until - time.monotonic()
                if claimed['requests'] or remaining <= 0 or not wait:
                    return claimed
                if not installed:
                    db.execute(links.links.update().where(links.links.c.epoch == row['epoch']).values(
                        poll_id=poll_id, poll_until=now + wait + 1))
                    installed = True
            # CLI writers are separate processes. Only the foreground request polls;
            # no store transaction, owner proof or bearer-derived target is reused.
            _poll_sleep(min(remaining, 0.35))
    finally:
        if installed:
            with get_cached_sqlite_engine().begin() as db:
                db.execute(links.links.update().where(links.links.c.poll_id == poll_id).values(poll_id=None, poll_until=None))


_poll_sleep = time.sleep


def _deliverable(db, owner, row, request):
    if (request['operation'] not in wire.SCHEDULE or
            (request['epoch'], request['instance_id'], request['subject'], request['device_id']) !=
            (row['epoch'], owner.instance, owner.subject, row['device_id'])):
        return False
    if request['operation'].endswith('.create') and not request['lease_token'] and not _on(db, row):
        return False
    try:
        _session(db, request['session_id'], AuthorizationContext(instance_role='owner', subject=owner.subject,
                 instance_id=owner.instance, is_remote=True))
    except MobileError:
        return False
    return True


def progress(token, data):
    object_fields(data, {'id', 'lease_token', 'phase'})
    text(data['id'])
    if data['phase'] != 'waiting_for_user':
        raise MobileError('invalid_payload')
    with _release(token=token, existing_queue=True) as (db, private, owner, now, row):
        req = queue.leased(private, _target(row), data['id'], data['lease_token'], now, schedule_only=True)
        if not _deliverable(db, owner, row, req):
            raise MobileError('request_not_found', 404)
        if req['state'] == 'waiting_for_device':
            private.execute("UPDATE channel_requests SET state='waiting_for_user' WHERE id=?", (req['id'],))
            return {'state': 'waiting_for_user'}
        return {'state': req['state']}


def result(token, data):
    object_fields(data, {'id','lease_token','operation','item_id','generation','receipt'})
    text(data['id']); integer(data['generation'],1,2**31-1)
    with _release(token=token, existing_queue=True) as (_, private, _, now, row):
        req = queue.leased(private, _target(row), data['id'], data['lease_token'], now, schedule_only=True)
        if req['operation'] not in wire.SCHEDULE or (req['operation'],req['item_id'],req['generation']) != (data['operation'],data['item_id'],data['generation']):
            raise MobileError('receipt_mismatch',409)
        item = private.execute('SELECT args FROM channel_items WHERE epoch=? AND id=?',(row['epoch'],req['item_id'])).fetchone()
        if not item:
            raise MobileError('private_storage_unavailable',503)
        try:
            args = json.loads(item['args'])
            if not isinstance(args, dict) or not all(isinstance(args.get(k), str) for k in ('fire_at', 'time_zone')):
                raise ValueError
            if req['receipt'] is not None:
                # A corrupt or incomplete record cannot be evidence of a
                # conflicting settlement. Validate the saved receipt first.
                previous = json.loads(req['receipt'])
                _, prior_state, _ = wire.schedule_outcome(req, args, previous)
                if req['state'] != prior_state and not (req['state'] == 'canceled' and req['operation'].endswith('.create')):
                    raise ValueError
        except (TypeError, ValueError, KeyError, RecursionError, MobileError):
            raise MobileError('private_storage_unavailable',503) from None
        receipt,state,reason = wire.schedule_outcome(req,args,data['receipt'])
        response = queue.settle(private,req,receipt=receipt,state=state,reason=reason,now=now)
    _schedule_changed()
    return response
