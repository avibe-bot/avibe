"""Retirement under the registry writer. Only an explicit root erase deletes days here.

The registry and Health file commit independently. Recovery is allowed to
finish a stored decision, never to invent one from missing evidence.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import secrets
import sqlite3
import time

from sqlalchemy import select

from config.v2_config import config_file_lock
from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_health_source as sources, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, existing_mobile_store_path
from storage.models import state_meta


@contextmanager
def writer():
    with config_file_lock(), get_cached_sqlite_engine().begin() as reg:
        reg.exec_driver_sql('BEGIN IMMEDIATE')
        yield reg


_CLEANUP = 'device.health.retire.v1:'


def _cleanup_scope():
    return state_meta.c.key.between(_CLEANUP, _CLEANUP + '\uffff')


def cleanup_due(reg):
    return reg.scalar(select(state_meta.c.key).where(_cleanup_scope()).limit(1)) is not None


def record_end(reg, match, now):
    """Capture a *published grant* before the link fence removes its identity."""
    if not device_channel_release.SHIPS_V1:
        return
    c = links.links.c
    for instance, binding, pairing in reg.execute(select(c.instance_id,c.binding,c.pairing_epoch).where(
            match, c.grant_id.is_not(None)).distinct()):
        owner = observed_owner(reg,(instance,binding,pairing))
        slot = sources.slot(reg,owner) if owner else None
        if not slot or slot['kind'] != 'grant':
            continue
        g = sources.data.Grant(**slot['grant'])
        if reg.scalar(select(c.device_id).where(match,c.instance_id == g.instance,c.binding == g.binding,
                c.pairing_epoch == g.pairing,c.subject == g.account,c.device_id == g.device,c.epoch == g.epoch,
                c.grant_id == g.id,c.grant_revision == g.revision,c.health_device_id == g.mobile)):
            sources._set_meta(reg,_CLEANUP + g.id,slot['grant'],now)


def end_idle(target):
    """Fence only the positively idle, still-published incarnation before queue retirement."""
    if not device_channel_release.SHIPS_V1:
        return
    c = links.links.c
    with writer() as reg:
        now = int(time.time())
        scope = ((c.binding == target['binding']) & (c.instance_id == target['instance']) &
                 (c.subject == target['subject']) & (c.device_id == target['device']))
        rows = links.read_links(reg,scope,now,expected_epoch=target['epoch'])
        if rows and rows[0]['link_state'] == 'idle-expired':
            links.revoke(reg,scope & (c.epoch == target['epoch']) & c.grant_id.is_not(None),now)


def finish_cleanup():
    with get_cached_sqlite_engine().connect() as reg:
        hints = list(reg.scalars(select(state_meta.c.key).where(_cleanup_scope()).limit(128)))
    deferred = False
    for key in hints:
        with writer() as reg:
            raw = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
            if raw is None:
                continue
            try:
                g = sources.data.Grant(**json.loads(raw))
                if key != _CLEANUP + g.id:
                    raise ValueError
            except (ValueError,TypeError,KeyError,RecursionError):
                deferred = True
                continue  # No trusted retired identity; leave its journal entry untouched.
            c = links.links.c
            successor = reg.scalar(select(c.grant_id).where(c.health_device_id == g.mobile,c.grant_id.is_not(None)))
            if not successor:
                store = MobileStore(existing_only=True)
                with store.transaction() as db:
                    queue.require_incarnation(db,_queue_id(reg))
                    proposal = db.execute('SELECT 1 FROM channel_health_proposals WHERE id=? AND identity=?',
                                          (g.id,g.identity)).fetchone()
                    if not proposal:
                        deferred = True
                        continue  # One missing proposal cannot retire another phone or stall its work.
                    if db.execute('SELECT 1 FROM devices WHERE id=? AND instance_id=? AND owner_subject=? AND revoked_at IS NULL',
                                  (g.mobile,g.instance,g.owner)).fetchone():
                        store.revoke_locked(db, device_id=g.mobile,caller='device_sign_out')
            reg.execute(state_meta.delete().where(state_meta.c.key == key, state_meta.c.value_json == raw))
    return deferred


def _queue_id(reg):
    from core.handlers.device_schedule import _incarnation
    marker = _incarnation(reg)
    return queue.marker_identity(marker) if marker is not None else None


def _file_id():
    path = existing_mobile_store_path()
    if path is not None:
        st = path.stat()
        return [st.st_dev, st.st_ino]
    return None


def pending(reg):
    return reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == sources.ERASE_ROOT))


def begin_erase(reg, *, caller, session=None):
    """C→R. The caller has already authorized this explicit clear (or sealed reset)."""
    if not device_channel_release.SHIPS_V1:
        raise MobileError('not_found', 404)
    existing = pending(reg)
    if existing is not None:
        return existing
    identity, incarnation = _file_id(), _queue_id(reg)
    # A lost registered file is not an empty root. Its durable queue id
    # remains a recovery witness: fence now, and wait for that file to return.
    intent = dict(nonce=secrets.token_hex(16), file=identity, queue=incarnation, caller=caller, session=session,
                  at=datetime.now(timezone.utc).isoformat())
    sources._set_meta(reg, sources.ERASE_ROOT, intent, time.time())
    # This user requested the entire data root, not just the present binding.
    # Only Health authority is withdrawn; links, installation codes and schedules survive.
    c = links.links.c
    reg.execute(links.links.update().where(c.revoked_at.is_(None)).values(grant_id=None,grant_revision=c.grant_revision+1))
    reg.execute(links.codes.update().where(links.codes.c.kind == 'consent').values(digest=None))
    reg.execute(links.digests.update().where(links.digests.c.state == 'adoptable').values(state='adoption_spent'))
    reg.execute(state_meta.delete().where(_cleanup_scope()))
    for prefix in ('device.health.source.v1:', 'device.health.legacy-interval.v1:', 'device.health.displaced.v1:'):
        reg.execute(state_meta.delete().where(state_meta.c.key.startswith(prefix)))
    return pending(reg)


def _cancel_health(db, now, *, instance=None, session=None):
    # End the queue's own typed rows. Its mixed disposition trigger and
    # collector, not this eraser, own retention and callback disposition.
    epochs = db.execute('SELECT * FROM channel_epochs'+(' WHERE instance=?' if instance is not None else ''),
                        (instance,) if instance is not None else ())
    for target in epochs:
        sql = ("SELECT * FROM channel_requests WHERE epoch=? AND ended IS NULL AND state IN (?,?) "
               "AND operation IN ('health.connect','health.refresh')")
        for raw in db.execute(sql,(target['epoch'],*queue.PENDING)).fetchall():
            req = queue.decode_row(raw,instance=target['instance'],subject=target['subject'],device_id=target['device'])
            if req is None:
                raise MobileError('private_storage_unavailable',503)
            queue._end(db, req, 'canceled', 'withdrawn', now, consume=bool(session and session == req['session_id']))


def _purge(store, intent, registered_queue):
    now = time.time()
    with store.transaction() as db:
        if registered_queue is not None:
            queue.require_incarnation(db, registered_queue)
            _cancel_health(db, now, session=intent['session'])
        store.revoke_locked(db, caller=intent['caller'], session_id=intent['session'], erase_at=intent['at'])
        # The released full revoke did not zero sequence/frontier evidence on
        # already-ended devices. Explicit erase must include these too.
        db.execute('UPDATE devices SET device_seq=0 WHERE device_seq!=0')
        db.execute('DELETE FROM health_history_gaps')
        db.execute('DELETE FROM health_history')
        for table in ('channel_health_recent', 'channel_health_attempts', 'channel_health_proposals'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute('DELETE FROM ' + table)


def finish_erase(expected):
    """A stale worker may not begin another erase, even after re-pair/re-enrollment."""
    if expected is None or not device_channel_release.SHIPS_V1:
        return
    with writer() as reg:
        if pending(reg) != expected:
            return
        try:
            intent = json.loads(expected)
            valid = (set(intent) == {'nonce','file','queue','caller','session','at'} and links.usable_epoch(intent['nonce'])
                     and datetime.fromisoformat(intent['at']).tzinfo is not None
                     and (intent['queue'] is None or links.usable_epoch(intent['queue']))
                     and isinstance(intent['caller'], str) and (intent['session'] is None or isinstance(intent['session'],str))
                     and (intent['file'] is None or isinstance(intent['file'], list) and len(intent['file']) == 2
                          and all(type(n) is int and n >= 0 for n in intent['file'])))
        except (TypeError, ValueError, RecursionError, KeyError):
            valid = False
        registered_queue = _queue_id(reg)
        if not valid or (intent['queue'] is not None and intent['queue'] != registered_queue):
            raise MobileError('private_storage_unavailable', 503)
        # A schedule command can install its first queue during a legacy-only
        # erase. Never redirect a frozen file, or purge a newly created file
        # when no file was in scope. Existing queues always match both markers.
        if intent['file'] is not None or intent['queue'] is not None:
            path = existing_mobile_store_path()
            if path is None or (intent['file'] is not None and intent['file'] != _file_id()):
                raise MobileError('private_storage_unavailable', 503)
            # MobileStore's existing-only constructor may initialize an empty
            # file. Verify this is really the frozen store BEFORE opening it for write.
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
                if registered_queue is not None:
                    queue.require_incarnation(db, registered_queue)
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='health_days'").fetchone():
                    raise MobileError('private_storage_unavailable',503)
            _purge(MobileStore(existing_only=True), intent, registered_queue)
        reg.execute(state_meta.delete().where(state_meta.c.key == sources.ERASE_ROOT, state_meta.c.value_json == expected))


def erase(*, caller, session=None):
    with writer() as reg:
        intent = begin_erase(reg, caller=caller, session=session)
    finish_erase(intent)
    return {'purged': True}


def observed_owner(reg, scope):
    instance, binding, pairing = scope
    c = links.observations.c
    subject = reg.scalar(select(c.subject).where(c.binding == binding, c.instance_id == instance,
                                                 c.pairing_epoch == pairing, c.applied > 0))
    return links.Owner(binding, instance, subject, pairing) if subject else None


def _unindexed_target(reg, scope, owner):
    """Inspect only the released active enrollment. A refusal cannot migrate or write it."""
    path = existing_mobile_store_path()
    if path is None:
        if _queue_id(reg) is not None:
            raise MobileError('private_storage_unavailable',503)
        return None, None
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        row = db.execute('SELECT id,instance_id,credential_hash FROM devices WHERE revoked_at IS NULL '
                         'ORDER BY created_at DESC LIMIT 1').fetchone()
    if row is None:
        return None, None
    mid, instance, digest = row
    if instance != scope[0] or not sources.valid_digest(digest):
        raise MobileError('instance_eligibility_unavailable',503)
    a = sources.associations.c
    match = (a.mobile_id == mid) & (a.binding == scope[1]) & a.linked_at.is_not(None) & a.cleanup_pending.is_(None)
    if owner:
        match &= a.subject == owner.subject
    logical = reg.scalar(select(a.device_id).where(match))
    return (mid, digest), logical


def withdraw(reg, owner, *, scope, device=None, session=None, caller='devices', mobile=None):
    """Already-authorized withdrawal. Resolve the exact target before fencing any offer."""
    if pending(reg) is not None:
        raise MobileError('instance_eligibility_unavailable',503)
    now = time.time()
    src = sources.current(reg, owner, now) if owner else sources.Source('initial')
    source_device = src.grant.device if src.grant else src.legacy['device'] if src.legacy else None
    mid = src.prior_mobile if src.grant or src.legacy else None
    unindexed = None
    if src.stamp == 'initial':
        unindexed, source_device = _unindexed_target(reg, scope, owner)
        mid = unindexed[0] if unindexed else None
    if (device is not None and device != source_device) or (mobile is not None and mobile != mid):
        return {'disconnected': False, 'reason': 'not_source'}
    if src.legacy:
        sources.end_legacy(reg, owner, src.legacy, now)
    c = links.links.c
    instance,binding,pairing = scope
    pool = (c.instance_id == instance) & (c.binding == binding) & (c.pairing_epoch == pairing)
    reg.execute(links.links.update().where(pool, c.revoked_at.is_(None)).values(grant_id=None,grant_revision=c.grant_revision+1))
    code = links.codes.c
    reg.execute(links.codes.update().where(code.instance_id == instance, code.binding == binding,
                code.pairing_epoch == pairing, code.kind == 'consent').values(digest=None))
    identity = _queue_id(reg)
    if identity is not None or mid is not None:
        store = MobileStore(existing_only=True)
        with store.transaction() as db:
            if identity is not None:
                queue.require_incarnation(db, identity)
                _cancel_health(db, now, instance=instance, session=session)
            if unindexed:
                row = db.execute('SELECT id,credential_hash FROM devices WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT 1').fetchone()
                if not row or tuple(row) != unindexed:
                    raise MobileError('instance_eligibility_unavailable',503)
            if mid is not None and (unindexed or db.execute('SELECT 1 FROM devices WHERE id=? AND instance_id=? AND owner_subject=? '
                    'AND revoked_at IS NULL', (mid, instance, owner.subject)).fetchone()):
                store.revoke_locked(db, device_id=mid, caller=caller, session_id=session)
    return {'disconnected': mid is not None}
