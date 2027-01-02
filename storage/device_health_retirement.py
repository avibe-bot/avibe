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
from sqlalchemy.exc import StatementError

from vibe.system_secrets import remote_config_lock as config_file_lock
from core import device_channel_release
from core.mobile_health_contract import MobileError, PairedSourceLocked
from storage import device_channel_registry as links, device_health_source as sources, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, existing_mobile_store_path, open_mobile_reader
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


_DESCRIPTOR_ERRORS = (KeyError, TypeError, ValueError, OverflowError, RecursionError)


def record_end(reg, match, now, classified):
    """Capture a *published grant* before the link fence removes its identity."""
    if not device_channel_release.SHIPS_V1:
        return
    c = links.links.c
    # Use revoke's classified projection. Idle/ended rows disclose only a
    # device ID: it is a lookup hint, never evidence for private cleanup.
    candidates = {r['device_id'] for r in classified
                  if r.get('grant_id') or r['link_state'] in ('idle-expired', 'ended')}
    if not candidates:
        return
    # The link has no owner or proposal seal. Only its matching published slot
    # can supply them. Read descriptors as bytes: one bad descriptor never
    # vetoes a credential end or authorizes guessed private cleanup.
    for key, raw in sources.publications(reg):
        try:
            slot = json.loads(raw)
            if slot['kind'] != 'grant':
                continue
            g = sources.published_grant(slot)
            if g.device not in candidates or key not in (sources.grant_key(g), sources._slot_key(sources.grant_owner(g))):
                continue
            exact = (match & (c.instance_id == g.instance) & (c.binding == g.binding) & (c.pairing_epoch == g.pairing)
                     & (c.subject == g.account) & (c.device_id == g.device) & (c.epoch == g.epoch)
                     & (c.grant_id == g.id) & (c.grant_revision == g.revision) & (c.health_device_id == g.mobile))
            if reg.scalar(select(links.link_state(now)).where(exact)) not in ('usable', 'ended', 'idle-expired'):
                continue
            cleanup_key, identity = _CLEANUP + g.id, g.identity
        except _DESCRIPTOR_ERRORS:
            continue
        except (StatementError, sqlite3.InterfaceError, sqlite3.ProgrammingError) as exc:
            # SQLAlchemy wraps both bind failures and actual database errors.
            # Only an unrepresentable input is grounds to skip this descriptor.
            cause = exc.orig if isinstance(exc, StatementError) else exc
            if isinstance(cause, _DESCRIPTOR_ERRORS) or (isinstance(cause, (sqlite3.InterfaceError, sqlite3.ProgrammingError))
                    and 'binding parameter' in str(cause).lower()):
                continue
            raise
        # Derivation above is read-only. A rejected descriptor leaves nothing
        # to roll back; a journal write or real database failure stays fatal.
        reg.execute(state_meta.insert().prefix_with('OR IGNORE').values(key=cleanup_key,
                    value_json=identity, updated_at=datetime.fromtimestamp(now, timezone.utc).isoformat()))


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


def paired(reg, opener):
    """An explicit paired opener must return evidence, never select the released policy on a miss."""
    if opener is None:
        return None
    from storage.device_cutover import CutoverNotReady, SealedSource
    from storage.device_cutover_admission import CutoverBusy, sqlite_contention
    try:
        source = opener(reg)
    except CutoverNotReady as exc:
        if isinstance(exc, CutoverBusy) and sqlite_contention(exc.__cause__):
            raise PairedSourceLocked() from None
        raise MobileError('private_storage_unavailable',503) from None
    if not isinstance(source, SealedSource):
        raise MobileError('private_storage_unavailable',503)
    return source


def finish_cleanup(*, open_source=None):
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
                source = paired(reg,open_source)
                store = source.mobile_store() if source is not None else MobileStore(existing_only=True)
                with store.transaction() as db:
                    queue.require_incarnation(db,_queue_id(reg))
                    proposal = db.execute('SELECT 1 FROM channel_health_proposals WHERE id=? AND identity=?',
                                          (g.id,g.identity)).fetchone()
                    if not proposal:
                        deferred = True
                        continue  # One missing proposal cannot retire another phone or stall its work.
                    if source is not None and g.account != g.owner:
                        from storage.device_health_partition import split
                        split(reg, db, _queue_id(reg))
                    where, args = sources.data._live_row(g, g.mobile, source)
                    if db.execute('SELECT 1 FROM devices WHERE ' + where, args).fetchone():
                        store.revoke_locked(db, device_id=g.mobile,caller='device_sign_out')
            reg.execute(state_meta.delete().where(state_meta.c.key == key, state_meta.c.value_json == raw))
    return deferred


def _queue_id(reg):
    from core.handlers.device_schedule import _incarnation
    marker = _incarnation(reg)
    return queue.marker_identity(marker) if marker is not None else None


def _file_id(source=None):
    path = existing_mobile_store_path(source=source)
    if path is not None:
        if source is not None:
            return source.cut
        st = path.stat()
        return [st.st_dev, st.st_ino]
    return None


def pending(reg):
    return reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == sources.ERASE_ROOT))


def pending_withdrawal(reg, key=sources.WITHDRAW_ROOT):
    return reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))


def begin_erase(reg, *, caller, session=None, source=None):
    """C→R. The caller has already authorized this explicit clear (or sealed reset)."""
    if not device_channel_release.SHIPS_V1:
        raise MobileError('not_found', 404)
    existing = pending(reg)
    if existing is not None:
        return existing
    incarnation = _queue_id(reg)
    identity = source.cut if source is not None and incarnation is not None else _file_id(source)
    # A lost registered file is not an empty root. Its durable queue id
    # remains a recovery witness: fence now, and wait for that file to return.
    intent = dict(nonce=secrets.token_hex(16), file=identity, queue=incarnation, caller=caller, session=session,
                  at=datetime.now(timezone.utc).isoformat())
    sources._set_meta(reg, sources.ERASE_ROOT, intent, time.time())
    _end_root(reg)
    return pending(reg)


def _end_root(reg):
    # Explicit full erase and a confirmed in-place transfer consume every
    # prior publication and personal order, never the shared schedule link.
    c = links.links.c
    reg.execute(links.links.update().where(c.revoked_at.is_(None)).values(grant_id=None,grant_revision=c.grant_revision+1))
    reg.execute(links.codes.update().where(links.codes.c.kind == 'consent').values(digest=None))
    reg.execute(links.digests.update().where(links.digests.c.state == 'adoptable').values(state='adoption_spent'))
    reg.execute(state_meta.delete().where(state_meta.c.key == sources.WITHDRAW_ROOT))  # full erase subsumes withdrawal
    reg.execute(state_meta.delete().where(_cleanup_scope()))
    from storage.device_health_access import PREFIX
    for prefix in (*sources.SLOT_PREFIXES, sources.CLEAR_PERSON, sources.WITHDRAW_PERSON, PREFIX,
                   'device.health.legacy-interval.v1:', 'device.health.displaced.v1:'):
        reg.execute(state_meta.delete().where(state_meta.c.key.startswith(prefix)))


def _cancel_health(db, now, *, instance=None, session=None, account=None):
    # End the queue's own typed rows. Its mixed disposition trigger and
    # collector, not this eraser, own retention and callback disposition.
    epochs = db.execute('SELECT * FROM channel_epochs'+(' WHERE instance=?' if instance is not None else ''),
                        (instance,) if instance is not None else ())
    for target in epochs:
        if account is not None and target['subject'] != account:
            continue
        sql = ("SELECT * FROM channel_requests WHERE epoch=? AND ended IS NULL AND state IN (?,?) "
               "AND operation IN ('health.connect','health.refresh')")
        for raw in db.execute(sql,(target['epoch'],*queue.PENDING)).fetchall():
            req = queue.decode_row(raw,instance=target['instance'],subject=target['subject'],device_id=target['device'])
            if req is None:
                raise MobileError('private_storage_unavailable',503)
            queue._end(db, req, 'canceled', 'withdrawn', now, consume=bool(session and session == req['session_id']))


def settle_fresh_transfer(reg, owner, ticket, opener, *, started):
    """Only the live sweep which recorded this transfer may erase the original root."""
    key = state_meta.c.key == sources.TRANSFER_ROOT
    raw = reg.scalar(select(state_meta.c.value_json).where(key))
    if raw != sources.data.encode([owner.instance, owner.binding, owner.pairing_epoch, owner.subject, ticket]):
        return
    if not links.observation_current(reg, owner, ticket):
        return
    source = paired(reg, opener)
    store = source.existing_store()
    registered = _queue_id(reg)
    if store is None and registered is not None:
        raise MobileError('private_storage_unavailable', 503)
    if store is not None:
        intent = dict(session=None, caller='owner-transfer', at=datetime.now(timezone.utc).isoformat())
        _purge(store, intent, registered, transfer_started=started)
    _end_root(reg)
    reg.execute(state_meta.delete().where(key, state_meta.c.value_json == raw))


def _purge(store, intent, registered_queue, *, transfer_started=None):
    from storage import mobile_read_proof as proof

    def require_fresh_ticket():
        if not 0 <= proof.suspend_elapsed() - transfer_started < 180:
            raise MobileError('instance_eligibility_unavailable', 503)

    now = time.time()
    with store.transaction(before_commit=require_fresh_ticket if transfer_started is not None else None) as db:
        if registered_queue is not None:
            queue.require_incarnation(db, registered_queue)
            _cancel_health(db, now, session=intent['session'])
        if transfer_started is not None:
            # The audit is private Health data too. Do not expose a former
            # owner's read history to the successor after lifting the fence.
            db.execute('DELETE FROM accesses')
        store.revoke_locked(db, caller=intent['caller'], session_id=intent['session'], erase_at=intent['at'])
        # The released full revoke did not zero sequence/frontier evidence on
        # already-ended devices. Explicit erase must include these too.
        db.execute('UPDATE devices SET device_seq=0 WHERE device_seq!=0')
        db.execute('DELETE FROM health_history_gaps')
        db.execute('DELETE FROM health_history')
        for table in ('channel_health_recent', 'channel_health_attempts', 'channel_health_proposals'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute('DELETE FROM ' + table)


def _verified_store(frozen_file, registered_queue, source=None):
    if source is not None:
        if frozen_file != source.cut:
            raise MobileError('private_storage_unavailable', 503)
        # The caller checks the seal and registered queue inside the destructive transaction.
        return source.mobile_store()
    path = existing_mobile_store_path()
    if path is None or (frozen_file is not None and frozen_file != _file_id()):
        raise MobileError('private_storage_unavailable', 503)
    # An existing-only writer may initialize or migrate the file. Check it read-only first.
    with closing(open_mobile_reader(path, source=source)) as db:
        if registered_queue is not None:
            queue.require_incarnation(db, registered_queue)
        days = getattr(db, 'private_tables', {}).get('health_days', 'health_days')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (days,)).fetchone():
            raise MobileError('private_storage_unavailable',503)
    return MobileStore(existing_only=True)


def finish_erase(expected, *, source=None, open_source=None):
    """A stale worker may not begin another erase, even after re-pair/re-enrollment."""
    if expected is None or not device_channel_release.SHIPS_V1:
        return
    with writer() as reg:
        if pending(reg) != expected:
            return
        if open_source is not None:
            source = paired(reg, open_source)
        try:
            intent = json.loads(expected)
            valid = (set(intent) == {'nonce','file','queue','caller','session','at'} and links.usable_epoch(intent['nonce'])
                     and datetime.fromisoformat(intent['at']).tzinfo is not None
                     and (intent['queue'] is None or links.usable_epoch(intent['queue']))
                     and isinstance(intent['caller'], str) and (intent['session'] is None or isinstance(intent['session'],str))
                     and (intent['file'] is None or isinstance(intent['file'], str) and links.usable_epoch(intent['file'])
                          or isinstance(intent['file'], list) and len(intent['file']) == 2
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
            _purge(_verified_store(intent['file'], registered_queue, source), intent, registered_queue)
        reg.execute(state_meta.delete().where(state_meta.c.key == sources.ERASE_ROOT, state_meta.c.value_json == expected))


def erase(*, caller, session=None, open_source=None):
    with writer() as reg:
        if caller == 'binding-reset' and open_source is not None:
            from storage.device_legacy_provider import predecessor_health_absent, serving_layout
            if serving_layout(reg) == 'predecessor' and predecessor_health_absent(reg):
                return {'purged': True}  # No private root or main obligation on this snapshot.
        intent = begin_erase(reg, caller=caller, session=session, source=paired(reg, open_source))
    finish_erase(intent, open_source=open_source)
    return {'purged': True}


def observed_owner(reg, scope):
    instance, binding, pairing = scope
    c = links.observations.c
    subject = reg.scalar(select(c.subject).where(c.binding == binding, c.instance_id == instance,
                                                 c.pairing_epoch == pairing, c.applied > 0))
    return links.Owner(binding, instance, subject, pairing) if subject else None


def _unindexed_target(reg, scope, owner, source=None):
    """Inspect only the released active enrollment. A refusal cannot migrate or write it."""
    path = existing_mobile_store_path(source=source)
    if path is None:
        if _queue_id(reg) is not None:
            raise MobileError('private_storage_unavailable',503)
        return None, None
    with closing(open_mobile_reader(path, source=source)) as db:
        where, params = (' AND instance_id=?', (scope[0],)) if source is not None else ('', ())
        # Even before partitioning, a channel enrollment (possibly another
        # person's) cannot be the owner's unindexed legacy credential.
        row = db.execute("SELECT id,instance_id,credential_hash FROM devices WHERE revoked_at IS NULL "
                         "AND credential_hash NOT LIKE 'channel:%'" + where + ' ORDER BY created_at DESC,id LIMIT 1',
                         params).fetchone()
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


def withdraw(reg, owner, *, scope, device=None, session=None, caller='devices', mobile=None, source=None, open_source=None,
             account=None):
    """Already-authorized withdrawal. Resolve the exact target before fencing any offer."""
    account = account or (owner.subject if owner else None)
    key = sources.person_key(sources.WITHDRAW_PERSON, owner, account)
    if pending(reg) is not None or pending_withdrawal(reg, key) is not None:
        raise MobileError('instance_eligibility_unavailable',503)
    now = time.time()
    src = sources.current(reg, owner, now, account, allow_closed=True) if owner else sources.Source('initial')
    source_device = src.grant.device if src.grant else src.legacy['device'] if src.legacy else None
    mid = src.prior_mobile if src.grant or src.legacy else None
    identity = _queue_id(reg)
    cut = None
    if open_source is not None:
        if src.grant is not None and identity is not None:
            # The exact grant and queue are already in main. Record the debt
            # even on private loss; this receipt is NOT a private capability.
            from storage.device_cutover import CutoverNotReady, completed_main_generation
            try:
                cut = completed_main_generation(reg)
            except CutoverNotReady:
                raise MobileError('private_storage_unavailable',503) from None
        else:
            source = paired(reg, open_source)
    unindexed = None
    if src.stamp == 'initial' and key == sources.WITHDRAW_ROOT:
        unindexed, source_device = _unindexed_target(reg, scope, owner, source)
        mid = unindexed[0] if unindexed else None
    if (device is not None and device != source_device) or (mobile is not None and mobile != mid):
        return {'disconnected': False, 'reason': 'not_source'}
    if src.legacy:
        sources.end_legacy(reg, owner, src.legacy, now)
    c = links.links.c
    instance,binding,pairing = scope
    pool = (c.instance_id == instance) & (c.binding == binding) & (c.pairing_epoch == pairing)
    if account:
        reg.execute(links.links.update().where(pool, c.subject == account, c.revoked_at.is_(None))
                    .values(grant_id=None,grant_revision=c.grant_revision+1))
        code = links.codes.c
        reg.execute(links.codes.update().where(code.instance_id == instance, code.binding == binding,
                    code.subject == account, code.pairing_epoch == pairing, code.kind == 'consent').values(digest=None))
    if identity is not None or mid is not None:
        # No later Health work may enter this root until this exact decision is
        # settled. Schedule still uses the same queue independently.
        intent = dict(nonce=secrets.token_hex(16), scope=list(scope), queue=identity,
                      file=cut or _file_id(source), mobile=mid, owner=owner.subject if owner else None,
                      grant=json.loads(src.grant.identity) if src.grant else None,
                      digest=unindexed[1] if unindexed else src.legacy['digest'] if src.legacy else None,
                      session=session, caller=caller)
        if cut is not None:
            intent['cut'] = cut
        intent['account'] = account
        sources._set_meta(reg, key, intent, now)
    return {'disconnected': mid is not None}


def finish_withdrawal(expected, *, source=None, open_source=None, key=sources.WITHDRAW_ROOT):
    if expected is None or not device_channel_release.SHIPS_V1:
        return
    with writer() as reg:
        if pending_withdrawal(reg, key) != expected:
            return
        if open_source is not None:
            source = paired(reg, open_source)
        try:
            intent = json.loads(expected)
            instance, binding, pairing = intent['scope']
            mid, owner, identity = intent['mobile'], intent['owner'], intent['queue']
            grant = sources.data.Grant(**intent['grant']) if intent['grant'] is not None else None
            account = intent.get('account')
            if key != sources.person_key(sources.WITHDRAW_PERSON, links.Owner(binding, instance, owner, pairing), account):
                raise ValueError
            if account and grant and account != grant.account:
                raise ValueError
            if (not links.usable_epoch(intent['nonce']) or not all(isinstance(k, str) and k for k in (instance,binding,pairing))
                    or (grant and (grant.instance,grant.binding,grant.pairing,grant.mobile,grant.owner) !=
                        (instance,binding,pairing,mid,owner)) or (mid and not grant and not sources.valid_digest(intent['digest']))
                    or (not mid and grant is not None)):
                raise ValueError
        except (TypeError, KeyError, ValueError, RecursionError):
            raise MobileError('registry_unavailable',503) from None
        if 'cut' in intent and (source is None or source.cut != intent['cut'] or not identity or grant is None):
            raise MobileError('private_storage_unavailable',503)
        if identity is not None and identity != _queue_id(reg):
            raise MobileError('private_storage_unavailable',503)
        store = _verified_store(intent['file'], identity, source)
        with store.transaction() as db:
            if identity is not None:
                queue.require_incarnation(db, identity)
                if source is not None and grant and grant.account != grant.owner:
                    from storage.device_health_partition import split
                    split(reg, db, identity)
                _cancel_health(db, time.time(), instance=instance, session=intent['session'], account=account)
            if grant and not db.execute('SELECT 1 FROM channel_health_proposals WHERE id=? AND identity=?',
                                        (grant.id,grant.identity)).fetchone():
                raise MobileError('private_storage_unavailable',503)
            if mid:
                if source is not None:
                    live = db.execute('SELECT credential_hash FROM devices WHERE id=? AND instance_id=? '
                                      'AND revoked_at IS NULL',(mid,sources.data.private_key(grant) if grant else instance)).fetchone()
                    exact = live and (grant or live[0] == intent['digest'])
                else:
                    row = db.execute('SELECT owner_subject,credential_hash FROM devices WHERE id=? AND instance_id=? '
                                     'AND revoked_at IS NULL', (mid,instance)).fetchone()
                    exact = row and ((grant and row[0] == owner) or (not grant and row[1] == intent['digest']))
                if exact:
                    store.revoke_locked(db,device_id=mid,caller=intent['caller'],session_id=intent['session'])
        reg.execute(state_meta.delete().where(state_meta.c.key == key, state_meta.c.value_json == expected))
