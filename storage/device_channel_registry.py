"""Channel enrollment in the main registry. Call inside a fenced main write transaction."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re
import secrets

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.sqlite import insert

from core.mobile_health_contract import MobileError
from storage import device_registry
from storage.models import (
    device_channel_codes as codes, device_channel_links as links, device_channel_digests as digests,
    device_channel_observations as observations, remote_device_sessions as sessions,
)

IDLE = 60 * 86400
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z', re.ASCII)


@dataclass(frozen=True)
class Owner:
    binding: str
    instance: str
    subject: str
    pairing_epoch: str


def reserve_observation(conn, binding, instance):
    key = and_(observations.c.binding == binding, observations.c.instance_id == instance)
    stmt = insert(observations).values(binding=binding, instance_id=instance, issued=1, applied=0)
    conn.execute(stmt.on_conflict_do_update(index_elements=['binding', 'instance_id'],
                                           set_={'issued': observations.c.issued + 1}))
    return conn.scalar(select(observations.c.issued).where(key))


def observe(conn, owner, sequence, now):
    key = and_(observations.c.binding == owner.binding, observations.c.instance_id == owner.instance)
    current = conn.execute(select(observations).where(key)).mappings().one()
    contrary = (current['subject'], current['pairing_epoch']) != (owner.subject, owner.pairing_epoch)
    if contrary:
        revoke(conn, and_(links.c.binding == owner.binding, links.c.instance_id == owner.instance), now)
        conn.execute(codes.update().where(codes.c.binding == owner.binding, codes.c.instance_id == owner.instance)
                     .values(digest=None))
    if sequence <= current['applied']:
        if contrary:
            # The older result is evidence of a discontinuity, not the current owner.
            # Invalidate every already-started release, including one between its two writers.
            barrier = current['issued'] + 1
            conn.execute(observations.update().where(key).values(issued=barrier, applied=barrier))
        return False
    conn.execute(observations.update().where(key).values(applied=sequence, subject=owner.subject,
                                                         pairing_epoch=owner.pairing_epoch))
    return True


def observation_current(conn, owner, sequence):
    return conn.scalar(select(observations.c.applied).where(observations.c.binding == owner.binding,
                       observations.c.instance_id == owner.instance, observations.c.subject == owner.subject,
                       observations.c.pairing_epoch == owner.pairing_epoch)) == sequence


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


# Activity is stamped on this instance, not by a phone. Do not extend a grant
# for clock skew: a backward wall step costs a live check, not a revocation.
LAST_SEEN_FUTURE_TOLERANCE = 0
USABLE_LAST_SEEN_SQL = "typeof(last_seen)='integer' AND last_seen BETWEEN 0 AND ?"


USABLE_EPOCH_SQL = "typeof(epoch)='text' AND length(CAST(epoch AS BLOB))=32 AND epoch NOT GLOB '*[^0-9a-f]*' AND instr(epoch,char(0))=0"


def usable_epoch(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def require_epoch(value):
    if not usable_epoch(value):
        raise MobileError('instance_eligibility_unavailable', 503)


def idle_window_start(cutoff):
    """Earliest admissible wall sample for the same stored activity."""
    return cutoff - IDLE - LAST_SEEN_FUTURE_TOLERANCE


def idle_cutoff(last_seen, now):
    if type(last_seen) is int and 0 <= last_seen <= now + LAST_SEEN_FUTURE_TOLERANCE:
        return last_seen + IDLE
    return None


def not_proven_idle(now):
    """Only a usable expired integer proves absence. Check included rows before use."""
    seen = links.c.last_seen
    return or_(func.typeof(seen) != 'integer', seen < 0, seen > now - IDLE)


def require_idle_cutoff(last_seen, now):
    cutoff = idle_cutoff(last_seen, now)
    if cutoff is None:
        raise MobileError('instance_eligibility_unavailable', 503)
    return cutoff


def active_link_locked(conn, **scope) -> bool:
    return active_link_idle_cutoff_locked(conn, **scope) is not None


def active_link_idle_cutoff_locked(conn, *, instance_id, binding, owner_subject, pairing_epoch, now, device_id=None, epoch=None):
    """Indexed proof eligibility under the caller's existing registry transaction; never mint a proof here."""
    if not (instance_id and binding and owner_subject and pairing_epoch):
        return None
    # Both raw read-only CLI snapshots and SQLAlchemy serving transactions use
    # this predicate on the caller's connection. Never open a second snapshot.
    execute = getattr(conn, 'exec_driver_sql', None) or conn.execute
    sql = ('SELECT last_seen FROM device_channel_links WHERE binding=? AND instance_id=? AND subject=? AND pairing_epoch=? '
           'AND revoked_at IS NULL AND credential_hash IS NOT NULL AND last_seen>? '
           f'AND {USABLE_LAST_SEEN_SQL} AND {USABLE_EPOCH_SQL} AND NOT EXISTS (SELECT 1 FROM state_meta WHERE key=?)')
    args = [binding, instance_id, owner_subject, pairing_epoch, now - IDLE, now + LAST_SEEN_FUTURE_TOLERANCE,
            'remote_access.retired_registry.v1:' + binding]
    if device_id is not None:
        sql += ' AND device_id=?'
        args.append(device_id)
    if epoch is not None:
        sql += ' AND epoch=?'
        args.append(epoch)
    row = execute(sql + ' LIMIT 1', tuple(args)).fetchone()
    return None if row is None else idle_cutoff(row[0], now)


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
    if row['revoked_at'] is not None or device_registry.binding_retired(conn, row['binding']):
        raise MobileError('link_revoked', 403)
    require_epoch(row['epoch'])
    if require_idle_cutoff(row['last_seen'], now) <= now:
        raise MobileError('link_revoked', 403)
    return row


def require_owner(row, owner):
    if not owner.subject or (row['binding'], row['instance_id'], row['subject'], row['pairing_epoch']) != (
            owner.binding, owner.instance, owner.subject, owner.pairing_epoch):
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
    if link and link['revoked_at'] is None:
        require_epoch(link['epoch'])
    if link and link['revoked_at'] is None and require_idle_cutoff(link['last_seen'], now) <= now:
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
    if consent is not None and (not link or link['revoked_at'] is not None):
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
                  subject=owner.subject, pairing_epoch=owner.pairing_epoch, device_id=device, epoch=link['epoch'] if link else None,
                  prior_digest=link['credential_hash'] if link else None, expires_at=now+120, window_start=window,
                  issued=count+1, request_id=consent[0] if consent else None, scope_digest=consent[1] if consent else None,
                  grant_revision=link['grant_revision'] if consent else None)
    stmt = insert(codes).values(issuer_sid=sid, kind=kind, **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=['issuer_sid','kind'], set_=values))
    return {('approval' if consent else 'code'): raw, 'expires_at': datetime.fromtimestamp(now+120, timezone.utc).isoformat()}


def _consume(conn, code):
    # Keep the issuance window after successful redemption; otherwise redeem could reset the rate limit.
    conn.execute(codes.update().where(codes.c.digest == code['digest']).values(digest=None))


def precheck_redeem(conn, code_value, candidate, prior, now):
    code = known_code(conn, code_value, now)
    candidate_digest = digest(candidate)
    challenge = base64.urlsafe_b64encode(bytes.fromhex(candidate_digest)).decode().rstrip('=')
    if not secrets.compare_digest(challenge, code['challenge']):
        raise MobileError('device_unauthorized', 401)
    expected = code['prior_digest']
    if expected is not None:
        if prior is None or not secrets.compare_digest(digest(prior), expected):
            raise MobileError('link_exists', 409)
        active = known_device(conn, prior, now)
        if active['epoch'] != code['epoch'] or active['pairing_epoch'] != code['pairing_epoch']:
            raise MobileError('link_changed', 409)
    elif prior is not None:
        # Legacy adoption is not available until the old credential consumer is retired.
        raise MobileError('device_unauthorized', 401)
    return code, candidate_digest


def redeem(conn, owner, code_value, candidate, prior, now):
    code, candidate_digest = precheck_redeem(conn, code_value, candidate, prior, now)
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
    if active and require_idle_cutoff(old['last_seen'], now) <= now:
        raise MobileError('device_revoked', 403)
    if active:
        require_owner(old, owner)
    epoch = old['epoch'] if active else secrets.token_hex(16)
    common = dict(credential_hash=candidate_digest, last_seen=now, display_name=installation['display_name'])
    if active:
        conn.execute(links.update().where(key).values(**common))
    else:
        values = dict(instance_id=owner.instance, pairing_epoch=owner.pairing_epoch, epoch=epoch, revoked_at=None,
                      manifest=None, grant_revision=0, grant_id=None, health_device_id=None,
                      poll_id=None, poll_until=None, **common)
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
    match = and_(predicate, links.c.revoked_at.is_(None))
    rows = conn.execute(select(links.c.binding, links.c.subject, links.c.device_id, links.c.epoch).where(match)).all()
    if rows:
        conn.execute(links.update().where(match).values(revoked_at=now, poll_id=None, poll_until=None,
                     grant_id=None, grant_revision=links.c.grant_revision+1, credential_hash=None))
    for row in rows:
        conn.execute(codes.update().where(codes.c.binding == row.binding, codes.c.subject == row.subject,
                                         codes.c.device_id == row.device_id).values(digest=None))
    return rows
