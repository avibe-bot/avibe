"""Service-issued, read-only proof. The registry writer lock serializes the single slot.

A sweep reserves its slot before network I/O. Contrary evidence removes that
reservation too: a late success cannot resurrect an invalidated observation.
"""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import wraps
import json
import math
import os
import secrets
import sqlite3
import stat
import sys
import threading

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config, config_file_lock
from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore, mobile_store_path
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_generation, reset_in_progress
from vibe.connection_settings import suspend_elapsed
from vibe.device_metadata import binding_key
from vibe.runtime import current_process_owns_service_instance, process_start_token, service_lock_held_by

MAX_AGE = 180


def _path():
    return mobile_store_path().with_name('owner-read-proof.v1')


def _slot():
    path = _path()
    if path.parent.is_symlink():
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8192:
                return {}
            record = json.loads(f.read(8193))
            return record if isinstance(record, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


@contextmanager
def _registry(*, timeout=5):
    # Both registry checks are primary-key reads. Do not initialize/migrate the
    # main database or load its ORM in a fresh CLI process just to check them.
    uri = paths.get_sqlite_state_path().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=timeout)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        yield conn  # no registry writes; close releases the reservation


def _optional(fn):
    """Failure of an optimization must not skip the ordinary live operation."""
    @wraps(fn)
    def attempt(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (OSError, ValueError, sqlite3.DatabaseError):
            return None
    return attempt


@_optional
def invalidate_device_locked(mid):
    """At full disconnect/owner-check intent, even if the worker later expires."""
    if _slot().get('device') == mid:
        write_atomic(_path(), '{}')


def observe(subject):
    """Best-effort veto only; never delay a general permissions GET for a registry writer."""
    hint = _slot()
    if not hint or (subject and hint.get('subject') == subject):
        return
    with _registry(timeout=0):
        record = _slot()
        if record and (not subject or record.get('subject') != subject):
            write_atomic(_path(), '{}')


def _scope(cfg):
    cloud = cfg.remote_access.vibe_cloud
    reset = reset_generation()
    if reset is None or cloud.instance_kind != 'personal' or cloud.runtime_credentials() is None:
        return None
    return [cloud.instance_id, pairing_epoch(cfg), binding_key(cloud.instance_id, cloud.session_secret), reset]


def _pending(conn, mid):
    execute = getattr(conn, 'exec_driver_sql', None) or conn.execute
    return execute(
        'SELECT 1 FROM device_health_links WHERE mobile_id=? AND cleanup_pending=1 '
        'UNION ALL SELECT 1 FROM device_health_owner_checks WHERE mobile_id=? LIMIT 1', (mid, mid),
    ).fetchone() is not None


def _intent_generation(conn, mid):
    execute = getattr(conn, 'exec_driver_sql', None) or conn.execute
    row = execute('SELECT value_json FROM state_meta WHERE key=?', ('device.health.disconnect.' + mid,)).fetchone()
    return json.loads(row[0]) if row else 'initial'


def _generation(pid):
    if type(pid) is not int or pid <= 0 or not (sys.platform.startswith('linux') or sys.platform in ('darwin', 'win32')):
        return None
    return process_start_token(pid) if service_lock_held_by(pid) else None


def _well_formed(record):
    def text(value):
        return isinstance(value, str) and bool(value) and value == value.strip()

    def hex_key(value, size):
        return isinstance(value, str) and len(value) == size and all(c in '0123456789abcdef' for c in value)

    scope = record.get('scope')
    started = record.get('verified')
    return (set(record) == {'scope', 'device', 'subject', 'pid', 'generation', 'attempt', 'verified', 'grant', 'intent'}
            and isinstance(scope, list) and len(scope) == 4 and text(scope[0])
            and (scope[3] == 'initial' or hex_key(scope[3], 32))
            and (record['intent'] == 'initial' or hex_key(record['intent'], 32)) and hex_key(record['grant'], 64)
            and hex_key(scope[1], 64) and hex_key(scope[2], 64)
            and text(record['device']) and text(record['subject']) and text(record['generation'])
            and type(record['pid']) is int and 0 < record['pid'] <= 2**31 - 1
            and hex_key(record['attempt'], 32)
            and type(started) in (int, float) and 0 <= started < 2**63 and math.isfinite(started))


def _age(record):
    if not _well_formed(record):
        return None
    started = record['verified']
    try:
        if _generation(record.get('pid')) == record['generation']:
            age = suspend_elapsed() - started
            return age if 0 <= age < MAX_AGE else None
    except (OSError, OverflowError, ValueError, AttributeError):
        pass
    return None


@_optional
def reserve(store, config, observed):
    """Only a paired service sweep reserves; preserve a still-valid prior proof during I/O."""
    pid = os.getpid()
    generation = _generation(pid)
    if not generation:
        return None
    with config_file_lock():
        scope = _scope(V2Config.load())
        if not scope or scope != _scope(config) or not observed:
            return None
        with _registry() as reg, store.transaction() as db:
            dev = MobileStore.read_enrollment(db)
            if (not dev or dev['id'] != observed['id'] or not dev['owner_subject'] or dev['instance_id'] != scope[0]
                    or _pending(reg, dev['id'])):
                return None
            record = dict(scope=scope, device=dev['id'], subject=dev['owner_subject'], pid=pid, generation=generation,
                          intent=_intent_generation(reg, dev['id']), grant=dev['grant'])
            old = _slot()
            if all(old.get(k) == v for k, v in record.items()):
                record['verified'] = old.get('verified')
            record['attempt'] = secrets.token_hex(16)
            write_atomic(_path(), json.dumps(record))
            return record, suspend_elapsed()


def _admitted(record, db, reg):
    dev = MobileStore.read_enrollment(db)
    return (dev and dev['id'] == record.get('device') and dev['instance_id'] == record['scope'][0]
            and dev['owner_subject'] and dev['owner_subject'] == record.get('subject')
            and dev['grant'] == record['grant'] and _registry_admits(record, reg)
            and MobileStore.read_owner_settled(db, dev['owner_subject']))


@_optional
def publish(store, reservation, identity):
    if not reservation:
        return
    record, started = reservation
    if identity['owner_subject'] != record['subject'] or identity['id'] != record['scope'][0]:
        return
    with config_file_lock():
        if _scope(V2Config.load()) != record['scope']:
            return
        with _registry() as reg, store.transaction() as db:
            if _slot() != record or not _admitted(record, db, reg):
                return
            verified = {**record, 'verified': started}
            if _age(verified) is not None:
                write_atomic(_path(), json.dumps(verified))


@_optional
def local_result(operation):
    """A miss is not a denial. Do not open private SQLite for a missing/stale preflight."""
    hint = _slot()
    if _age(hint) is None:
        return None
    with config_file_lock(), _registry() as reg:
        if (hint != _slot() or _scope(V2Config.load()) != hint['scope'] or _age(hint) is None
                or not _registry_admits(hint, reg)):
            return None
        try:
            store = MobileStore(existing_only=True)
        except MobileError:
            return None
    # May prune history and publish scheduling hints: never take the shared
    # registry writer until this finishes. A hint cannot authorize disclosure.
    store.cleanup()
    with config_file_lock():
        scope = _scope(V2Config.load())
        with _registry() as reg, store.transaction() as db:
            record = _slot()
            if not _validated_locked(record, scope, reg, db):
                return None
            return operation(store, db)


def _registry_admits(record, reg):
    mid = record['device']
    return not _pending(reg, mid) and _intent_generation(reg, mid) == record['intent']


@dataclass(frozen=True)
class OwnerProof:
    instance_id: str
    binding: str
    pairing_epoch: str
    owner_subject: str
    age_seconds: float


def _validated_locked(record, scope, registry, db):
    if not _well_formed(record) or not scope or scope != record['scope'] or reset_in_progress():
        return None
    if not _admitted(record, db, registry):
        return None
    age = _age(record)
    return None if age is None else OwnerProof(scope[0], scope[2], scope[1], record['subject'], age)


@_optional
def validate_schedule_proof_locked(config, registry_conn, *, health_conn=None) -> OwnerProof | None:
    """Schedule only. Caller holds config → registry BEGIN IMMEDIATE → private writer.

    Do not carry the result outside the releasing transaction. While the witness
    is a Health enrollment, its private writer transaction must still be held.
    No network, new transactions, migration or value-row access.
    """
    if health_conn is None or not health_conn.in_transaction:
        return None
    scope = _scope(V2Config.load())  # Caller may have loaded its config before acquiring the fence.
    if not scope or scope != _scope(config):
        return None
    return _validated_locked(_slot(), scope, registry_conn, health_conn)


_flight_lock = threading.Lock()
_flight: Future | None = None


def refresh_service_proof(store=None) -> bool:
    """Controller only. An eligibility sweep and overlapping misses share its one GET."""
    from core.handlers.mobile_health import current_identity

    global _flight
    scheduled = store is not None
    if not scheduled and not current_process_owns_service_instance():
        return False
    with _flight_lock:
        flight = _flight
        if flight is None:
            flight = _flight = Future()
            leader = True
        else:
            leader = False
    if not leader:
        return flight.result()
    try:
        if not scheduled and local_result(lambda _store, _db: True):
            ready = True  # Hint only. Admission must use validate_schedule_proof_locked.
        elif not scheduled and not mobile_store_path().is_file():
            ready = False
        else:
            store = store or MobileStore(existing_only=True)
            if store.active_device():
                current_identity(store, service_sweep=True)
            ready = bool(local_result(lambda _store, _db: True)) if not scheduled else _age(_slot()) is not None
        flight.set_result(ready)
        return ready
    except MobileError as exc:
        if exc.code == 'instance_eligibility_unavailable':
            flight.set_result(False)
            return False
        flight.set_exception(exc)
        raise
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    finally:
        with _flight_lock:
            _flight = None


def prepare_schedule_proof() -> bool:
    """Outside all locks, only after local schedule/caller/link preflight. Not authority."""
    if local_result(lambda _store, _db: True):
        return True
    if current_process_owns_service_instance():
        return refresh_service_proof()
    from vibe.internal_client import prepare_schedule_proof_sync
    return prepare_schedule_proof_sync()
