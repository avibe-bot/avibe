"""Deferred live owner verification for a trusted-host sign-out, never for a caller-supplied target."""

import time
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from storage.db import get_cached_sqlite_engine
from storage.models import device_health_links as links, device_health_owner_checks as checks, remote_device_sessions as sessions

TTL = 600


def queue(conn, *, binding, epoch, subject, device, email, now):
    # Only exact enrolled pairings. Push-only/unlinked/expired devices never get here.
    rows = conn.execute(select(links.c.mobile_id, links.c.linked_at).where(
        links.c.binding == binding, links.c.subject == subject, links.c.device_id == device,
        links.c.code_hash.is_(None), links.c.linked_at.is_not(None), links.c.cleanup_pending.is_(None))).all()
    for mid, linked in rows:
        values = dict(operation=uuid.uuid4().hex, epoch=epoch, binding=binding, subject=subject,
                      device_id=device, owner_email=(email or "").casefold(), linked_at=linked, next_at=now, expires_at=now + TTL)
        stmt = insert(checks).values(mobile_id=mid, **values)
        conn.execute(stmt.on_conflict_do_update(index_elements=['mobile_id'], set_=values))
        conn.execute(links.update().where(links.c.mobile_id == mid).values(ticket_hash=None))
        from storage.device_health_registry import record_disconnect_intent
        record_disconnect_intent(conn, mid)


def run_once(load_config, *, open_source=None):
    from storage.device_legacy_provider import serving_resolver
    open_source = serving_resolver(open_source)
    from vibe.system_secrets import RemoteCredentialUnavailable, remote_config_lock as config_file_lock, resolve_remote_access
    from storage.mobile_store import MobileStore
    from vibe import permissions
    from vibe.account_session_revoke import pairing_epoch
    from vibe.remote_access import device_binding

    now = int(time.time())
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        row = conn.execute(select(checks).where(checks.c.next_at <= now).order_by(checks.c.next_at).limit(1)).mappings().first()
        if row is None:
            return False
        exact = (checks.c.mobile_id == row['mobile_id']) & (checks.c.operation == row['operation'])
        if row['expires_at'] <= now:
            conn.execute(checks.delete().where(exact))
            return True
        conn.execute(checks.update().where(exact).values(next_at=now + 30))
    cfg = load_config()
    if cfg is None or resolve_remote_access(cfg)[1].error:
        return False
    try:
        epoch, binding = pairing_epoch(cfg), device_binding(cfg)
    except RemoteCredentialUnavailable:
        return False
    owner = None
    owner_subject = None
    if epoch == row['epoch'] and binding == row['binding']:
        # Do not hold a config, registry or private-store lock across external I/O.
        try:
            response = permissions.get_current_permissions(cfg)
        except permissions.PermissionsError:
            return False
        if response.source != 'live':
            return False
        cloud = cfg.remote_access.vibe_cloud
        if response.projection['instance']['id'] == cloud.instance_id:
            record = response.projection['access']['owner']
            owner_subject = record.get('user_id')
            if 'user_id' in record and (not isinstance(owner_subject, str) or not owner_subject.strip()
                                       or owner_subject != owner_subject.strip()):
                return False
            owner = (record.get('email') or '').casefold()
    with config_file_lock():
        current = load_config()
        if current is None or resolve_remote_access(current)[1].error:
            return False
        with engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            if not conn.scalar(select(checks.c.mobile_id).where(exact)):
                return True  # Superseded by another explicit action.
            now = int(time.time())
            if (row['expires_at'] <= now
                    or pairing_epoch(current) != row['epoch'] or device_binding(current) != row['binding']):
                conn.execute(checks.delete().where(exact))
                return True
            if owner is None:
                return False
            store = None
            if open_source is not None:
                # A delayed sign-out needs the immutable signed account. Email is
                # neither a fallback credential nor an attribution for retained days.
                if not owner_subject or current.remote_access.vibe_cloud.instance_id != cloud.instance_id:
                    return False
                matches = owner_subject == row['subject']
            else:
                store = MobileStore(existing_only=True)
                if owner_subject is None and store.has_subject():
                    return False
                matches = owner_subject == row['subject'] if owner_subject is not None else bool(owner and owner == row['owner_email'])
            if not matches:
                conn.execute(checks.delete().where(exact))
                return True
            link = conn.scalar(select(links.c.mobile_id).where(links.c.mobile_id == row['mobile_id'],
                links.c.binding == row['binding'], links.c.subject == row['subject'], links.c.device_id == row['device_id'],
                links.c.linked_at == row['linked_at'], links.c.code_hash.is_(None), links.c.cleanup_pending.is_(None)))
            restored = conn.scalar(select(sessions.c.session_id).where(sessions.c.binding == row['binding'],
                sessions.c.subject == row['subject'], sessions.c.device_id == row['device_id'],
                sessions.c.expires_at > now, sessions.c.cookie_exp > now).limit(1))
            if link and not restored:
                if open_source is not None:
                    from storage.device_health_retirement import paired
                    store = paired(conn, open_source).mobile_store()
                    with store.transaction() as db:
                        if db.execute('SELECT 1 FROM devices WHERE id=? AND instance_id=? AND revoked_at IS NULL',
                                      (link,cloud.instance_id)).fetchone():
                            store.revoke_locked(db, device_id=link, caller='device_sign_out')
                else:
                    store.revoke_confirmed_pairing(link, instance=cloud.instance_id, owner=owner, owner_subject=owner_subject,
                                                   legacy_subject_proven=owner_subject == row["subject"])
            conn.execute(checks.delete().where(exact))
    return True
