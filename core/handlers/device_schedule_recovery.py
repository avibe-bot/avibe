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
from vibe.authorization import AuthorizationContext, instance_owner_context


_TERMINALS = {'done', 'failed', 'declined', 'expired', 'canceled'}
_REASONS = {'deadline_elapsed', 'withdrawn', 'permission_denied', 'user_denied', 'failed', 'expired', 'cancelled'}


def changed():
    from core.inbox_events import publish_definitions_updated
    publish_definitions_updated(definition_type='device-channel')


def next_wake(now):
    """Read only scheduling metadata. An absent store or pre-channel schema needs no job."""
    path = mobile_store_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if path.parent.is_symlink() or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        raise MobileError('private_storage_unavailable', 503)
    with get_cached_sqlite_engine().connect() as db:
        epochs = db.scalars(select(links.links.c.epoch).where(links.links.c.revoked_at.is_(None),
            links.links.c.credential_hash.is_not(None), links.links.c.last_seen > now-links.IDLE)).all()
    if not epochs:
        return None
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_requests'").fetchone():
            return None
        deadlines = []
        for epoch in epochs:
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
    caller = service.Invocation(None, instance_owner_context())
    ready = []
    with service._release(ctx=caller, existing_queue=True) as (db, private, owner, now, _):
        for row in service._rows(db, owner, now):
            queue.expire(private, row['epoch'], now, schedule_only=True)
            for req in private.execute("SELECT id FROM channel_requests WHERE epoch=? AND ended IS NOT NULL "
                    "AND continuation IN ('pending','claimed') AND operation IN "
                    "('alarm.create','alarm.cancel','reminder.create','reminder.cancel') ORDER BY ended,id LIMIT 100",
                    (row['epoch'],)):
                ready.append(req['id'])
    delivered = False
    for rid in ready:
        with service._release(ctx=caller, existing_queue=True) as (db, private, owner, now, _):
            row, req = service._stored_schedule(private, db, owner, now, rid)
            if req['operation'] not in wire.SCHEDULE or req['state'] not in _TERMINALS or not req['session_id']:
                continue
            try:
                service._session(db, req['session_id'], AuthorizationContext(instance_role='owner',
                    subject=owner.subject, instance_id=owner.instance, is_remote=True), edit=True)
            except MobileError:
                private.execute("UPDATE channel_requests SET continuation='consumed' WHERE id=?", (rid,))
                continue
            if not queue.claim_callback(private, req, now, waiter_status=_waiter_status):
                continue
            facts = {k: req[k] for k in ('id', 'operation', 'state')}
            if req['reason'] in _REASONS:
                facts['reason'] = req['reason']
            sid, run, epoch = req['session_id'], req['callback_run'], row['epoch']
        accepted = enqueue_session_callback(request_store, session_id=sid, message=json.dumps(facts),
                                            source_actor=f'device:{rid}', run_id=run)
        if accepted is not None:
            delivered = True
            with service._release(ctx=caller, existing_queue=True) as (_, private, _, _, _):
                private.execute("UPDATE channel_requests SET continuation='sent' WHERE id=? AND epoch=? "
                                "AND callback_run=? AND continuation='claimed'", (rid, epoch, run))
    now = time.time()
    due = next_wake(now)
    return (now + 5 if due is not None and due <= now else due), delivered
