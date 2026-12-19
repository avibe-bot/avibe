"""Channel enrollment in the main registry. Call inside a fenced main write transaction."""
from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
import secrets
import uuid

import sqlite3
import math
from sqlalchemy import and_, case, func, literal_column, or_, select
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.dialects.sqlite import insert

from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
from storage import device_registry
from storage.db import get_cached_sqlite_engine
from storage.models import (
    device_channel_codes as codes, device_channel_links as links, device_channel_digests as digests,
    device_channel_link_kinds as link_kinds,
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
    email: str = field(default='', compare=False, repr=False)
    instance_name: str = field(default='', compare=False)


def reserve_observation(conn, binding, instance):
    key = and_(observations.c.binding == binding, observations.c.instance_id == instance)
    stmt = insert(observations).values(binding=binding, instance_id=instance, issued=1, applied=0)
    conn.execute(stmt.on_conflict_do_update(index_elements=['binding', 'instance_id'],
                                           set_={'issued': observations.c.issued + 1}))
    return conn.scalar(select(observations.c.issued).where(key))


def _run_key(binding, instance):
    from storage.device_health_source import fingerprint
    return 'device.health.observation-run.v1:' + fingerprint(binding, instance)


def _incarnation(conn, key, applied):
    """Only an unbroken run ending at this exact applied number is usable."""
    raw = conn.exec_driver_sql(
        "SELECT CASE WHEN typeof(value_json)='text' AND length(CAST(value_json AS BLOB))<=256 "
        "THEN CAST(value_json AS BLOB) END FROM state_meta WHERE key=?", (key,)).scalar()
    if raw is None:
        return None
    try:
        # Reject duplicate fields as well as extra ones, rather than taking the last value.
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=lambda pairs: dict(pairs) if len(pairs) == 2 else None)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(record, dict) or record.keys() != {'inc', 'through'}:
        return None
    inc, through = record['inc'], record['through']
    if (isinstance(inc, str) and re.fullmatch('[0-9a-f]{32}', inc)
            and type(through) is int and 0 <= through == applied):
        return inc
    return None


def _write_run(conn, key, inc, through):
    conn.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) '
                         'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
                         (key, json.dumps({'inc': inc, 'through': through})))


def reserve_release(conn, binding: str, instance: str) -> tuple[int, str | None]:
    """Capture continuity in the reservation writer, never after the live lookup."""
    ticket = reserve_observation(conn, binding, instance)
    applied = conn.scalar(select(observations.c.applied).where(observations.c.binding == binding,
                                                               observations.c.instance_id == instance))
    if type(applied) is not int or type(ticket) is not int or not 0 <= applied < ticket:
        return ticket, None
    key = _run_key(binding, instance)
    inc = _incarnation(conn, key, applied)
    if inc is None:
        inc = uuid.uuid4().hex
        _write_run(conn, key, inc, applied)
    return ticket, inc


def _overtaken(conn, owner, current, sequence, anchor):
    applied, issued = current['applied'], current['issued']
    return (anchor is not None and type(sequence) is type(applied) is type(issued) is int
            and 0 < sequence < applied <= issued
            and _incarnation(conn, _run_key(owner.binding, owner.instance), applied) == anchor)


def observe(conn, owner, sequence, now, *, anchor=None):
    key = and_(observations.c.binding == owner.binding, observations.c.instance_id == owner.instance)
    current = conn.execute(select(observations).where(key)).mappings().one()
    contrary = (current['subject'], current['pairing_epoch']) != (owner.subject, owner.pairing_epoch)
    if contrary:
        from storage.device_health_source import fence_legacy_interval
        fence_legacy_interval(conn,owner,now)
        revoke(conn, and_(links.c.binding == owner.binding, links.c.instance_id == owner.instance), now)
        conn.execute(codes.update().where(codes.c.binding == owner.binding, codes.c.instance_id == owner.instance)
                     .values(digest=None))
        conn.exec_driver_sql('DELETE FROM state_meta WHERE key=?', (_run_key(owner.binding, owner.instance),))
    if sequence <= current['applied']:
        if contrary:
            # The older result is evidence of a discontinuity, not the current owner.
            # Invalidate every already-started release, including one between its two writers.
            barrier = current['issued'] + 1
            conn.execute(observations.update().where(key).values(issued=barrier, applied=barrier))
            return False
        return _overtaken(conn, owner, current, sequence, anchor)
    if not contrary:
        # Even strict writers maintain the run. Never bridge a gap left by an older build,
        # or infer continuity from a subject that could have changed away and back.
        run_key = _run_key(owner.binding, owner.instance)
        inc = _incarnation(conn, run_key, current['applied'])
        if inc is not None and 0 < current['applied'] < sequence <= current['issued']:
            _write_run(conn, run_key, inc, sequence)
        else:
            conn.exec_driver_sql('DELETE FROM state_meta WHERE key=?', (run_key,))
    # A first observation, a changed pairing epoch for the same account, and
    # a replay are not an account transfer. Commit the read fence with main's
    # accepted owner, before any private erasure can run.
    if current['applied'] > 0 and current['subject'] and current['subject'] != owner.subject:
        from storage.device_health_source import TRANSFER_ROOT, _set_meta
        _set_meta(conn, TRANSFER_ROOT, [owner.instance, owner.binding, owner.pairing_epoch,
                                       owner.subject, sequence], now)
    conn.execute(observations.update().where(key).values(applied=sequence, subject=owner.subject,
                                                         pairing_epoch=owner.pairing_epoch))
    return True


def observation_current(conn, owner, sequence, *, anchor=None):
    current = conn.execute(select(observations.c.applied, observations.c.issued).where(
        observations.c.binding == owner.binding, observations.c.instance_id == owner.instance,
        observations.c.subject == owner.subject, observations.c.pairing_epoch == owner.pairing_epoch,
    )).mappings().first()
    if current is None:
        return False
    # A damaged or missing run must never turn an exact ticket into a refusal.
    return current['applied'] == sequence or _overtaken(conn, owner, current, sequence, anchor)


def digest(value: str) -> str:
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise MobileError('device_unauthorized', 401)
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def scoped(table, owner: Owner, device=None, *, link_subject=None):
    subject = owner.subject if link_subject is None else link_subject
    terms = [table.c.binding == owner.binding, table.c.subject == subject,
             table.c.instance_id == owner.instance]
    if device is not None:
        terms.append(table.c.device_id == device)
    return and_(*terms)


# Activity is stamped on this instance, not by a phone. Do not extend a grant
# for clock skew: a backward wall step costs a live check, not a revocation.
LAST_SEEN_FUTURE_TOLERANCE = 0


USABLE_EPOCH_SQL = "typeof(epoch)='text' AND length(CAST(epoch AS BLOB))=32 AND epoch NOT GLOB '*[^0-9a-f]*' AND instr(epoch,char(0))=0"


def usable_epoch(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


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


_UNSPECIFIED = object()


def link_state(now, expected_epoch=_UNSPECIFIED):
    """SQL classification; callers can match a state without decoding link evidence."""
    c = links.c
    epoch_ok = literal_column('(' + USABLE_EPOCH_SQL + ')')
    from storage.models import state_meta
    ended = or_(c.revoked_at.is_not(None), select(state_meta.c.key).where(
        state_meta.c.key == 'remote_access.retired_registry.v1:' + c.binding).exists())
    invalid = or_(~epoch_ok, func.typeof(c.last_seen) != 'integer', c.last_seen < 0,
                  c.last_seen > now + LAST_SEEN_FUTURE_TOLERANCE)
    if expected_epoch is not _UNSPECIFIED:
        if usable_epoch(expected_epoch):
            ended = or_(ended, and_(epoch_ok, c.epoch != expected_epoch))
        else:
            invalid = True
    return case((ended, 'ended'), (invalid, 'indeterminate'),
                (c.last_seen <= now - IDLE, 'idle-expired'), else_='usable').label('link_state')


def read_links(conn, predicate, now, *, expected_epoch=_UNSPECIFIED, witness=False):
    """Classify on the caller's physical snapshot; never decode an unclassified epoch.

    An exact lookup is keyed by the credential or device, not its expected epoch.
    The witness scan alone may discard non-usable rows before its ordered LIMIT.
    """
    c = links.c
    classified = select(*c, link_state(now, expected_epoch)).where(predicate)
    if witness:
        classified = classified.with_hint(links, 'INDEXED BY ix_dcl_proof_witness', dialect_name='sqlite').where(
            c.revoked_at.is_(None), c.credential_hash.is_not(None), c.last_seen > now-IDLE)
    q = classified.subquery().c
    fields = [q.device_id, q.link_state]
    for name in c.keys():
        if name == 'device_id':
            continue
        value = q[name]
        if name == 'poll_id':
            # Protect even TEXT containing undecodable bytes. Only our two prefixes and hex suffix can pass.
            value = case((and_(func.typeof(value) == 'text', or_(value.like('all:%'), value.like('remove:%')),
                               func.instr(value, func.char(0)) == 0,
                               ~func.substr(value, func.instr(value, ':')+1).op('GLOB')('*[^0-9a-f]*'),
                               func.length(func.substr(value, func.instr(value, ':')+1)) == 32), value))
        elif name == 'poll_until':
            value = case((func.typeof(value).in_(('integer','real')), value))
        fields.append(case((q.link_state == 'usable', value)).label(name))
    stmt = select(*fields)
    if witness:
        stmt = stmt.where(q.link_state == 'usable').order_by(q.last_seen.desc()).limit(1)
    else:
        stmt = stmt.order_by(q.device_id)
    try:
        if isinstance(conn, sqlite3.Connection):
            compiled = stmt.compile(dialect=sqlite.dialect(paramstyle='named'), compile_kwargs={'render_postcompile': True})
            rows = (dict(zip((f.name for f in fields), row)) for row in conn.execute(str(compiled), compiled.params))
        else:
            rows = conn.execute(stmt).mappings()
        result = []
        for row in rows:
            if row['link_state'] != 'usable':
                result.append({'device_id': row['device_id'], 'link_state': row['link_state']})
                continue
            row = dict(row)
            # A newly installed poll has an id but no expiry until its worker
            # attaches. It owns the reservation, not live reach, in that interval.
            if not (row['poll_id'] and re.fullmatch(r'(?:all|remove):[0-9a-f]{32}', row['poll_id'])):
                row['poll_id'] = None
            if row['poll_until'] is not None and not math.isfinite(row['poll_until']):
                row['poll_until'] = None
            result.append(row)
        return result
    except (sqlite3.Error, DBAPIError, UnicodeError):
        raise ChannelRegistryUnavailable() from None


def active_link_locked(conn, **scope) -> bool:
    return active_link_idle_cutoff_locked(conn, **scope) is not None


def active_link_idle_cutoff_locked(conn, *, instance_id, binding, owner_subject, pairing_epoch, now, device_id=None, epoch=None):
    """Indexed proof eligibility under the caller's existing registry transaction; never mint a proof here."""
    if not (instance_id and binding and owner_subject and pairing_epoch):
        return None
    key = scoped(links, Owner(binding, instance_id, owner_subject, pairing_epoch), device_id)
    rows = read_links(conn, key & (links.c.pairing_epoch == pairing_epoch) & links.c.credential_hash.is_not(None),
                      now, expected_epoch=epoch if epoch is not None else _UNSPECIFIED, witness=device_id is None)
    return next((r['last_seen'] + IDLE for r in rows if r['link_state'] == 'usable'), None)


def _admission_kind(device_kind):
    return 'link' if device_kind == 'iphone_app' else 'link:' + device_kind


def _link_kind(conn, row):
    if row['link_state'] != 'usable':
        return None
    try:
        device_kind = conn.scalar(select(link_kinds.c.device_kind).where(
            link_kinds.c.binding == row['binding'],
            link_kinds.c.subject == row['subject'],
            link_kinds.c.device_id == row['device_id'],
            link_kinds.c.link_epoch == row['epoch'],
        ))
    except DBAPIError as exc:
        if (
            not isinstance(exc.orig, sqlite3.OperationalError)
            or str(exc.orig) != 'no such table: device_channel_link_kinds'
        ):
            raise
        # Released v1 registries predate kind metadata and contain only iPhone links.
        device_kind = None
    return device_kind or 'iphone_app'


def known_code(conn, raw, now, kind='link'):
    row = conn.execute(select(codes).where(codes.c.digest == digest(raw), codes.c.kind == kind,
                                          codes.c.expires_at > now)).mappings().first()
    if not row:
        raise MobileError('device_unauthorized', 401)
    return row


@contextmanager
def settings_writer():
    """Translate only acquisition errors; the operation owns its errors and disposition."""
    with ExitStack() as transaction:
        try:
            conn = transaction.enter_context(get_cached_sqlite_engine(synchronous_full=True).begin())
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        except (SQLAlchemyError, sqlite3.Error, OSError):
            raise ChannelRegistryUnavailable() from None
        yield conn


def known_device(conn, credential, now, *, expected_kind=None):
    return _known_device_digest(conn, digest(credential), now, expected_kind=expected_kind)


def _known_device_digest(conn, key, now, *, expected_kind):
    rows = read_links(conn, links.c.credential_hash == key, now)
    if not rows:
        # Only recognized, previously issued credentials get a revocation answer.
        state = conn.scalar(select(digests.c.state).where(digests.c.digest == key))
        if state == 'retired':
            raise MobileError('link_revoked', 403)
        if state not in {None, 'open', 'closed', 'adoptable', 'adoption_spent'}:
            # A missing link with an installed (or unreadable) ledger state
            # proves neither revocation nor an unknown credential.
            raise MobileError('instance_eligibility_unavailable', 503)
        raise MobileError('unknown_credential', 401)
    row, = rows
    if row['link_state'] == 'indeterminate':
        raise MobileError('instance_eligibility_unavailable', 503)
    if row['link_state'] != 'usable':
        raise MobileError('link_revoked', 403)
    device_kind = _link_kind(conn, row)
    if device_kind != (expected_kind or 'iphone_app'):
        raise MobileError('device_kind_mismatch', 403)
    if expected_kind is not None:
        row = {**row, 'device_kind': device_kind}
    return row


def require_pairing(row, owner):
    if not owner.subject or (row['binding'], row['instance_id'], row['pairing_epoch']) != (
            owner.binding, owner.instance, owner.pairing_epoch):
        raise MobileError('instance_not_eligible', 403)


def require_owner(row, owner):
    require_pairing(row, owner)
    if row['subject'] != owner.subject:
        raise MobileError('instance_not_eligible', 403)


def issuer(conn, binding, subject, sid, now, *, device_kind='iphone_app'):
    from storage.models import state_meta
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
    if not sid or not subject or device_registry.binding_retired(conn, binding):
        raise MobileError('instance_not_eligible', 403)
    row = conn.execute(select(sessions).where(
        sessions.c.session_id == sid, sessions.c.binding == binding, sessions.c.subject == subject,
        sessions.c.kind == device_kind, sessions.c.identity_source == 'installation', sessions.c.cookie_exp > now,
        sessions.c.expires_at > now, ~select(state_meta.c.key).where(
            state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + sid).exists())).mappings().first()
    if not row:
        raise MobileError('instance_not_eligible', 403)
    return row


def issue(conn, owner, subject, sid, now, *, challenge=None, consent=None, rotate=False,
          device_kind='iphone_app'):
    installation = issuer(conn, owner.binding, subject, sid, now, device_kind=device_kind)
    device = installation['device_id']
    link_scope = scoped(links, owner, device, link_subject=subject)
    rows = read_links(conn, link_scope, now)
    link = rows[0] if rows else None
    if link and link['link_state'] == 'indeterminate':
        raise MobileError('instance_eligibility_unavailable', 503)
    if link and link['link_state'] == 'usable' and device_kind != 'iphone_app' and _link_kind(conn, link) != device_kind:
        raise MobileError('device_kind_mismatch', 403)
    if link and link['link_state'] == 'idle-expired':
        revoke(conn, link_scope, now)
    if link and link['link_state'] != 'usable':
        link = None
    kind = _admission_kind(device_kind) if consent is None else 'consent'
    key = and_(codes.c.issuer_sid == sid, codes.c.kind == kind)
    recent = conn.execute(select(codes.c.window_start, codes.c.issued).where(key)).first()
    window, count = (recent if recent and recent.window_start > now - 60 else (now, 0))
    if count >= 5:
        raise MobileError('link_rate_limited', 429)
    if consent is None and (not isinstance(challenge, str) or not TOKEN.fullmatch(challenge)):
        raise MobileError('invalid_payload')
    if consent is not None and not link:
        raise MobileError('device_revoked', 403)
    raw = secrets.token_urlsafe(32)
    if consent is None:
        if link and not rotate:
            raise MobileError('link_exists', 409)
        candidate_digest = base64.urlsafe_b64decode(challenge + '=').hex()
        if base64.urlsafe_b64encode(bytes.fromhex(candidate_digest)).decode().rstrip('=') != challenge:
            raise MobileError('invalid_payload')
        reserved = conn.execute(insert(digests).values(digest=candidate_digest, admission_hash=digest(raw),
                                                       state='open').on_conflict_do_nothing())
        if not reserved.rowcount:
            raise MobileError('credential_reused', 409)
    values = dict(digest=digest(raw), challenge=challenge, binding=owner.binding, instance_id=owner.instance,
                  subject=subject, pairing_epoch=owner.pairing_epoch, device_id=device, epoch=link['epoch'] if link else None,
                  prior_digest=link['credential_hash'] if link else None, expires_at=now+120, window_start=window,
                  issued=count+1, request_id=consent[0] if consent else None, scope_digest=consent[1] if consent else None,
                  grant_revision=link['grant_revision'] if consent else None)
    stmt = insert(codes).values(issuer_sid=sid, kind=kind, **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=['issuer_sid','kind'], set_=values))
    return {('approval' if consent else 'code'): raw, 'expires_at': datetime.fromtimestamp(now+120, timezone.utc).isoformat()}


def _consume(conn, code):
    # Keep the issuance window after successful redemption; otherwise redeem could reset the rate limit.
    conn.execute(codes.update().where(codes.c.digest == code['digest']).values(digest=None))


def precheck_redeem(conn, code_value, candidate, prior, now, *, adoption=False,
                    device_kind='iphone_app', digest_only=False):
    try:
        code = known_code(conn, code_value, now, kind=_admission_kind(device_kind))
    except MobileError as error:
        if error.code != 'device_unauthorized':
            raise
        mismatched = conn.scalar(select(codes.c.digest).where(
            codes.c.digest == digest(code_value),
            codes.c.expires_at > now,
            codes.c.kind.like('link%'),
        ))
        if mismatched is not None:
            raise MobileError('device_kind_mismatch', 403) from None
        raise
    if digest_only:
        if not isinstance(candidate, str) or not TOKEN.fullmatch(candidate):
            raise MobileError('invalid_payload')
        candidate_digest = base64.urlsafe_b64decode(candidate + '=').hex()
    else:
        candidate_digest = digest(candidate)
    challenge = base64.urlsafe_b64encode(bytes.fromhex(candidate_digest)).decode().rstrip('=')
    if digest_only and candidate != challenge:
        raise MobileError('invalid_payload')
    if not isinstance(code['challenge'], str) or not TOKEN.fullmatch(code['challenge']):
        raise MobileError('registry_unavailable', 503)
    if not secrets.compare_digest(challenge, code['challenge']):
        raise MobileError('device_unauthorized', 401)
    reservation = conn.execute(select(digests.c.state, digests.c.admission_hash).where(
        digests.c.digest == candidate_digest)).first()
    if reservation != ('open', code['digest']):
        raise MobileError('admission_closed', 409)
    expected = code['prior_digest']
    if expected is not None:
        if prior is None or not secrets.compare_digest(digest(prior), expected):
            raise MobileError('link_exists', 409)
        # Authenticate the prior bearer, then let the common reader classify
        # this saved admission's expected epoch on the same snapshot.
        active = known_device(conn, prior, now, expected_kind=device_kind)
        exact, = read_links(conn, links.c.credential_hash == expected, now, expected_epoch=code['epoch'])
        if exact['link_state'] == 'indeterminate':
            raise MobileError('instance_eligibility_unavailable', 503)
        if exact['link_state'] != 'usable' or active['pairing_epoch'] != code['pairing_epoch']:
            raise MobileError('link_changed', 409)
    elif prior is not None:
        # Only an explicitly admitted adoption may continue past this check.
        from storage.models import device_health_links as provenance
        if not adoption or not conn.scalar(select(digests.c.adoption_id).join(provenance,
                provenance.c.mobile_id == digests.c.adoption_id).where(digests.c.digest == digest(prior),
                digests.c.state == 'adoptable', provenance.c.binding == code['binding'],
                provenance.c.subject == code['subject'], provenance.c.device_id == code['device_id'])):
            raise MobileError('device_unauthorized', 401)
    return code, candidate_digest


def redeem(conn, owner, code_value, candidate, prior, now, *, device_kind='iphone_app', digest_only=False,
           direct_ingress: bool = False):
    code, candidate_digest = precheck_redeem(
        conn, code_value, candidate, prior, now, device_kind=device_kind, digest_only=digest_only,
    )
    return _install_link(conn, owner, code, candidate_digest, now, device_kind=device_kind, direct_ingress=direct_ingress)


def _install_link(conn, owner, code, candidate_digest, now, *, device_kind='iphone_app', direct_ingress: bool = False):
    require_pairing(code, owner)
    subject = code['subject']
    installation = issuer(
        conn, owner.binding, subject, code['issuer_sid'], now, device_kind=device_kind,
    )
    if installation['device_id'] != code['device_id'] or installation['kind'] != device_kind:
        raise MobileError('device_unauthorized', 401)
    key = scoped(links, owner, installation['device_id'], link_subject=subject)
    current = read_links(conn, key, now, expected_epoch=code['epoch'] if code['prior_digest'] is not None else _UNSPECIFIED)
    old = current[0] if current else None
    if old and old['link_state'] == 'indeterminate':
        raise MobileError('instance_eligibility_unavailable', 503)
    if old and old['link_state'] == 'usable' and device_kind != 'iphone_app' and _link_kind(conn, old) != device_kind:
        raise MobileError('device_kind_mismatch', 403)
    if old and old['link_state'] == 'idle-expired':
        raise MobileError('device_revoked', 403)
    if old and old['link_state'] == 'ended':
        old = None
    if (old['epoch'] if old else None, old['credential_hash'] if old else None) != (code['epoch'], code['prior_digest']):
        raise MobileError('link_changed', 409)
    # precheck_redeem checked the challenge-bound reservation on this same writer.
    active = old is not None
    if active:
        require_pairing(old, owner)
    epoch = _persist_link(
        conn, owner, subject, installation, candidate_digest, now, device_kind, old,
        secure_issued_at=now if direct_ingress else None,
    )
    from storage.device_legacy_attach import bind_first_link
    bind_first_link(conn, owner, installation, epoch, now)
    _consume(conn, code)
    return {'device_id': installation['device_id'], 'instance_id': owner.instance, 'link_epoch': epoch, 'device_channel': 1}


def _persist_link(conn, owner, subject, installation, candidate_digest, now, device_kind, old,
                  *, secure_issued_at: int | None = None):
    key = scoped(links, owner, installation['device_id'], link_subject=subject)
    active = old is not None
    epoch = old['epoch'] if active else secrets.token_hex(16)
    common = dict(credential_hash=candidate_digest, last_seen=now, display_name=installation['display_name'])
    if active:
        conn.execute(links.update().where(key).values(**common))
    else:
        values = dict(instance_id=owner.instance, pairing_epoch=owner.pairing_epoch, epoch=epoch, revoked_at=None,
                      manifest=None, grant_revision=0, grant_id=None, health_device_id=None,
                      poll_id=None, poll_until=None, **common)
        stmt = insert(links).values(binding=owner.binding, subject=subject, device_id=installation['device_id'], **values)
        conn.execute(stmt.on_conflict_do_update(index_elements=['binding','subject','device_id'], set_=values))
    if device_kind != 'iphone_app':
        kind_row = insert(link_kinds).values(
            binding=owner.binding,
            subject=subject,
            device_id=installation['device_id'],
            link_epoch=epoch,
            device_kind=device_kind,
        )
        conn.execute(kind_row.on_conflict_do_update(
            index_elements=['binding', 'subject', 'device_id'],
            set_={'link_epoch': epoch, 'device_kind': device_kind},
        ))
    # Each candidate is a fresh reservation. Omitting the stamp leaves it null
    # even when the outgoing credential had one or an older binary rotates it.
    install_digest = digests.update().where(digests.c.digest == candidate_digest).values(state='installed')
    if secure_issued_at is not None:
        install_digest = install_digest.values(secure_issued_at=secure_issued_at)
    conn.execute(install_digest)
    if active:
        conn.execute(digests.update().where(digests.c.digest == old['credential_hash']).values(state='retired'))
    return epoch


def close_admission(conn, credential, now, *, code=None):
    """Do not ACK just because a candidate hasn't redeemed yet. Serialize closure with installation."""
    key = digest(credential)
    record = conn.execute(select(digests.c.adoption_id, digests.c.admission_hash, digests.c.state).where(
        digests.c.digest == key,
    )).mappings().first()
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
    rows = read_links(conn, match, now)
    from storage.device_health_retirement import record_end
    from core import device_channel_release

    record_end(conn, match, now, rows)
    if device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL:
        from storage.browser_handover_grants import end_links

        end_links(conn, links, match, now)
    # Invalidate the paired codes even when no private cleanup epoch can be trusted.
    affected = select(links.c.device_id).where(match, links.c.binding == codes.c.binding,
                    links.c.subject == codes.c.subject, links.c.device_id == codes.c.device_id).exists()
    # Persist the positive disposition before clearing the current digest. A
    # missing link alone will not authorize a terminal bearer answer later.
    conn.execute(digests.update().where(digests.c.digest.in_(select(links.c.credential_hash).where(match)))
                 .values(state='retired'))
    conn.execute(codes.update().where(affected).values(digest=None))
    conn.execute(links.update().where(match).values(revoked_at=now, poll_id=None, poll_until=None,
                 grant_id=None, grant_revision=links.c.grant_revision+1, credential_hash=None))
    return rows
