"""Deadline scheduling hints and authorized dispatch for private schedule continuations."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import re
import sqlite3
import stat
import time

from sqlalchemy import select

from core import device_channel_contract as wire
from core.handlers import device_schedule as service
from core.handlers.device_schedule_admission import TargetVeto
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.lock import probe_lock_holder
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import agent_runs
from storage.resource_access_service import ResourceAccessError, resource_user_context_from_metadata
from vibe.authorization import instance_owner_context


_TERMINALS = {'done', 'failed', 'declined', 'expired', 'canceled'}
_REASONS = {'deadline_elapsed', 'withdrawn', 'permission_denied', 'user_denied', 'failed', 'expired', 'cancelled'}
_OWED = ("epoch=? AND ended IS NOT NULL AND continuation IN ('pending','claimed') "
         "AND operation IN ('alarm.create','alarm.cancel','reminder.create','reminder.cancel')")


def changed():
    from core.inbox_events import publish_definitions_updated
    publish_definitions_updated(definition_type='device-channel')


def _epoch_status(registry, target, now):
    c = links.links.c
    scope = ((c.binding == target['binding']) & (c.instance_id == target['instance']) &
             (c.subject == target['subject']) & (c.device_id == target['device']))
    rows = links.read_links(registry, scope, now, expected_epoch=target['epoch'])
    if not rows or not links.usable_epoch(target['epoch']):
        return None, None
    row, = rows
    if row['link_state'] == 'usable':
        return False, row['last_seen'] + links.IDLE
    if row['link_state'] == 'indeterminate':
        return None, None
    return True, None


@contextmanager
def _writers():
    with get_cached_sqlite_engine().begin() as registry:
        registry.exec_driver_sql('BEGIN IMMEDIATE')
        marker = service._incarnation(registry)
        if marker is None:
            yield registry, None
        else:
            with MobileStore(existing_only=True).transaction() as private:
                queue.require_incarnation(private, json.loads(marker))
                yield registry, private


def _link_due(private, epoch, horizon, now):
    if private.execute('SELECT 1 FROM channel_requests WHERE ' + _OWED + ' LIMIT 1', (epoch,)).fetchone():
        return now
    deadline = queue.schedule_deadline(private, epoch)
    return min(horizon, deadline) if deadline is not None else horizon


def _maintain(_wake_hint):
    """Collect disposed history. Schedule each retirement separately from the inventory scan."""
    ready, retirement = [], []
    with _writers() as (registry, private):
        if private is None:
            return ready
        now = time.time()
        queue.collect(private, now)
        for target in private.execute('SELECT * FROM channel_epochs'):
            ended, horizon = _epoch_status(registry, target, now)
            if ended:
                retirement.append(target['epoch'])
            elif ended is False and _link_due(private, target['epoch'], horizon, now) <= now:
                ready.append(target)
    for epoch in retirement:
        with _writers() as (registry, private):
            if private is not None:
                target = private.execute('SELECT * FROM channel_epochs WHERE epoch=?', (epoch,)).fetchone()
                now = time.time()  # after both writers, not when the hint was computed
                if target and _epoch_status(registry, target, now)[0] is True:
                    queue.retire(private, target, now)
    return ready


def next_wake(now):
    """Read only scheduling metadata. An absent store or pre-channel schema needs no job."""
    with get_cached_sqlite_engine().connect() as registry:
        marker = service._incarnation(registry)
        if marker is None:
            return None
    path = mobile_store_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise MobileError('private_storage_unavailable', 503) from None
    if path.parent.is_symlink() or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        raise MobileError('private_storage_unavailable', 503)
    with get_cached_sqlite_engine().connect() as registry, closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        marker = service._incarnation(registry)
        if marker is None:
            return None
        db.row_factory = sqlite3.Row
        queue.require_incarnation(db, json.loads(marker))
        gc = queue.collection_due(db)
        deadlines = [] if gc is None else [gc]
        for target in db.execute('SELECT * FROM channel_epochs'):
            retired, horizon = _epoch_status(registry, target, now)
            if retired:
                return now
            if retired is False:
                deadlines.append(_link_due(db, target['epoch'], horizon, now))
    return min(deadlines, default=None)


def _waiter_status(waiter):
    if not isinstance(waiter, str) or not re.fullmatch('[0-9a-f]{32}', waiter):
        return 'unknown'
    return probe_lock_holder(mobile_store_path().parent / 'waiters' / (waiter + '.lock'))


def _same_owner(owner, hint):
    return (hint['binding'], hint['instance'], hint['subject']) == (owner.binding, owner.instance, owner.subject)


def _target(db, owner, now, hint):
    """A scan hint never establishes authority. Bind only this exact target to the final gate."""
    if not _same_owner(owner, hint):
        return None
    c = links.links.c
    scope = (links.scoped(links.links, owner, hint['device']) & (c.pairing_epoch == owner.pairing_epoch) &
             c.credential_hash.is_not(None))
    rows = links.read_links(db, scope, now, expected_epoch=hint['epoch'])
    return service._used(rows[0]) if rows and rows[0]['link_state'] == 'usable' else None


def _scan_link(caller, hint):
    with service._release(ctx=caller, existing_queue=True) as (db, private, owner, now, _):
        row = _target(db, owner, now, hint)
        if row is None:
            return []
        queue.expire(private, service._target(row), now, schedule_only=True)
        # Only outstanding ids, never private evidence or waiter decisions, leave this transaction.
        return [r[0] for r in private.execute('SELECT id FROM channel_requests WHERE ' + _OWED + ' ORDER BY ended,id',
                                               (row['epoch'],))]


def _committed(db, req):
    run = db.execute(select(agent_runs.c.run_type, agent_runs.c.source_kind, agent_runs.c.session_id,
                            agent_runs.c.source_actor).where(agent_runs.c.id == req['callback_run'])).first()
    if run is None:
        return False
    if tuple(run) != ('agent_run', 'callback', req['session_id'], 'device:' + req['id']):
        raise MobileError('private_storage_unavailable', 503)
    return True


def _request(private, owner, hint, rid):
    if not _same_owner(owner, hint):
        return None
    req = queue.find_request(private, rid, instance=owner.instance, subject=owner.subject,
                             device_id=hint['device'], epoch=hint['epoch'])
    if (req is not None and req['operation'] in wire.SCHEDULE and req['state'] in _TERMINALS
            and req['continuation'] in ('pending', 'claimed') and req['session_id']):
        return req
    return None


def _disposition(private, req, state):
    queue.update_request(private, req, 'continuation=?,waiter=NULL,waiter_until=NULL', (state,))


def _authority(metadata, owner):
    if metadata == {}:  # the snapshot written for a genuinely local invocation
        return instance_owner_context()
    if not metadata:
        return None
    try:
        auth = resource_user_context_from_metadata(metadata)
    except ResourceAccessError:
        return None
    if auth and auth.is_remote and auth.subject and auth.instance_id == owner.instance:
        return auth
    return None


class _DispatchDeferred(Exception):
    """Roll back a staged private claim when the destination cannot yet accept a Run."""


def _dispatch(store, caller, hint, rid):
    from core.scheduled_tasks import UnresolvableSessionTarget, enqueue_session_callback

    with service._release(ctx=caller, existing_queue=True, callback=True) as (db, private, owner, now, _):
        if _target(db, owner, now, hint) is None:
            return False
        req = _request(private, owner, hint, rid)
        if req is None:
            return False
        if _committed(db, req):
            # Crash after the Run commit: there is no new delivery to authorize or enqueue.
            _disposition(private, req, 'sent')
            return True
        metadata = json.loads(req['invocation_metadata']) if req['invocation_metadata'] is not None else None
        auth = _authority(metadata, owner)
        if auth is None:
            return False  # unavailable is not a denial; do not substitute the local owner
        try:
            service._session(db, req['session_id'], auth, edit=True)
        except MobileError as exc:
            if (exc.code, exc.status) != ('session_not_found', 404):
                raise
            # On restored authority the Session guard establishes gone, archived, or denied.
            _disposition(private, req, 'consumed')
            return False
        if not queue.claim_callback(private, req, now, waiter_status=_waiter_status):
            return False
        facts = {k: req[k] for k in ('id', 'operation', 'state')}
        if req['reason'] in _REASONS:
            facts['reason'] = req['reason']
        try:
            accepted = enqueue_session_callback(store, session_id=req['session_id'], message=json.dumps(facts),
                                                source_actor=f'device:{rid}', run_id=req['callback_run'],
                                                serving_conn=db, metadata=metadata)
        except UnresolvableSessionTarget as exc:
            if exc.reason not in ('archived', 'missing', 'reserved'):
                raise _DispatchDeferred() from None
            _disposition(private, req, 'consumed')
            return False
        if accepted is None:
            raise _DispatchDeferred()
    # This private commit must observe the earlier *committed* registry Run, not a
    # staged enqueue. Leave a claimed obligation if the intervening release fails.
    with service._release(ctx=caller, existing_queue=True) as (db, private, owner, now, _):
        req = _request(private, owner, hint, rid)
        if req is not None and _committed(db, req):
            _disposition(private, req, 'sent')
    return True


def recover(request_store):
    now = time.time()
    due = next_wake(now)
    if due is None or due > now:
        return due, False
    caller = service.Invocation(None, instance_owner_context())
    delivered = False
    for hint in _maintain(now):
        try:
            ready = _scan_link(caller, hint)
        except TargetVeto:
            continue
        count = 0
        for rid in ready:
            try:
                if _dispatch(request_store, caller, hint, rid):
                    delivered = True
                    count += 1
            except (TargetVeto, _DispatchDeferred):
                continue
            if count == 100:
                break
    # Common proof and store failures propagate to periodic reconciliation. Held
    # waiters, local vetoes and temporarily unrestorable callbacks stay owed.
    now = time.time()
    due = next_wake(now)
    return (now + 5 if due is not None and due <= now else due), delivered
