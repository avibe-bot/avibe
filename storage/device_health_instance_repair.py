"""End a proved prior-instance channel enrollment without clearing the person's history."""
from contextlib import closing
import sqlite3
import time

from sqlalchemy import select

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_health_source as sources
from storage import device_health_retirement as retirement, device_request_store as queue


def _candidate(reg, scope, opener):
    # Only a published Health grant for another instance can trigger this pass.
    # Never infer a repair from a missing private path or from a phone's account.
    c = links.links.c
    rows = reg.execute(select(links.links).where(c.instance_id != scope[0], c.revoked_at.is_(None),
                                                 c.grant_id.is_not(None)).limit(2)).mappings().all()
    if len(rows) != 1 or sources.transfer_pending(reg):
        return None
    row, = rows
    former = retirement.observed_owner(reg, (row['instance_id'], row['binding'], row['pairing_epoch']))
    from config.v2_config import V2Config
    from vibe.account_session_revoke import pairing_epoch
    # Only substitute the old instance ID. Both the issuer endpoint and its
    # secret must still match the old committed fingerprint; no new witness.
    if former is None or pairing_epoch(V2Config.load(), instance_id=former.instance) != former.pairing_epoch:
        return None
    src = sources.current(reg, former, time.time())
    grant = src.grant
    if grant is None or (grant.id, grant.mobile) != (row['grant_id'], row['health_device_id']):
        return None
    source = retirement.paired(reg, opener)
    store = source.existing_store()
    marker = retirement._queue_id(reg)
    if store is None or not marker:
        return None
    with closing(store.open_reader(0)) as db:
        db.row_factory = sqlite3.Row
        if not _matches(db, marker, grant):
            return None
    return source, marker, former, grant


def _matches(db, marker, grant):
    queue.require_incarnation(db, marker)
    proposal, _ = sources.data.checked_proposal(db, grant)
    return proposal['applied'] == 1 and db.execute(
        'SELECT 1 FROM devices WHERE id=? AND instance_id=? AND credential_hash=? AND revoked_at IS NULL',
        (grant.mobile, grant.instance, 'channel:' + grant.id)).fetchone() is not None


def reconcile(opener):
    """Service reconciliation only; a read (including a live data read) cannot retire a phone."""
    from config.v2_config import V2Config
    from core.handlers import devices
    from storage import mobile_read_proof as proof

    if not proof.current_process_owns_service_instance():
        return False
    scope = devices._scope(V2Config.load())
    with devices._preflight_read() as reg:
        candidate = _candidate(reg, scope, opener)
    if candidate is None:
        return False
    observation = devices._live_observation()
    with devices._observed_transaction(observation) as (reg, owner, _, started):
        if scope != (owner.instance, owner.binding, owner.pairing_epoch) or owner.subject != candidate[2].subject:
            return False
        if _candidate(reg, scope, opener) != candidate:
            return False
        source, marker, former, grant = candidate
        store = source.existing_store()
        with store.transaction() as db:
            if not _matches(db, marker, grant) or not 0 <= devices.suspend_elapsed() - started < 180:
                return False
            # Exact mobile only. No purge, no edits to former days or read audits.
            store.revoke_locked(db, device_id=grant.mobile, caller='instance-policy')
        c = links.links.c
        reg.execute(links.links.update().where(c.binding == former.binding, c.instance_id == former.instance,
                    c.epoch == grant.epoch, c.grant_id == grant.id, c.health_device_id == grant.mobile,
                    c.grant_revision == grant.revision).values(grant_id=None, grant_revision=c.grant_revision + 1))
    return True
