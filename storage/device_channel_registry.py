"""Channel enrollment in the main registry. Call inside a fenced main write transaction."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re
import secrets

from sqlalchemy import and_, select
from sqlalchemy.dialects.sqlite import insert

from core.mobile_health_contract import MobileError
from storage import device_registry
from storage.models import (
    device_channel_codes as codes, device_channel_links as links, device_channel_digests as digests,
    device_health_links as legacy, remote_device_sessions as sessions,
)

IDLE = 60 * 86400
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z', re.ASCII)


@dataclass(frozen=True)
class Owner:
    binding: str
    instance: str
    subject: str


def digest(value: str) -> str:
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise MobileError('device_unauthorized', 401)
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def scoped(table, owner: Owner, device=None):
    terms = [table.c.binding == owner.binding, table.c.subject == owner.subject,
             table.c.instance_id == owner.instance]
    if device is not None:
        terms.append(table.c.device_id == device)
    return and_(*terms)


def active_link_locked(conn, *, instance_id, binding, owner_subject, now, device_id=None, epoch=None) -> bool:
    """Indexed proof eligibility under the caller's existing registry transaction; never mint a proof here."""
    if not (instance_id and binding and owner_subject) or device_registry.binding_retired(conn, binding):
        return False
    stmt = select(links.c.epoch).where(scoped(links, Owner(binding, instance_id, owner_subject), device_id),
                                      links.c.revoked_at.is_(None), links.c.credential_hash.is_not(None),
                                      links.c.last_seen > now - IDLE)
    if epoch is not None:
        stmt = stmt.where(links.c.epoch == epoch)
    return conn.scalar(stmt.limit(1)) is not None


def known_code(conn, raw, now, kind='link'):
    row = conn.execute(select(codes).where(codes.c.digest == digest(raw), codes.c.kind == kind,
                                          codes.c.expires_at > now)).mappings().first()
    if not row:
        raise MobileError('device_unauthorized', 401)
    return row


def known_device(conn, credential, now):
    key = digest(credential)
    row = conn.execute(select(links).where(links.c.credential_hash == key)).mappings().first()
    if not row:
        # Only recognized, previously issued credentials get a revocation answer.
        state = conn.scalar(select(digests.c.state).where(digests.c.digest == key))
        if state in {'installed', 'retired'}:
            raise MobileError('link_revoked', 403)
        raise MobileError('unknown_credential', 401)
    if row['revoked_at'] is not None or row['last_seen'] <= now - IDLE or device_registry.binding_retired(conn, row['binding']):
        raise MobileError('link_revoked', 403)
    return row


def require_owner(row, owner):
    if not owner.subject or (row['binding'], row['instance_id'], row['subject']) != (owner.binding, owner.instance, owner.subject):
        raise MobileError('instance_not_eligible', 403)


def issuer(conn, owner, sid, now):
    from storage.models import state_meta
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
    if not sid or not owner.subject or device_registry.binding_retired(conn, owner.binding):
        raise MobileError('instance_not_eligible', 403)
    row = conn.execute(select(sessions).where(
        sessions.c.session_id == sid, sessions.c.binding == owner.binding, sessions.c.subject == owner.subject,
        sessions.c.kind == 'iphone_app', sessions.c.identity_source == 'installation', sessions.c.cookie_exp > now,
        sessions.c.expires_at > now, ~select(state_meta.c.key).where(
            state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + sid).exists())).mappings().first()
    if not row:
        raise MobileError('instance_not_eligible', 403)
    return row


def issue(conn, owner, sid, now, *, challenge=None, consent=None, rotate=False):
    device = issuer(conn, owner, sid, now)['device_id']
    link = conn.execute(select(links).where(scoped(links, owner, device))).mappings().first()
    if link and link['revoked_at'] is None and link['last_seen'] <= now - IDLE:
        revoke(conn, scoped(links, owner, device), now)
        link = conn.execute(select(links).where(scoped(links, owner, device))).mappings().one()
    kind = 'link' if consent is None else 'consent'
    key = and_(codes.c.issuer_sid == sid, codes.c.kind == kind)
    recent = conn.execute(select(codes.c.window_start, codes.c.issued).where(key)).first()
    window, count = (recent if recent and recent.window_start > now - 60 else (now, 0))
    if count >= 5:
        raise MobileError('link_rate_limited', 429)
    if consent is None and (not isinstance(challenge, str) or not TOKEN.fullmatch(challenge)):
        raise MobileError('invalid_payload')
    if consent is not None and (not link or link['revoked_at'] is not None or link['last_seen'] <= now - IDLE):
        raise MobileError('device_revoked', 403)
    raw = secrets.token_urlsafe(32)
    if consent is None:
        if link and link['revoked_at'] is None and not rotate:
            raise MobileError('link_exists', 409)
        candidate_digest = base64.urlsafe_b64decode(challenge + '=').hex()
        if base64.urlsafe_b64encode(bytes.fromhex(candidate_digest)).decode().rstrip('=') != challenge:
            raise MobileError('invalid_payload')
        reserved = conn.execute(insert(digests).values(digest=candidate_digest, admission_hash=digest(raw),
                                                       state='open').on_conflict_do_nothing())
        if not reserved.rowcount:
            raise MobileError('credential_reused', 409)
    values = dict(digest=digest(raw), challenge=challenge, binding=owner.binding, instance_id=owner.instance,
                  subject=owner.subject, device_id=device, epoch=link['epoch'] if link else None,
                  prior_digest=link['credential_hash'] if link else None, expires_at=now+120, window_start=window,
                  issued=count+1, request_id=consent[0] if consent else None, scope_digest=consent[1] if consent else None,
                  grant_revision=link['grant_revision'] if consent else None)
    stmt = insert(codes).values(issuer_sid=sid, kind=kind, **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=['issuer_sid','kind'], set_=values))
    return {('approval' if consent else 'code'): raw, 'expires_at': datetime.fromtimestamp(now+120, timezone.utc).isoformat()}


def _consume(conn, code):
    # Keep the issuance window after successful redemption; otherwise redeem could reset the rate limit.
    conn.execute(codes.update().where(codes.c.digest == code['digest']).values(digest=None))


def precheck_redeem(conn, code_value, candidate, now):
    code = known_code(conn, code_value, now)
    candidate_digest = digest(candidate)
    challenge = base64.urlsafe_b64encode(bytes.fromhex(candidate_digest)).decode().rstrip('=')
    if not secrets.compare_digest(challenge, code['challenge']):
        raise MobileError('device_unauthorized', 401)
    return code, candidate_digest


def redeem(conn, owner, code_value, candidate, prior, now, *, store_factory):
    code, candidate_digest = precheck_redeem(conn, code_value, candidate, now)
    require_owner(code, owner)
    installation = issuer(conn, owner, code['issuer_sid'], now)
    if installation['device_id'] != code['device_id']:
        raise MobileError('device_unauthorized', 401)
    key = scoped(links, owner, installation['device_id'])
    old = conn.execute(select(links).where(key)).mappings().first()
    if (old['epoch'] if old else None, old['credential_hash'] if old else None) != (code['epoch'], code['prior_digest']):
        raise MobileError('link_changed', 409)
    reservation = conn.execute(select(digests).where(digests.c.digest == candidate_digest)).mappings().first()
    if not reservation or reservation['state'] != 'open' or reservation['admission_hash'] != code['digest']:
        raise MobileError('admission_closed', 409)
    active = old and old['revoked_at'] is None
    if active and old['last_seen'] <= now-IDLE:
        raise MobileError('device_revoked', 403)
    mid = None
    if active:
        if not prior or not secrets.compare_digest(digest(prior), old['credential_hash']):
            raise MobileError('link_exists', 409)
        mid = old['health_device_id']
    elif prior:
        prior_digest = digest(prior)
        mid = conn.scalar(select(digests.c.adoption_id).where(digests.c.digest == prior_digest))
        if not mid or prior_digest == candidate_digest:
            raise MobileError('device_unauthorized', 401)
        assoc = conn.execute(select(legacy).where(legacy.c.mobile_id == mid, legacy.c.binding == owner.binding,
                            legacy.c.subject == owner.subject, legacy.c.device_id == installation['device_id'],
                            legacy.c.linked_at.is_not(None), legacy.c.cleanup_pending.is_(None))).mappings().first()
        if not assoc:
            raise MobileError('instance_not_eligible', 403)
        with store_factory().transaction() as private:
            row = private.execute('SELECT * FROM devices WHERE id=? AND revoked_at IS NULL AND credential_hash=?',
                                  (mid, prior_digest)).fetchone()
            if not row or row['instance_id'] != owner.instance or row['owner_subject'] != owner.subject or (
                    datetime.fromisoformat(row['last_seen']).timestamp() <= now-IDLE):
                raise MobileError('instance_not_eligible', 403)
        # Private device ID and historical sequence are unchanged. Old wire is retired before adoption.
        conn.execute(digests.update().where(digests.c.digest == prior_digest).values(adoption_id=None, state='closed'))
    epoch = old['epoch'] if active else secrets.token_hex(16)
    common = dict(credential_hash=candidate_digest, last_seen=now, display_name=installation['display_name'])
    if active:
        conn.execute(links.update().where(key).values(**common))
    else:
        values = dict(instance_id=owner.instance, epoch=epoch, revoked_at=None, manifest=None,
                      grant_revision=1 if mid else 0, grant_id=secrets.token_hex(16) if mid else None,
                      health_device_id=mid, poll_id=None, poll_until=None, **common)
        stmt = insert(links).values(binding=owner.binding, subject=owner.subject, device_id=installation['device_id'], **values)
        conn.execute(stmt.on_conflict_do_update(index_elements=['binding','subject','device_id'], set_=values))
    conn.execute(digests.update().where(digests.c.digest == candidate_digest).values(state='installed'))
    if active:
        conn.execute(digests.update().where(digests.c.digest == old['credential_hash']).values(state='retired'))
    _consume(conn, code)
    return {'device_id': installation['device_id'], 'instance_id': owner.instance, 'link_epoch': epoch, 'device_channel': 1}


def close_admission(conn, credential, now, *, code=None):
    """Do not ACK just because a candidate hasn't redeemed yet. Serialize closure with installation."""
    key = digest(credential)
    record = conn.execute(select(digests).where(digests.c.digest == key)).mappings().first()
    admission_hash = digest(code) if code is not None else None
    if admission_hash is not None:
        if not record or record['adoption_id'] or record['admission_hash'] != admission_hash:
            # Identical successful no-op. Never persist unrecognized candidates.
            return []
    else:
        known_device(conn, credential, now)  # authoritative, typed ordinary DELETE
    if record and record['state'] == 'open':
        # If a newer issue superseded this code, it has a different challenge and is untouched.
        conn.execute(codes.update().where(codes.c.digest == record['admission_hash']).values(digest=None))
    rows = revoke(conn, links.c.credential_hash == key, now)
    was_installed = bool(rows or (record and record['state'] in {'installed', 'retired'}))
    conn.execute(digests.update().where(digests.c.digest == key).values(state='retired' if was_installed else 'closed'))
    return rows


def end_signed_scope(conn, binding, subject, *, owner, caller, device_id, keeper_device, now):
    """Use the sign-out selection, not a join on cookies or push subscriptions.

    A phone may still be reachable by its link after the last cookie expires.
    A bulk sign-out from one phone protects that installation, not every link.
    """
    predicate = links.c.binding == binding
    if caller and (device_id is None or not owner):
        predicate &= links.c.subject == subject
    elif not owner:
        predicate &= links.c.subject == subject
    if device_id is not None:
        predicate &= links.c.device_id == device_id
    elif keeper_device is not None:
        predicate &= links.c.device_id != keeper_device
    return revoke(conn, predicate, now)


def revoke(conn, predicate, now):
    """Registry write commits before private cleanup. Returned epochs identify only the retired work."""
    rows = conn.execute(links.update().where(predicate, links.c.revoked_at.is_(None)).values(
        revoked_at=now, poll_id=None, poll_until=None, grant_id=None, grant_revision=links.c.grant_revision+1,
        credential_hash=None).returning(links.c.binding, links.c.subject, links.c.device_id, links.c.epoch)).all()
    for row in rows:
        conn.execute(codes.delete().where(codes.c.binding == row.binding, codes.c.subject == row.subject,
                                         codes.c.device_id == row.device_id))
    return rows
