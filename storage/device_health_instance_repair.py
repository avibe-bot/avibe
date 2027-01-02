"""End only the verified former instance's enrollment; preserve its days and read audits."""
import time

from sqlalchemy import select

from config.v2_config import V2Config
from storage import device_channel_registry as links, device_health_source as sources
from storage import device_health_retirement as retirement, device_request_store as queue
from vibe.account_session_revoke import pairing_epoch
from vibe.connection_settings import suspend_elapsed


def _candidate(reg, instance, account=None):
    c = links.links.c
    active = (c.instance_id != instance, c.revoked_at.is_(None), c.grant_id.is_not(None))
    if account is None:
        account = reg.scalar(select(c.subject).where(*active).order_by(c.subject).limit(1))
    rows = reg.execute(select(links.links).where(*active, c.subject == account).limit(2)).mappings().all()
    if len(rows) != 1 or sources.health_serving_pending(reg):
        return None
    row, = rows
    former = retirement.observed_owner(reg, (row['instance_id'], row['binding'], row['pairing_epoch']))
    # Only substitute the old instance ID. Neither the issuer nor its secret
    # can be inferred from a matching subject or from the private enrollment.
    if former is None or pairing_epoch(V2Config.load(), instance_id=former.instance) != former.pairing_epoch:
        return None
    # Retirement needs the exact former grant, never permission to read its days.
    grant = sources.current(reg, former, time.time(), account, allow_closed=True).grant
    if grant is None or (grant.id, grant.mobile) != (row['grant_id'], row['health_device_id']):
        return None
    return former, grant


def retire_observed(reg, owner, started, source, *, private=None, account=None):
    """Called inside the current ordered observation's config lock and main writer."""
    candidate = _candidate(reg, owner.instance, account)
    if candidate is None or candidate[0].subject != owner.subject:
        return False
    former, grant = candidate
    store = source.existing_store()
    marker = retirement._queue_id(reg)
    if store is None or not marker:
        return False

    def apply(db):
        queue.require_incarnation(db, marker)
        proposal, _ = sources.data.checked_proposal(db, grant)
        # Sealed channel rows deliberately store no owner_subject. Owner
        # authority comes from the former main grant and the live observation;
        # the applied receipt binds that grant to this exact private row.
        if proposal['applied'] != 1 or not db.execute(
                'SELECT 1 FROM devices WHERE id=? AND instance_id=? AND credential_hash=? '
                'AND revoked_at IS NULL', (grant.mobile, sources.data.private_key(grant), 'channel:' + grant.id)).fetchone():
            return False
        if not 0 <= suspend_elapsed() - started < 180:
            return False
        store.revoke_locked(db, device_id=grant.mobile, caller='instance-policy')
        c = links.links.c
        reg.execute(links.links.update().where(c.binding == former.binding, c.instance_id == former.instance,
                    c.epoch == grant.epoch, c.grant_id == grant.id, c.health_device_id == grant.mobile,
                    c.grant_revision == grant.revision).values(grant_id=None, grant_revision=c.grant_revision + 1))
        return True

    if private is not None:
        return apply(private)
    with store.transaction() as db:
        return apply(db)


def reconcile(opener):
    """Explicit Health maintenance only. Registered periodic and IPC checks are link-only."""
    from core.handlers import devices
    from storage import mobile_read_proof as proof

    if not proof.current_process_owns_service_instance():
        return False
    scope = devices._scope(V2Config.load())
    with devices._preflight_read() as reg:
        candidate = _candidate(reg, scope[0])
    if candidate is None:
        return False
    with devices._live_transaction(exact=True) as (reg, owner, _, started):
        if scope != (owner.instance, owner.binding, owner.pairing_epoch) or _candidate(reg, scope[0]) != candidate:
            return False
        return retire_observed(reg, owner, started, retirement.paired(reg, opener))
