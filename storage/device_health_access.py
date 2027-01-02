"""Ordered per-account access observations. No network or startup work here.

Track people independently of phone activity: a disconnected member can still
have retained days. A missing response only changes when to ask next. The sole
way a departure becomes an erase is a second, fresh, proved answer.
"""
from dataclasses import dataclass
import json
import math
import re
import secrets
import sqlite3
import time

from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config
from core.mobile_health_contract import MobileError
from storage import device_health_source as sources, device_health_retirement as retire
from storage import device_health_personal as personal
from storage.device_cutover import CutoverNotReady, open_paired_source
from vibe.connection_settings import suspend_elapsed


# Local wall clock: correcting a wrong date between proved refusals can shorten the actual retention period.
RETENTION = 7 * 86400
INTERVAL = 3600
PREFIX = 'device.health.member-access.v1:'


@dataclass(frozen=True, repr=False)
class Batch:
    instance: str
    binding: str
    pairing_epoch: str
    subs: tuple[str, ...]
    _owner: str
    _ticket: str
    _started: float


def _prefix(owner):
    return PREFIX + sources.fingerprint(owner.instance, owner.subject) + ':'


def key(owner, account):
    return _prefix(owner) + sources.fingerprint(account)


def track(reg, grant, *, publishing=False):
    if grant.owner == grant.account:
        return
    owner = sources.grant_owner(grant)
    k = key(owner, grant.account)
    if not publishing and reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key IN (?,?)',
            (k, sources.person_key(sources.CLEAR_PERSON, owner, grant.account))).first():
        return
    # A new consent is not the incarnation that a previous question covered.
    sources._set_meta(reg, k, dict(sub=grant.account, asked=None, ticket=None, asked_revision=None, revision=None,
                                   pairing=grant.pairing, closed=False, first_none=None), time.time())


def _revision(n):
    return type(n) is int and 0 <= n < 1 << 53


def _stamp(n):
    return n is None or type(n) in (int, float) and 0 < n < 1 << 63 and math.isfinite(n)


def _decode(owner, k, raw):
    try:
        row = json.loads(raw)
        sub = row['sub']
        if (isinstance(sub, str) and sub and sub != owner.subject and k == key(owner, sub)
                and type(row['closed']) is bool and _stamp(row['asked']) and _stamp(row['first_none'])
                and (row['first_none'] is None or row['closed'])
                and isinstance(row['pairing'], str) and row['pairing']
                and (row['revision'] is None or _revision(row['revision']))
                and (row['asked_revision'] is None or _revision(row['asked_revision']))
                and (row['ticket'] is None or sources.registry.usable_epoch(row['ticket'])
                     and row['asked'] is not None)):
            return row
    except (TypeError, KeyError, ValueError, RecursionError):
        pass
    raise MobileError('registry_unavailable', 503)


def _state(reg, owner, account):
    k = key(owner, account)
    run = getattr(reg, 'exec_driver_sql', None) or reg.execute
    row = run('SELECT value_json FROM state_meta WHERE key=?', (k,)).fetchone()
    return _decode(owner, k, row[0]) if row else None


def closed(reg, owner, account):
    if account is None or account == owner.subject:
        return False
    try:
        row = _state(reg, owner, account)
    except MobileError:
        return True  # withhold this person's Health, not their schedule or other people's sources
    return bool(row and row['closed'])


def link_closed(reg, link):
    owner = retire.observed_owner(reg, (link['instance_id'], link['binding'], link['pairing_epoch']))
    return bool(owner and closed(reg, owner, link['subject']))


def _current(reg, config):
    from core.handlers.devices import _scope
    try:
        owner = retire.observed_owner(reg, _scope(config))
        if owner is not None:
            sources.admit(reg, owner)
            return owner
    except MobileError:
        return None


def reserve(revision=None):
    """Return up to 20 oldest due subjects. The caller asks outside all locks."""
    if revision is not None and not _revision(revision):
        return None
    # No enrollment index: no config resolution, writer or private-store visit.
    from storage.db import get_cached_sqlite_engine
    with get_cached_sqlite_engine().connect() as reg:
        if not reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key>=? AND key<? LIMIT 1',
                                   (PREFIX, PREFIX + '\uffff')).first():
            return None
    with retire.writer() as reg:
        owner = _current(reg, V2Config.load())
        if not owner:
            return None
        prefix = _prefix(owner)
        now, due = time.time(), []
        for k, raw in reg.exec_driver_sql('SELECT key,value_json FROM state_meta WHERE key>=? AND key<?',
                                          (prefix, prefix + '\uffff')):
            try:
                row = _decode(owner, k, raw)
            except MobileError:
                continue  # no damaged record can authorize destruction or starve a sibling
            # A local historical ID outside the issuer's wire grammar must
            # not poison the entire batch. Its days are never erased here.
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', row['sub']):
                continue
            if row['pairing'] != owner.pairing_epoch:
                # Never carry a departure clock or revision through a new binding.
                row.update(pairing=owner.pairing_epoch, asked=None, asked_revision=None, revision=None, first_none=None)
            last = row['asked']
            # Remember a failed ask for throttling only. Its hint is not the
            # last proved revision and cannot veto a later periodic answer.
            seen = max(row['asked_revision'] or 0, row['revision'] or 0)
            if (last is None or not 0 <= now - last < INTERVAL or revision is not None and revision > seen):
                due.append((last or 0, k, row))
        if not due:
            return None
        rows, token = sorted(due)[:20], secrets.token_hex(16)
        for _, k, row in rows:
            row.update(asked=now, ticket=token, asked_revision=revision)
            sources._set_meta(reg, k, row, now)
        return Batch(owner.instance, owner.binding, owner.pairing_epoch, tuple(r['sub'] for _, _, r in rows),
                     owner.subject, token, suspend_elapsed())


def _answers(batch, response):
    members = response.get('members') if type(response) is dict else None
    if (type(members) is not list or len(members) != len(batch.subs)
            or not _revision(response.get('authorization_revision'))):
        return None
    for sub, entry in zip(batch.subs, members):
        if (type(entry) is not dict or entry.get('sub') != sub
                or entry.get('access') not in ('none', 'unknown', 'viewer', 'owner', 'member')):
            return None
    return members


def apply(batch, response):
    """Consume one authenticated response, once. Never take a timeout for evidence."""
    from vibe import remote_access
    results, erase = dict.fromkeys(batch.subs, 'ignored'), {}
    members = _answers(batch, response)
    revision = response['authorization_revision'] if members else None
    with retire.writer() as reg:
        config = V2Config.load()
        owner = _current(reg, config)
        if (not owner or (owner.instance, owner.binding, owner.pairing_epoch, owner.subject) !=
                (batch.instance, batch.binding, batch.pairing_epoch, batch._owner)):
            return results
        floor = remote_access._load_authorization_revision_snapshot(config)
        if not 0 <= suspend_elapsed() - batch._started < 180:
            return results
        now = time.time()
        # An unexpected owner is a question for owner reconciliation, not
        # authority to consume a sibling's days under the old observation.
        contrary = members and any(m['access'] == 'owner' for m in members)
        for i, sub in enumerate(batch.subs):
            try:
                row = _state(reg, owner, sub)
            except MobileError:
                continue
            if not row or row['ticket'] != batch._ticket or row['pairing'] != owner.pairing_epoch:
                continue
            row['ticket'] = None
            lower = max(row['asked_revision'] or 0, row['revision'] or 0, floor[0] if floor else 0)
            role = members[i]['access'] if members and revision >= lower else 'unknown'
            if role == 'owner':
                row['first_none'] = None
                results[sub] = 'reconcile_owner'
            elif role != 'unknown' and not contrary:
                row.update(revision=revision, closed=role != 'member')
                results[sub] = 'closed' if row['closed'] else 'open'
                if role != 'none':
                    row['first_none'] = None
                elif row['first_none'] is None or now < row['first_none']:
                    row['first_none'] = now
                elif min(row['asked'], now) - row['first_none'] >= RETENTION:
                    # Fence under this same observation. Recovery consumes the
                    # ordinary personal order, never a timer or another lookup.
                    try:
                        with reg.begin_nested():
                            intent = personal.order(reg, owner, sub, retire.paired(reg, open_paired_source),
                                                    caller='member-access')
                    except (MobileError, CutoverNotReady, OSError, sqlite3.Error, SQLAlchemyError):
                        intent = None  # keep the closure; a new proof must authorize a later attempt
                    if intent is not None:
                        erase[sub] = intent
                        continue
            sources._set_meta(reg, key(owner, sub), row, now)
    for sub, intent in erase.items():
        try:
            personal.finish(intent, open_source=open_paired_source)
        except (MobileError, CutoverNotReady, OSError, sqlite3.Error, SQLAlchemyError):
            continue  # committed fence and ordinary recovery own the remaining work
        results[sub] = 'deleted'
    return results
