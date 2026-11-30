"""Deadline scheduling hints and authorized dispatch for private schedule continuations."""
from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
import stat
import time

from sqlalchemy import select

from core import device_channel_contract as wire
from core.handlers import device_schedule as service
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.lock import probe_lock_holder
from storage.mobile_store import mobile_store_path
from storage.resource_access_service import (metadata_allows_harness_runtime, resource_user_context_from_metadata,
                                             ResourceAccessError)
from vibe.authorization import instance_owner_context


_TERMINALS = {'done', 'failed', 'declined', 'expired', 'canceled'}
_REASONS = {'deadline_elapsed', 'withdrawn', 'permission_denied', 'user_denied', 'failed', 'expired', 'cancelled'}


def changed():
    from core.inbox_events import publish_definitions_updated
    publish_definitions_updated(definition_type='device-channel')


def _epoch_status(registry, target, now):
    row = registry.execute(select(links.links.c.epoch, links.links.c.revoked_at, links.links.c.last_seen).where(
        links.links.c.binding == target['binding'], links.links.c.instance_id == target['instance'],
        links.links.c.subject == target['subject'], links.links.c.device_id == target['device'])).first()
    if row is None:
        return None, None  # no positive witness of either continuity or retirement
    if row.revoked_at is not None and links.usable_epoch(target['epoch']):
        return True, None
    if not (links.usable_epoch(row.epoch) and links.usable_epoch(target['epoch'])):
        return None, None
    if row.epoch != target['epoch']:
        return True, None
    horizon = links.idle_cutoff(row.last_seen, now)
    return (None, None) if horizon is None else (horizon <= now, horizon)


def _maintain(now):
    from storage.mobile_store import MobileStore
    with get_cached_sqlite_engine().begin() as registry:
        registry.exec_driver_sql('BEGIN IMMEDIATE')
        marker = service._incarnation(registry)
        if marker is None:
            return
        with MobileStore(existing_only=True).transaction() as private:
            queue.require_incarnation(private, json.loads(marker))
            queue.collect(private, now)
            for target in private.execute('SELECT * FROM channel_epochs').fetchall():
                retired, _ = _epoch_status(registry, target, now)
                if retired:
                    queue.retire(private, target['epoch'], now)
                    break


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
            if retired is None:
                continue
            deadlines.append(horizon)
            epoch = target['epoch']
            deadline = queue.schedule_deadline(db, epoch)
            if deadline is not None:
                deadlines.append(deadline)
            candidate = db.execute("SELECT 1 FROM channel_requests WHERE epoch=? AND ended IS NOT NULL "
                "AND operation IN ('alarm.create','alarm.cancel','reminder.create','reminder.cancel') "
                "AND continuation IN ('pending','claimed') LIMIT 1", (epoch,)).fetchone()
            if candidate:
                return now
    return min(deadlines, default=None)


def _waiter_status(waiter):
    if not isinstance(waiter, str) or not re.fullmatch('[0-9a-f]{32}', waiter):
        return 'unknown'
    return probe_lock_holder(mobile_store_path().parent / 'waiters' / (waiter + '.lock'))


def recover(request_store):
    """Reconstruct the next deadline; no external IPC, waits or enqueue under either DB lock."""
    from core.scheduled_tasks import enqueue_session_callback

    now = time.time()
    due = next_wake(now)
    if due is None or due > now:
        return due, False
    _maintain(now)
    due = next_wake(now)
    if due is None or due > now:
        return due, False
    caller = service.Invocation(None, instance_owner_context())
    ready = []
    with service._release(ctx=caller, existing_queue=True) as (db, private, owner, now, _):
        for row in service._rows(db, owner, now):
            if not service._usable(row, now):
                continue  # Neither expire nor claim this epoch; siblings remain independent.
            expired = queue.expire(private, row['epoch'], now, schedule_only=True)
            batch_size = 0
            for req in private.execute("SELECT id,waiter,waiter_until FROM channel_requests WHERE epoch=? AND ended IS NOT NULL "
                    "AND continuation IN ('pending','claimed') AND operation IN "
                    "('alarm.create','alarm.cancel','reminder.create','reminder.cancel') ORDER BY ended,id",
                    (row['epoch'],)):
                if req['waiter']:
                    disposition = _waiter_status(req['waiter'])
                    if disposition == 'held' or (disposition != 'free' and now < (req['waiter_until'] or now)):
                        continue
                ready.append(req['id'])
                batch_size += 1
                if batch_size == 100:
                    break
            if expired or batch_size:
                service._used(row)
    delivered = False
    for rid in ready:
        with service._release(ctx=caller, existing_queue=True, callback=True) as (db, private, owner, now, _):
            row, req = service._stored_schedule(private, db, owner, now, rid)
            if req['operation'] not in wire.SCHEDULE or req['state'] not in _TERMINALS or not req['session_id']:
                continue
            try:
                metadata = json.loads(req['invocation_metadata'])
                if not isinstance(metadata, dict) or not metadata_allows_harness_runtime(metadata):
                    raise ValueError('invalid initiating authority')
                authority = resource_user_context_from_metadata(metadata) if metadata else instance_owner_context()
                if authority is None or (authority.is_remote and authority.instance_id != owner.instance):
                    raise ValueError('unavailable initiating authority')
                service._session(db, req['session_id'], authority, edit=True)
            except (MobileError, ResourceAccessError, TypeError, ValueError):
                private.execute("UPDATE channel_requests SET continuation='consumed' WHERE id=?", (rid,))
                continue
            # Report the status of already-admitted work even when new phone
            # scheduling is off. A live waiter, not the schedule switch, defers a callback.
            if not queue.claim_callback(private, req, now, waiter_status=_waiter_status):
                continue
            facts = {k: req[k] for k in ('id', 'operation', 'state')}
            if req['reason'] in _REASONS:
                facts['reason'] = req['reason']
            sid, run, epoch = req['session_id'], req['callback_run'], row['epoch']
            # Insert into agent_runs using the very registry writer that admitted
            # this epoch and Session. Mark sent only AFTER that transaction commits.
            accepted = enqueue_session_callback(request_store, session_id=sid, message=json.dumps(facts),
                                                source_actor=f'device:{rid}', run_id=run, serving_conn=db, metadata=metadata)
        if accepted is not None:
            delivered = True
            with service._release(ctx=caller, existing_queue=True) as (_, private, _, _, _):
                private.execute("UPDATE channel_requests SET continuation='sent' WHERE id=? AND epoch=? "
                                "AND callback_run=? AND continuation='claimed'", (rid, epoch, run))
    now = time.time()
    due = next_wake(now)
    return (now + 5 if due is not None and due <= now else due), delivered
