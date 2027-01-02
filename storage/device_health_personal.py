"""A durable clear for one account. Root reset and transfer are deliberately separate."""
from datetime import datetime, timezone
import json
import secrets
import time

from sqlalchemy import select

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_health_data as data
from storage import device_health_source as sources, device_health_retirement as retire
from storage import device_health_partition as partition, device_request_store as queue
from storage.models import state_meta


def obligations(reg):
    for prefix in (sources.CLEAR_PERSON, sources.WITHDRAW_PERSON):
        yield from reg.exec_driver_sql('SELECT key,value_json FROM state_meta WHERE key>=? AND key<? LIMIT 32',
                                       (prefix, prefix + '\uffff'))


def begin(reg, authority, scope, source, *, caller, session=None):
    owner = retire.observed_owner(reg, scope) if scope else None
    account = None if authority.owns_instance else authority.subject
    if not authority.owns_instance and (not account or not owner or owner.subject == account):
        if account and owner is None and retire._queue_id(reg) is None:
            return None  # no channel enrollments
        raise MobileError('instance_eligibility_unavailable', 503)
    return order(reg, owner, account, source, caller=caller, session=session)


def order(reg, owner, account, source, *, caller, session=None):
    key = sources.person_key(sources.CLEAR_PERSON, owner, account)
    existing = retire.pending_withdrawal(reg, key)
    if existing is not None:
        return key, existing
    if retire.pending(reg):
        raise data.unavailable()
    incarnation = retire._queue_id(reg)
    file = source.cut if source is not None and incarnation else retire._file_id(source)
    if file is None and incarnation is None:
        return None
    scope = [owner.instance, owner.subject] if owner else None
    intent = dict(nonce=secrets.token_hex(16), file=file, queue=incarnation, scope=scope, account=account,
                  caller=caller, session=session, at=datetime.now(timezone.utc).isoformat())
    sources._set_meta(reg, key, intent, time.time())
    stop = sources.person_key(sources.WITHDRAW_PERSON, owner, account)
    reg.execute(state_meta.delete().where(state_meta.c.key == stop))
    if account:
        from storage import device_health_access as access
        reg.execute(state_meta.delete().where(state_meta.c.key == access.key(owner, account)))
    # Keep the shared link alive. Its revision fences every in-flight consent
    # or upload for this account, even before the private file is available.
    if owner:
        subject = account or owner.subject
        c = links.links.c
        reg.execute(links.links.update().where(c.instance_id == owner.instance, c.subject == subject)
                    .values(grant_id=None, health_device_id=None, grant_revision=c.grant_revision + 1))
        c = links.codes.c
        reg.execute(links.codes.update().where(c.instance_id == owner.instance, c.subject == subject,
                    c.kind == 'consent').values(digest=None))
    if not account:
        reg.execute(links.digests.update().where(links.digests.c.state == 'adoptable').values(state='adoption_spent'))
    return key, data.encode(intent)


def _mine(g, intent):
    if intent['account'] is None:
        return g.account == g.owner and (not intent['scope'] or g.owner == intent['scope'][1])
    # A same-owner rebind changes the instance, not custody of retained days.
    return g.owner == intent['scope'][1] and g.account == intent['account']


def _purge(db, store, intent):
    account, scope = intent['account'], intent['scope']
    if intent['queue']:
        queue.require_incarnation(db, intent['queue'])
    mobiles, protected, grants = set(), set(), []
    subjects = {(scope[0], account or scope[1])} if scope else set()
    for g, proposal in partition.receipts(db, applied_only=False):
        if g is None:
            if not account:  # only the owner's clear includes unattributed records
                grants.append(proposal['id'])
            continue
        if _mine(g, intent):
            subjects.add((g.instance, g.account))
            grants.append(g.id)
            if proposal['applied'] and (not account or proposal['mode'] == 'new'):
                mobiles.add(g.mobile)
        elif proposal['applied']:
            protected.add(g.mobile)
    if not account:
        mobiles.update(mid for mid, in db.execute('SELECT id FROM devices'))
    mobiles -= protected
    targets = (data.encode(sorted(mobiles)),)
    selected = '(SELECT value FROM json_each(?))'
    for table in ('health_days', 'metric_sync', 'health_history_gaps', 'health_history', 'accesses'):
        db.execute(f'DELETE FROM {table} WHERE device_id IN {selected}', targets)
    if not account:
        db.execute('DELETE FROM accesses WHERE device_id IS NULL')
        db.execute('DELETE FROM pairings')
        db.execute('DELETE FROM requests')
    # Retain the revoked legacy enrollment as before (in particular its
    # spent adoption identity). Channel credentials are grant IDs; remove them.
    db.execute(f"DELETE FROM devices WHERE id IN {selected} AND credential_hash LIKE 'channel:%'", targets)
    if not account:
        db.execute(f'UPDATE devices SET revoked_at=coalesce(revoked_at,?),polling_until=NULL,device_seq=0 '
                   f'WHERE id IN {selected}', (intent['at'], *targets))
    if intent['queue']:
        # An owed callback carries no readings. Only the queue collector may
        # dispose of it after the originating session has received its answer.
        for instance, subject in subjects:
            retire._cancel_health(db, time.time(), instance=instance, account=subject)
            db.execute("DELETE FROM channel_requests WHERE instance_id=? AND subject=? "
                       "AND operation IN ('health.connect','health.refresh') AND ended IS NOT NULL "
                       "AND continuation IN ('sent','consumed','none')", (instance, subject))
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='channel_health_attempts'").fetchone():
                db.execute('DELETE FROM channel_health_attempts WHERE instance=? AND account=?', (instance, subject))
        if grants:
            ids = (data.encode(grants),)
            db.execute(f'DELETE FROM channel_health_recent WHERE grant_id IN {selected}', ids)
            db.execute(f'DELETE FROM channel_health_proposals WHERE id IN {selected}', ids)
    if not account:
        # Preserve the explicit clear receipt, not the former read audits.
        store._audit(db, 'health.revoke', caller=intent['caller'], session_id=intent['session'], at=intent['at'])


def finish(expected, *, open_source):
    if expected is None:
        return
    key, raw = expected
    with retire.writer() as reg:
        if retire.pending_withdrawal(reg, key) != raw:
            return
        try:
            intent = json.loads(raw)
            scope, account = intent['scope'], intent['account']
            if scope is not None and (not isinstance(scope, list) or len(scope) != 2
                                      or not all(isinstance(s, str) and s for s in scope)):
                raise ValueError
            owner = links.Owner('', scope[0], scope[1], '') if scope else None
            if (set(intent) != {'scope', 'account', 'file', 'nonce', 'queue', 'at', 'caller', 'session'}
                    or not links.usable_epoch(intent['nonce']) or datetime.fromisoformat(intent['at']).tzinfo is None
                    or not isinstance(intent['caller'], str) or not intent['file']
                    or intent['session'] is not None and not isinstance(intent['session'], str)
                    or intent['queue'] is not None and intent['queue'] != retire._queue_id(reg)
                    or account is not None and (not owner or not isinstance(account, str) or not account or account == owner.subject)
                    or key != sources.person_key(sources.CLEAR_PERSON, owner, account)):
                raise ValueError
        except (KeyError, ValueError, TypeError, IndexError, RecursionError):
            raise data.unavailable() from None
        source = retire.paired(reg, open_source)
        store = retire._verified_store(intent['file'], intent['queue'], source)
        for slot_key, blob in list(sources.publications(reg)):
            try:
                slot = json.loads(blob)
                if slot['kind'] == 'grant':
                    g = sources.published_grant(slot)
                    mine = _mine(g, intent) and slot_key in (sources.grant_key(g), sources._slot_key(sources.grant_owner(g)))
                else:
                    mine = not account and slot['kind'] in ('legacy', 'ended_legacy') and slot_key.startswith(sources.SLOT_PREFIX)
            except retire._DESCRIPTOR_ERRORS:
                continue  # Neither a veto nor evidence for deleting another person's publication.
            if mine:
                reg.execute(state_meta.delete().where(state_meta.c.key == slot_key))
        for cleanup, blob in reg.execute(select(state_meta.c.key, state_meta.c.value_json).where(retire._cleanup_scope())).all():
            try:
                g = sources.published_grant(dict(grant=json.loads(blob), replay=None))
            except retire._DESCRIPTOR_ERRORS:
                continue
            if cleanup == retire._CLEANUP + g.id and _mine(g, intent):
                reg.execute(state_meta.delete().where(state_meta.c.key == cleanup))
        with store.transaction() as db:
            _purge(db, store, intent)
        reg.execute(state_meta.delete().where(state_meta.c.key == key, state_meta.c.value_json == raw))
