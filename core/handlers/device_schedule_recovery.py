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
from core.handlers.mobile_health import LiveOwnerUnavailable
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_request_store as queue
from storage.device_legacy_provider import serving_resolver
from storage.db import get_cached_sqlite_engine
from storage.lock import probe_lock_holder
from storage.mobile_store import MobileStore, existing_mobile_store_path, mobile_store_path, open_mobile_reader
from storage.models import agent_runs
from storage.resource_access_service import ResourceAccessError, resource_user_context_from_metadata
from vibe.authorization import instance_owner_context


_TERMINALS = {'done', 'failed', 'declined', 'expired', 'canceled'}
_OWED = "epoch=? AND ended IS NOT NULL AND continuation IN ('pending','claimed')"
_FAMILY = {True: " AND operation IN ('health.connect','health.refresh')",
           False: " AND operation IN ('alarm.create','alarm.cancel','reminder.create','reminder.cancel')"}


def changed():
    from core.inbox_events import publish_definitions_updated, publish_device_requests_updated
    publish_definitions_updated(definition_type='device-channel')
    publish_device_requests_updated()


def _epoch_status(registry, target, now):
    c = links.links.c
    scope = ((c.binding == target['binding']) & (c.instance_id == target['instance']) &
             (c.subject == target['subject']) & (c.device_id == target['device']))
    rows = links.read_links(registry, scope, now, expected_epoch=target['epoch'])
    if not rows or not links.usable_epoch(target['epoch']):
        return None, None, None
    row, = rows
    if row['link_state'] == 'usable':
        return False, row['last_seen'] + links.IDLE, row['grant_id']
    if row['link_state'] == 'indeterminate':
        return None, None, None
    return True, None, None


@contextmanager
def _writers(*, open_source=None):
    open_source = serving_resolver(open_source)
    with get_cached_sqlite_engine().begin() as registry:
        registry.exec_driver_sql('BEGIN IMMEDIATE')
        marker = service._incarnation(registry)
        if marker is None:
            yield registry, None
        else:
            from storage.device_health_retirement import paired
            store = paired(registry,open_source).mobile_store() if open_source is not None else MobileStore(existing_only=True)
            with store.transaction() as private:
                queue.require_incarnation(private, json.loads(marker))
                yield registry, private


def _link_due(private, epoch, horizon, now, grant_id):
    return min(_family_due(private, epoch, horizon, now, health, grant_id) for health in (False, True))


def _family_due(private, epoch, horizon, now, health, grant_id):
    if health and grant_id is not None and private.execute(
            'SELECT 1 FROM channel_health_proposals WHERE id=? AND applied=0', (grant_id,)).fetchone():
        return now  # crash after publication, before activation/reoffer or its wake
    if private.execute('SELECT 1 FROM channel_requests WHERE ' + _OWED + _FAMILY[health] + ' LIMIT 1', (epoch,)).fetchone():
        return now
    deadline = queue.next_deadline(private, epoch, health=health)
    return min(horizon, deadline) if deadline is not None else horizon


def _maintain(_wake_hint, *, open_source=None):
    """Collect disposed history. Schedule each retirement separately from the inventory scan."""
    ready, retirement = [], []
    with _writers(**({'open_source':open_source} if open_source is not None else {})) as (registry, private):
        if private is None:
            return ready
        now = time.time()
        queue.collect(private, now)
        for target in private.execute('SELECT * FROM channel_epochs'):
            ended, horizon, grant = _epoch_status(registry, target, now)
            if ended:
                retirement.append(dict(target))
            elif ended is False:
                for health in (False, True):
                    if _family_due(private, target['epoch'], horizon, now, health, grant) <= now:
                        ready.append({**dict(target), 'health': health})
    for hint in retirement:
        from storage import device_health_retirement as retire
        retire.end_idle(hint)
        epoch = hint['epoch']
        with _writers(**({'open_source':open_source} if open_source is not None else {})) as (registry, private):
            if private is not None:
                target = private.execute('SELECT * FROM channel_epochs WHERE epoch=?', (epoch,)).fetchone()
                now = time.time()  # after both writers, not when the hint was computed
                if target and _epoch_status(registry, target, now)[0] is True:
                    queue.retire(private, target, now)
    return ready


def next_wake(now, *, defer_cleanup=False, source=None, open_source=None):
    """Read only scheduling metadata. An absent store or pre-channel schema needs no job."""
    open_source = serving_resolver(open_source)
    from storage import device_health_retirement as retire
    with get_cached_sqlite_engine().connect() as registry:
        if open_source is not None:
            registry.exec_driver_sql('BEGIN')
        from storage.device_health_personal import obligations
        if (retire.pending(registry) is not None or retire.pending_withdrawal(registry) is not None
                or (not defer_cleanup and next(obligations(registry), None))
                or (not defer_cleanup and retire.cleanup_due(registry))):
            return now
        marker = service._incarnation(registry)
        if marker is None:
            return None
        if open_source is not None:
            source = retire.paired(registry,open_source)
            with source.mobile_store().transaction(read_only=True) as db:
                return _queue_wake(registry,db,marker,now)
    path = existing_mobile_store_path(source=source) if source is not None else mobile_store_path()
    if path is None:
        raise MobileError('private_storage_unavailable', 503)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise MobileError('private_storage_unavailable', 503) from None
    if path.parent.is_symlink() or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        raise MobileError('private_storage_unavailable', 503)
    with get_cached_sqlite_engine().connect() as registry, closing(open_mobile_reader(path, source=source)) as db:
        marker = service._incarnation(registry)
        if marker is None:
            return None
        db.row_factory = sqlite3.Row
        return _queue_wake(registry,db,marker,now)


def _queue_wake(registry, db, marker, now):
    queue.require_incarnation(db,queue.marker_identity(marker))
    gc = queue.collection_due(db)
    deadlines = [] if gc is None else [gc]
    for target in db.execute('SELECT * FROM channel_epochs'):
        retired, horizon, grant = _epoch_status(registry, target, now)
        if retired:
            return now
        if retired is False:
            deadlines.append(_link_due(db, target['epoch'], horizon, now, grant))
    return min(deadlines, default=None)


def _waiter_status(waiter):
    if not isinstance(waiter, str) or not re.fullmatch('[0-9a-f]{32}', waiter):
        return 'unknown'
    return probe_lock_holder(mobile_store_path().parent / 'waiters' / (waiter + '.lock'))


def _same_pool(owner, hint):
    return (hint['binding'], hint['instance']) == (owner.binding, owner.instance)


def _target(db, owner, now, hint):
    """A scan hint never establishes authority. Bind only this exact target to the final gate."""
    if not _same_pool(owner, hint):
        return None
    c = links.links.c
    scope = (links.scoped(links.links, owner, hint['device'], link_subject=hint['subject']) & (c.pairing_epoch == owner.pairing_epoch) &
             c.credential_hash.is_not(None))
    rows = links.read_links(db, scope, now, expected_epoch=hint['epoch'])
    return service._used(rows[0]) if rows and rows[0]['link_state'] == 'usable' else None


@contextmanager
def _release_family(caller, hint, *, callback=False, open_source=None, release_schedule=None):
    if hint['health']:
        from core.handlers.device_health_transaction import live_writer
        with live_writer(callback=callback, **({'open_source':open_source} if open_source is not None else {})) as w:
            row = _target(w.reg, w.owner, w.now, hint)
            if row is not None:
                w.service_link = row
                try:
                    w.reconcile_work(row)
                except MobileError as exc:
                    if exc.code in {'grant_retired', 'instance_eligibility_unavailable'}:
                        raise TargetVeto() from None  # this link's grant/association, not a store or proof failure
                    raise
            yield w.reg, w.private, w.owner, w.now, row
    else:
        if open_source is not None and release_schedule is None:
            raise MobileError('private_storage_unavailable',503)  # never switch to a released queue
        with (release_schedule or service._release)(ctx=caller, existing_queue=True, callback=callback) as (db, private, owner, now, _):
            yield db, private, owner, now, _target(db, owner, now, hint)


def _scan_link(caller, hint, **selection):
    with _release_family(caller, hint, **selection) as (db, private, owner, now, row):
        if row is None:
            return []
        expired = queue.expire(private, service._target(row), now, schedule_only=not hint['health'], health_only=hint['health'])
        ids = [r[0] for r in private.execute('SELECT id FROM channel_requests WHERE ' + _OWED + _FAMILY[hint['health']]
                                             + ' ORDER BY ended,id', (row['epoch'],))]
    if expired and hint['health']:
        from core.handlers.device_health_transaction import changed as notify
        notify()
    return ids


def _committed(db, req):
    run = db.execute(select(agent_runs.c.run_type, agent_runs.c.source_kind, agent_runs.c.session_id,
                            agent_runs.c.source_actor).where(agent_runs.c.id == req['callback_run'])).first()
    if run is None:
        return False
    if tuple(run) != ('agent_run', 'callback', req['session_id'], 'device:' + req['id']):
        raise MobileError('private_storage_unavailable', 503)
    return True


def _request(private, owner, hint, rid):
    if not _same_pool(owner, hint):
        return None
    req = queue.find_request(private, rid, instance=owner.instance, subject=hint['subject'],
                             device_id=hint['device'], epoch=hint['epoch'])
    if (req is not None and req['operation'] in (wire.HEALTH if hint['health'] else wire.SCHEDULE) and req['state'] in _TERMINALS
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


def _dispatch(store, caller, hint, rid, **selection):
    from core.scheduled_tasks import UnresolvableSessionTarget, enqueue_session_callback

    with _release_family(caller, hint, callback=True, **selection) as (db, private, owner, now, row):
        if row is None:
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
        facts = wire.callback_facts(req)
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
    with _release_family(caller, hint, **selection) as (db, private, owner, now, row):
        if row is None:
            return False
        req = _request(private, owner, hint, rid)
        if req is not None and _committed(db, req):
            _disposition(private, req, 'sent')
    return True


def recover_paired(request_store):
    """Service entry: resolve the paired store again in each operation's registry transaction."""
    from functools import partial
    from storage.device_cutover import open_paired_source

    return recover(request_store, open_source=open_paired_source,
                   release_schedule=partial(service._release, open_source=open_paired_source))


def recover(request_store, *, open_source=None, release_schedule=None):
    if open_source is None:
        open_source = serving_resolver()
        if open_source is not None and release_schedule is None:
            from functools import partial
            release_schedule = partial(service._release, open_source=open_source)
    storage = {'open_source':open_source} if open_source is not None else {}
    selection = {**storage,'release_schedule':release_schedule} if storage else {}
    from storage import device_health_retirement as retire, device_health_personal as personal
    with get_cached_sqlite_engine().connect() as reg:
        orders = list(personal.obligations(reg))
        pending = retire.pending(reg)
        withdrawal = retire.pending_withdrawal(reg)
    health_unavailable = False
    try:
        retire.finish_erase(pending, **storage)
        retire.finish_withdrawal(withdrawal, **storage)
    except MobileError:
        # The Health decision stays fenced. Scheduling proves its own queue
        # incarnation below; a Health-only file mismatch is not its refusal.
        health_unavailable = True
    deferred = False if health_unavailable else retire.finish_cleanup(**storage)
    if open_source is not None and not health_unavailable:
        try:
            personal.partition.recover(open_source)
        except (MobileError, OSError, sqlite3.Error):
            deferred = True
    for key, raw in orders:
        try:
            if key.startswith(personal.sources.CLEAR_PERSON):
                personal.finish((key, raw), open_source=open_source)
            else:
                retire.finish_withdrawal(raw, key=key, **storage)
        except (MobileError, OSError, sqlite3.Error):
            deferred = True
    now = time.time()
    due = next_wake(now, **storage)
    if due is None or due > now:
        return due, False
    caller = service.Invocation(None, instance_owner_context())
    delivered = False
    for hint in _maintain(now, **storage):
        if hint['health'] and health_unavailable:
            continue
        try:
            ready = _scan_link(caller, hint, **selection)
        except LiveOwnerUnavailable:
            health_unavailable = True
            continue
        except TargetVeto:
            continue
        count = 0
        for rid in ready:
            try:
                if _dispatch(request_store, caller, hint, rid, **selection):
                    delivered = True
                    count += 1
            except LiveOwnerUnavailable:
                health_unavailable = True
                break
            except (TargetVeto, _DispatchDeferred):
                continue
            if count == 100:
                break
    # Common proof and store failures propagate to periodic reconciliation. Held
    # waiters, local vetoes and temporarily unrestorable callbacks stay owed.
    now = time.time()
    # An unprovable retired identity stays fenced for periodic reconciliation;
    # it does not create a tight wake loop or suppress another link's deadline.
    due = next_wake(now, defer_cleanup=True, **storage) if deferred else next_wake(now, **storage)
    return (now + 5 if due is not None and due <= now else due), delivered
