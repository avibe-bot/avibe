"""Owner-link witness. Imported only by channel-capable builds.

One slot, one flight. The base has no consent; an optional endorsement is
published only after the *same* GET reconciles the exact Health generation.
"""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import Event, Lock
import json
import os
import secrets
import stat
import time

from config.v2_config import V2Config, config_file_lock
from storage import mobile_read_proof as proof
from storage.device_channel_registry import (IDLE, LAST_SEEN_FUTURE_TOLERANCE, USABLE_LAST_SEEN_SQL, USABLE_EPOCH_SQL,
                                            active_link_locked, active_link_idle_cutoff_locked)


_WITNESS = f'''SELECT subject,device_id,epoch FROM device_channel_links INDEXED BY ix_dcl_proof_witness
    WHERE binding=? AND instance_id=? AND pairing_epoch=? AND revoked_at IS NULL
    AND credential_hash IS NOT NULL AND last_seen>? AND {USABLE_LAST_SEEN_SQL} AND {USABLE_EPOCH_SQL} ORDER BY last_seen DESC LIMIT 1'''


def _sql(conn, stmt, args):
    return (getattr(conn, 'exec_driver_sql', None) or conn.execute)(stmt, args)


def _active(reg, scope, subject, device, epoch):
    return active_link_locked(reg, instance_id=scope[0], pairing_epoch=scope[1], binding=scope[2],
                              owner_subject=subject, device_id=device, epoch=epoch, now=int(time.time()))


def _select(reg, scope):
    now = int(time.time())
    row = _sql(reg, _WITNESS, (scope[2], scope[0], scope[1], now - IDLE, now + LAST_SEEN_FUTURE_TOLERANCE)).fetchone()
    if row and _active(reg, scope, *row):
        return tuple(row)
    return None


@proof._optional
def has_witness():
    with config_file_lock():
        scope = proof._scope(V2Config.load())
        if scope:
            with proof._registry(writer=False) as reg:
                return bool(_select(reg, scope))
    return False


def _grant(reg, scope, subject, mid):
    # A separate phone may be the scheduling witness. Pin the actual producing
    # phone's management epoch AND the grant id/revision; subject alone is not consent.
    row = _sql(reg, 'SELECT device_id,epoch,grant_id,grant_revision FROM device_channel_links '
               'WHERE health_device_id=? AND grant_id IS NOT NULL', (mid,)).fetchone()
    if row and _active(reg, scope, subject, row[0], row[1]):
        return list(row)
    return None


def well_formed(record):
    base = {'scope', 'subject', 'pid', 'generation', 'attempt', 'verified', 'witness', 'health'}
    if set(record) != base:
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
            and isinstance(channel, list) and len(channel) == 4 and _text(channel[0])
            and proof._hex_key(channel[1], 32) and _text(channel[2]) and type(channel[3]) is int and channel[3] >= 0)


def _text(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def witness_idle_cutoff(reg, record):
    instance, pairing, binding = record['scope']
    device, epoch = record['witness']
    return active_link_idle_cutoff_locked(reg, instance_id=instance, binding=binding,
        pairing_epoch=pairing, owner_subject=record['subject'], device_id=device, epoch=epoch, now=time.time())


def base_admits(reg, record):
    return _active(reg, record['scope'], record['subject'], *record['witness'])


def health_admits(reg, record):
    health = record['health']
    return (health is not None and base_admits(reg, record)
            and health['channel_grant'] == _grant(reg, record['scope'], record['subject'], health['device'])
            and proof._legacy_registry_admits({**record, **health}, reg))


@dataclass
class Reservation:
    slot: dict
    started: float
    candidate: dict | None
    published: dict | None = None


@proof._optional
def reserve(config, store=None, observed=None):
    pid = os.getpid()
    generation = proof._generation(pid)
    if not generation or not proof.current_process_owns_service_instance():
        return None
    with config_file_lock():
        scope = proof._scope(V2Config.load())
        if not scope or scope != proof._scope(config):
            return None
        with proof._registry(timeout=0) as reg:
            # Prefer the existing exact witness to avoid bouncing the proof
            # between equally active phones when last_seen changes between polls.
            old = proof._slot()
            if proof._age(old) is not None and old['scope'] == scope and base_admits(reg, old):
                witness = (old['subject'], *old['witness'])
            else:
                witness = _select(reg, scope)
            if not witness:
                return None
            subject, device, epoch = witness
            record = dict(scope=scope, subject=subject, witness=[device, epoch], pid=pid, generation=generation)
            carry = proof._age(old) is not None and all(old[k] == v for k, v in record.items())
            candidate = None
            if observed and store is not None and observed['owner_subject'] == subject:
                mid = observed['id']
                grant = _grant(reg, scope, subject, mid)
                if grant and not proof._pending(reg, mid):
                    with store.transaction(read_only=True, timeout=0) as db:
                        dev = store.read_enrollment(db)
                        if dev and (dev['id'], dev['instance_id'], dev['owner_subject']) == (mid, scope[0], subject):
                            candidate = dict(device=mid, grant=dev['grant'], channel_grant=grant,
                                             intent=proof._intent_generation(reg, mid), association=proof._association(reg, mid))
            # An outage can retain only the original deadline and exact authority.
            # A link-only reservation need never consult private state. Health
            # readers still revalidate any carried endorsement in both databases.
            health = old['health'] if carry and (store is None or candidate == old['health']) else None
            record.update(attempt=secrets.token_hex(16), health=health)
            if carry:
                record['verified'] = old['verified']
            parent = proof._path().parent
            parent.mkdir(exist_ok=True, mode=0o700)
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return None
            proof.write_atomic(proof._path(), json.dumps(record))
            return Reservation(record, proof.suspend_elapsed(), candidate)


@proof._optional
def publish_base(reservation, identity):
    if not reservation:
        return False
    prior = reservation.slot
    if (identity['id'], identity['owner_subject']) != (prior['scope'][0], prior['subject']):
        return False
    with config_file_lock():
        if proof._scope(V2Config.load()) != prior['scope']:
            return False
        with proof._registry(timeout=0) as reg:
            if proof._slot() != prior or not base_admits(reg, prior):
                return False
            # A new base never renews an old Health verification. Only the
            # reconciliation of this GET may attach the captured exact grant.
            verified = {**prior, 'verified': reservation.started, 'attempt': secrets.token_hex(16), 'health': None}
            if proof._age(verified) is None:
                return False
            proof.write_atomic(proof._path(), json.dumps(verified))
            reservation.published = verified
            return True


@proof._optional
def endorse(store, reservation):
    base = reservation.published
    if not base or not reservation.candidate:
        return
    record = {**base, 'health': reservation.candidate, 'attempt': secrets.token_hex(16)}
    with config_file_lock():
        if proof._scope(V2Config.load()) != record['scope']:
            return
        with proof._registry(timeout=0) as reg:
            if proof._slot() != base or not health_admits(reg, record):
                return
            with store.transaction(read_only=True, timeout=0) as db:
                if proof._private_admits({**record, **record['health']}, db) and proof._age(record) is not None:
                    proof.write_atomic(proof._path(), json.dumps(record))


@proof._optional
def ready():
    record = proof._slot()
    if proof._age(record) is None:
        return False
    with config_file_lock():
        if proof._scope(V2Config.load()) != record['scope']:
            return False
        with proof._registry(writer=False) as reg:
            return base_admits(reg, record) and proof._slot() == record and proof._age(record) is not None


def refresh():
    from core.handlers.mobile_health import live_owner
    if not has_witness():  # A stale timer or IPC hint must not reserve a writer on an idle instance.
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


def coordinated_refresh(store, *, periodic):
    """One GET at a time. Link-only leaders cannot reconcile a private candidate after the fact."""
    from core.handlers.mobile_health import refresh_health_owner
    from core.mobile_health_contract import MobileError

    global _active_flight
    if not proof.current_process_owns_service_instance():
        return False
    health = store is not None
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
        if health:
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
