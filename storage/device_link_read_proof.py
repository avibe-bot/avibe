"""Owner-link witness. Imported only by channel-capable builds.

One slot, one flight. The base has no consent; an optional endorsement is
published only after the *same* GET reconciles the exact Health generation.
"""
from __future__ import annotations

from concurrent.futures import Future
from functools import wraps
from dataclasses import dataclass, field
from threading import Event, Lock
import json
import os
import secrets
import sqlite3
import stat
import time

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from config.v2_config import V2Config
from core.mobile_health_contract import ChannelRegistryUnavailable, PairedSourceLocked
from vibe.health_refusal_log import log_device_cause
from vibe.system_secrets import try_remote_config_lock as try_config_file_lock
from storage.db import try_admitted_sqlite_writer
from storage.device_cutover_admission import CutoverBusy
from storage.lock import MigrationLockTimeout
from storage import mobile_read_proof as proof
from storage import device_channel_registry as registry
from storage.device_channel_registry import active_link_locked, active_link_idle_cutoff_locked


def _proof_busy(exc):
    try:
        if isinstance(exc, (MigrationLockTimeout, PairedSourceLocked)):
            return True
        if isinstance(exc, TimeoutError):
            # Credential generation changes also raise TimeoutError, but are not lock contention.
            return exc.args in (('config is busy',), ('database factory busy',))
        if isinstance(exc, (ChannelRegistryUnavailable, CutoverBusy)):
            # read_links raises from None; the original SQLite error is still its context.
            exc = exc.__cause__ or exc.__context__
        if isinstance(exc, DBAPIError):
            exc = exc.orig
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        code = getattr(exc, 'sqlite_errorcode', None)
        if code is not None:
            return code & 0xff in (5, 6)  # SQLITE_BUSY / SQLITE_LOCKED, including extended codes
        # Python 3.10 has no result code. Never format the exception.
        return exc.args[0].partition(':')[0] in ('database is locked', 'database table is locked', 'database schema is locked')
    except Exception:
        return False  # A diagnostic cannot break an optional operation.


def _optional(fn):
    # Only the proof is speculative. Acquisition, compatibility and file
    # failures cannot abort the mandatory live Health operation.
    @wraps(fn)
    def attempt(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            step = {'has_witness': 'witness_read', 'reserve': 'reservation',
                    '_stage': 'stage', 'publish_base': 'publish'}.get(fn.__name__)
            if step:
                cause = step + ('_busy' if _proof_busy(exc) else '_failed')
                log_device_cause('schedule_proof', cause, error=exc)
            return None
    return attempt


def _pool_scope(scope):
    c = registry.links.c
    return (c.binding == scope[2]) & (c.instance_id == scope[0]) & (c.pairing_epoch == scope[1])


def _active(reg, scope, subject, device, epoch):
    return active_link_locked(reg, instance_id=scope[0], pairing_epoch=scope[1], binding=scope[2],
                              owner_subject=subject, device_id=device, epoch=epoch, now=int(time.time()))


def _select(reg, scope):
    rows = registry.read_links(reg, _pool_scope(scope), int(time.time()), witness=True)
    return next(((r['subject'], r['device_id'], r['epoch']) for r in rows), None)


@_optional
def has_witness() -> bool | None:
    """None means the speculative read failed, not that the pool is empty."""
    with try_config_file_lock():
        scope = proof._scope(V2Config.load(), health=False)
        if scope:
            with proof._registry(writer=False, timeout=0) as reg:
                return bool(_select(reg, scope))
    return False


def producing_link(reg, scope, subject, mid):
    # A separate phone may be the scheduling witness. Pin the actual producing
    # phone's management epoch AND the grant id/revision; subject alone is not consent.
    if proof._scope(V2Config.load(), health=True) != scope:
        return None
    from storage import device_health_source as sources
    from storage.models import device_channel_observations
    owner = registry.Owner(scope[2], scope[0], subject, scope[1])
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    if execute('SELECT 1 FROM state_meta WHERE key IN (?,?,?,?)', (sources.ERASE_ROOT, sources.WITHDRAW_ROOT, sources.TRANSFER_ROOT, sources.erase_key(scope[0]))).fetchone():
        return None
    table = device_channel_observations.name
    if not execute(f'SELECT 1 FROM {table} WHERE binding=? AND instance_id=? AND subject=? AND pairing_epoch=? AND applied>0',
                   (owner.binding, owner.instance, owner.subject, owner.pairing_epoch)).fetchone():
        return None
    if sources.fenced(reg, owner, subject):
        return None
    slot = sources.slot(reg, owner)
    if not slot or slot['kind'] != 'grant' or slot['grant']['mobile'] != mid:
        return None
    g = slot['grant']
    c = registry.links.c
    rows = registry.read_links(reg, _pool_scope(scope) & (c.subject == g['account']) & (c.device_id == g['device']),
                               time.time(), expected_epoch=g['epoch'])
    if not rows or rows[0]['link_state'] != 'usable':
        return None
    row = rows[0]
    if (not row['credential_hash'] or (row['health_device_id'], row['grant_id'], row['grant_revision']) !=
            (mid, g['id'], g['revision']) or not execute('SELECT 1 FROM device_health_links WHERE mobile_id=? '
                'AND binding=? AND subject=? AND device_id=? AND cleanup_pending IS NULL AND linked_at IS NOT NULL',
                (mid, owner.binding, g['account'], g['device'])).fetchone()):
        return None
    return {**row, 'published_identity': sources.data.encode(g)}


def _grant_key(row):
    return [row[k] for k in ('subject','device_id','epoch','grant_id','grant_revision')]


def well_formed(record):
    base = {'scope', 'subject', 'pid', 'generation', 'attempt', 'verified', 'witness_subject', 'witness', 'health'}
    if set(record) != base:
        return False
    if not _text(record['witness_subject']):
        return False
    witness, health = record['witness'], record['health']
    if not (isinstance(witness, list) and len(witness) == 2 and _text(witness[0]) and proof._hex_key(witness[1], 32)):
        return False
    if health is None:
        return True
    if not isinstance(health, dict) or set(health) != {'device', 'grant', 'intent', 'association', 'channel_grant'}:
        return False
    channel = health['channel_grant']
    return (_text(health['device']) and proof._hex_key(health['grant'], 64)
            and (health['intent'] == 'initial' or proof._hex_key(health['intent'], 32))
            and (health['association'] is None or proof._hex_key(health['association'], 64))
            and isinstance(channel, list) and len(channel) == 5 and _text(channel[0]) and _text(channel[1])
            and proof._hex_key(channel[2], 32) and proof._hex_key(channel[3], 32)
            and type(channel[4]) is int and channel[4] > 0)


def _text(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def witness_idle_cutoff(reg, record):
    instance, pairing, binding = record['scope']
    device, epoch = record['witness']
    return active_link_idle_cutoff_locked(reg, instance_id=instance, binding=binding,
        pairing_epoch=pairing, owner_subject=record['witness_subject'], device_id=device, epoch=epoch, now=time.time())


def base_admits(reg, record):
    return _active(reg, record['scope'], record['witness_subject'], *record['witness'])


def endorsed_producer(reg, record):
    health = record['health']
    if health is None or not base_admits(reg, record) or not proof._legacy_registry_admits({**record, **health}, reg):
        return None
    row = producing_link(reg, record['scope'], record['subject'], health['device'])
    return row if row and health['channel_grant'] == _grant_key(row) else None


@dataclass
class Reservation:
    scope: list
    ticket: int
    slot: dict | None = None
    started: float = 0
    candidate: dict | None = None
    published: dict | None = None
    selection: object | None = None
    anchor: str | None = None


@_optional
def reserve(config, store=None, observed=None, *, open_source=None):
    if not proof.current_process_owns_service_instance():
        log_device_cause('schedule_proof', 'reservation_not_owner')
        return None
    with try_config_file_lock():
        current = V2Config.load()
        scope = proof._scope(current, health=False)
        if not scope or scope != proof._scope(config, health=False):
            log_device_cause('schedule_proof', 'reservation_scope_changed')
            return None
        with try_admitted_sqlite_writer() as reg:
            c = registry.observations.c
            subject = reg.scalar(select(c.subject).where(c.binding == scope[2], c.instance_id == scope[0],
                                                        c.pairing_epoch == scope[1]))
            if not _text(subject):
                log_device_cause('schedule_proof', 'reservation_no_subject')
                return None
            if store is None and open_source is None:
                ticket, anchor = registry.reserve_release(reg, scope[2], scope[0])
                reservation = Reservation(scope, ticket, anchor=anchor)
            else:
                reservation = Reservation(scope, registry.reserve_observation(reg, scope[2], scope[0]))
        # Commit the ticket before any optional witness, grant or slot work.
        health = current.remote_access.vibe_cloud.instance_kind == 'personal'
        _stage(reservation, subject, store, observed, open_source=open_source, health=health)
        return reservation


@_optional
def _stage(reservation, subject, store, observed, *, open_source=None, health):
    scope = reservation.scope
    pid = os.getpid()
    generation = proof._generation(pid)
    if not generation:
        log_device_cause('schedule_proof', 'stage_no_generation')
        return
    with proof._registry(timeout=0) as reg:
        # Prefer the existing exact witness to avoid bouncing the proof
        # between equally active phones when last_seen changes between polls.
        old = proof._slot()
        if (proof._age(old) is not None and old['scope'] == scope and old['subject'] == subject
                and base_admits(reg, old)):
            witness = (old['witness_subject'], *old['witness'])
        else:
            witness = _select(reg, scope)
        if not witness:
            log_device_cause('schedule_proof', 'stage_no_witness')
            return None
        account, device, epoch = witness
        record = dict(scope=scope, subject=subject, witness_subject=account, witness=[device, epoch],
                      pid=pid, generation=generation)
        carry = proof._age(old) is not None and all(old[k] == v for k, v in record.items())
        candidate = None
        if health and open_source is not None:
            from storage import device_health_source as sources
            from storage.device_health_selection import Selection, enrollment
            owner = registry.Owner(scope[2], scope[0], subject, scope[1])
            slot = sources.slot(reg, owner)
            if slot and slot['kind'] == 'grant':
                mid = slot['grant']['mobile']
                producer = producing_link(reg, scope, subject, mid)
                if producer and not proof._pending(reg, mid):
                    selected = Selection.published(open_source(reg), reg, producer)
                    with selected.source.mobile_store().transaction(read_only=True, timeout=0) as db:
                        dev = None if selected.awaiting_application(db) else enrollment(selected.device(db))
                    if dev is not None:
                        candidate = dict(device=mid,grant=dev['grant'],channel_grant=_grant_key(producer),
                                         intent=proof._intent_generation(reg,mid),association=proof._association(reg,mid))
                        reservation.selection = selected
        elif health and observed and store is not None and observed['owner_subject'] == subject:
            mid = observed['id']
            producer = producing_link(reg, scope, subject, mid)
            if producer and not proof._pending(reg, mid):
                with store.transaction(read_only=True, timeout=0) as db:
                    dev = store.read_enrollment(db)
                    if (dev and (dev['id'], dev['instance_id'], dev['owner_subject']) == (mid, scope[0], subject)
                            and db.execute('SELECT 1 FROM channel_health_proposals p JOIN devices d ON d.id=? '
                                           'WHERE p.id=? AND p.identity=? AND p.applied=1 AND p.metrics=d.metrics',
                                           (mid, producer['grant_id'], producer['published_identity'])).fetchone()):
                        candidate = dict(device=mid, grant=dev['grant'], channel_grant=_grant_key(producer),
                                         intent=proof._intent_generation(reg, mid), association=proof._association(reg, mid))
        # An outage can retain only the original deadline and exact authority.
        # A link-only reservation need never consult private state. Health
        # readers still revalidate any carried endorsement in both databases.
        endorsement = old['health'] if health and carry and (
            (store is None and open_source is None) or candidate == old['health']) else None
        record.update(attempt=secrets.token_hex(16), health=endorsement)
        if carry:
            record['verified'] = old['verified']
        parent = proof._path().parent
        parent.mkdir(exist_ok=True, mode=0o700)
        if not stat.S_ISDIR(parent.lstat().st_mode):
            log_device_cause('schedule_proof', 'stage_bad_directory')
            return None
        proof.write_atomic(proof._path(), json.dumps(record))
        reservation.slot, reservation.started, reservation.candidate = record, proof.suspend_elapsed(), candidate


@_optional
def publish_base(reservation, identity, *, already_observed=False, open_source=None):
    if not reservation:
        return False
    prior = reservation.slot
    anchor = None if already_observed or open_source is not None else reservation.anchor
    instance, pairing, binding = reservation.scope
    if identity['id'] != instance or not _text(identity.get('owner_subject')):
        log_device_cause('schedule_proof', 'publish_identity_invalid')
        return False
    owner = registry.Owner(binding, instance, identity['owner_subject'], pairing)
    with try_config_file_lock():
        config = V2Config.load()
        if proof._scope(config, health=False) != reservation.scope:
            log_device_cause('schedule_proof', 'publish_scope_changed')
            return False
        # The live answer is transfer evidence even when the slot was vetoed.
        # Commit this fence before trying to publish anything based on it.
        if not already_observed:
            with try_admitted_sqlite_writer() as reg:
                accepted = registry.observe(reg, owner, reservation.ticket, int(time.time()), anchor=anchor)
            if not accepted:
                log_device_cause('schedule_proof', 'publish_rejected')
                return False
            if (open_source is not None and config.remote_access.vibe_cloud.instance_kind == 'personal'
                    and 0 <= proof.suspend_elapsed() - reservation.started < 180):
                from storage.device_health_retirement import settle_fresh_transfer
                with try_admitted_sqlite_writer() as reg:
                    settle_fresh_transfer(reg, owner, reservation.ticket, open_source, started=reservation.started)
        if not prior or owner.subject != prior['subject']:
            if prior:
                log_device_cause('schedule_proof', 'publish_subject_changed')
            return False
        with try_admitted_sqlite_writer() as reg:
            if (not registry.observation_current(reg, owner, reservation.ticket, anchor=anchor) or
                    proof._slot() != prior or not base_admits(reg, prior)):
                log_device_cause('schedule_proof', 'publish_superseded')
                return False
            # A new base never renews an old Health verification. Only the
            # reconciliation of this GET may attach the captured exact grant.
            verified = {**prior, 'verified': reservation.started, 'attempt': secrets.token_hex(16), 'health': None}
            if proof._age(verified) is None:
                log_device_cause('schedule_proof', 'publish_expired')
                return False
            proof.write_atomic(proof._path(), json.dumps(verified))
            reservation.published = verified
            return True


@_optional
def endorse(store, reservation, *, open_source=None):
    base = reservation.published
    if not base or not reservation.candidate:
        return
    record = {**base, 'health': reservation.candidate, 'attempt': secrets.token_hex(16)}
    with try_config_file_lock():
        if proof._scope(V2Config.load(), health=True) != record['scope']:
            return
        with proof._registry(timeout=0) as reg:
            producer = endorsed_producer(reg, record)
            if proof._slot() != base or not producer:
                return
            selected = None
            if open_source is not None:
                from storage.device_health_selection import Selection
                selected = Selection.published(open_source(reg), reg, producer)
                if selected != reservation.selection:
                    return
                store = selected.source.mobile_store()
            with store.transaction(read_only=True, timeout=0) as db:
                if proof._private_admits({**record, **record['health']}, db, selection=selected) and proof._age(record) is not None:
                    proof.write_atomic(proof._path(), json.dumps(record))


@_optional
def ready() -> bool | None:
    """None means the speculative read failed, not that a refresh is needed."""
    record = proof._slot()
    if proof._age(record) is None:
        return False
    with try_config_file_lock():
        if proof._scope(V2Config.load(), health=False) != record['scope']:
            return False
        with proof._registry(writer=False, timeout=0) as reg:
            return base_admits(reg, record) and proof._slot() == record and proof._age(record) is not None


def refresh():
    from core.handlers.mobile_health import live_owner
    if not (witness := has_witness()):  # A stale timer or IPC hint must not reserve a writer on an idle instance.
        if witness is False:
            log_device_cause('schedule_proof', 'refresh_no_witness')
        return False
    cfg = V2Config.load()
    reservation = reserve(cfg)
    return bool(reservation and publish_base(reservation, live_owner(cfg)))


@dataclass
class _Flight:
    health: bool
    outcome: Future = field(default_factory=Future)
    turn: Event = field(default_factory=Event)
    following: _Flight | None = None


_lock = Lock()
_active_flight: _Flight | None = None


def coordinated_refresh(store, *, periodic, open_source=None):
    """One GET at a time. Link-only leaders cannot reconcile a private candidate after the fact."""
    from core.handlers.mobile_health import refresh_health_owner
    from core.mobile_health_contract import MobileError

    global _active_flight
    if not proof.current_process_owns_service_instance():
        log_device_cause('schedule_proof', 'service_not_owner')
        return False
    if (store is not None or open_source is not None) and V2Config.load().remote_access.vibe_cloud.instance_kind == 'organization':
        # The same controller maintenance tick issues a base proof, without
        # resolving or repairing a private Health producer.
        store = open_source = None
    health = store is not None or open_source is not None
    with _lock:
        flight = _active_flight
        if flight is None:
            flight = _active_flight = _Flight(health)
            flight.turn.set()
            leader = True
        elif health and not flight.health:
            # Reserve the next turn *before* waiting. All Health callers behind
            # this link flight share the same follow-up, even on an outage.
            leader = flight.following is None
            if leader:
                flight.following = _Flight(True)
            flight = flight.following
        else:
            leader = False
    if not leader:
        return flight.outcome.result()
    flight.turn.wait()
    try:
        if open_source is not None:
            from core.handlers.mobile_health import live_owner
            result = False
            from storage.device_health_instance_repair import reconcile
            repaired = periodic and reconcile(open_source)
            if repaired:
                log_device_cause('schedule_proof', 'health_repaired')
            elif (witness := has_witness()):
                cfg = V2Config.load()
                reservation = reserve(cfg, open_source=open_source)
                if reservation and publish_base(reservation, live_owner(cfg), open_source=open_source):
                    endorse(None, reservation, open_source=open_source)
                    result = True
            elif witness is False:
                log_device_cause('schedule_proof', 'refresh_no_witness')
        elif health:
            result = bool(store.active_device() and refresh_health_owner(store))
        else:
            result = bool((not periodic and ready()) or refresh())
    except MobileError as exc:
        if exc.code != 'instance_eligibility_unavailable':
            flight.outcome.set_exception(exc)
            raise
        result = False
    except BaseException as exc:
        flight.outcome.set_exception(exc)
        raise
    finally:
        with _lock:
            _active_flight = flight.following
            if _active_flight is not None:
                _active_flight.turn.set()
    flight.outcome.set_result(result)
    return result
