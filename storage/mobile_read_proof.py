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
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from core import device_channel_release
from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
from storage.mobile_store import MobileStore, mobile_store_path
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.connection_settings import suspend_elapsed
from vibe.system_secrets import require_remote_access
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
def _registry(*, timeout=5, writer=True):
    # Both registry checks are primary-key reads. Do not initialize/migrate the
    # main database or load its ORM in a fresh CLI process just to check them.
    path = paths.get_sqlite_state_path()
    if writer and device_channel_release.SHIPS_V1:
        from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding

        try:
            connection = RegistryBinding(path).open_writer(sqlite3.connect, isolation_level=None, timeout=timeout)
        except IncompatibleDatabaseRevisionError as exc:
            raise ChannelRegistryUnavailable() from exc
    else:
        uri = path.as_uri() + ('?mode=rw' if writer else '?mode=ro')
        connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=timeout)
    with closing(connection) as conn:
        conn.execute('BEGIN IMMEDIATE' if writer else 'BEGIN')
        yield conn  # no registry writes; close releases the reservation


def _optional(fn):
    """Failure of an optimization must not skip the ordinary live operation."""
    @wraps(fn)
    def attempt(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (OSError, ValueError, RecursionError, sqlite3.DatabaseError, ChannelRegistryUnavailable):
            return None
    return attempt


@_optional
def invalidate_device_locked(mid):
    """At full disconnect/owner-check intent, even if the worker later expires."""
    record = _slot()
    if device_channel_release.SHIPS_V1:
        # A live Health pause cancels any in-flight endorsement, even when its
        # candidate is not yet on disk. Never manufacture a positive by editing
        # a malformed reservation. A valid base still says nothing about Health.
        if record:
            if _age(record) is None:
                write_atomic(_path(), '{}')
            else:
                write_atomic(_path(), json.dumps({**record, 'attempt': secrets.token_hex(16), 'health': None}))
    elif record.get('device') == mid:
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


def _scope(cfg, *, health):
    cloud = cfg.remote_access.vibe_cloud
    kinds = ('personal',) if health else ('personal', 'organization')
    if reset_in_progress() or cloud.instance_kind not in kinds or cloud.runtime_credentials() is None:
        return None
    epoch = pairing_epoch(cfg)
    # Permission/rejection writers share the config lock. Treat damaged or
    # inaccessible evidence as unknown, not as proof of a healthy binding.
    root = paths.get_state_dir()
    try:
        (root / 'pending-pairing.json').lstat()
    except FileNotFoundError:
        pass
    else:
        return None
    try:
        fd = os.open(root / 'remote-binding-rejection.json', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        # A dangling link is damaged evidence on platforms without O_NOFOLLOW.
        if (root / 'remote-binding-rejection.json').is_symlink():
            return None
    else:
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return None
            record = json.loads(stream.read(8193))
        if (not isinstance(record, dict) or not _hex_key(record.get('epoch'), 64)
                or type(record.get('since')) not in (int, float) or not 0 <= record['since'] < 2**63
                or record['epoch'] == epoch):
            return None
    from vibe.remote_access import device_binding
    return [cloud.instance_id, epoch, device_binding(cfg)]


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


def _hex_key(value, size):
    return isinstance(value, str) and len(value) == size and all(c in '0123456789abcdef' for c in value)


def _well_formed(record):
    def text(value):
        return isinstance(value, str) and bool(value) and value == value.strip()

    hex_key = _hex_key

    scope = record.get('scope')
    started = record.get('verified')
    if device_channel_release.SHIPS_V1:
        from storage import device_link_read_proof as links
        shape = links.well_formed(record)
    else:
        shape = (set(record) == {'scope', 'device', 'subject', 'pid', 'generation', 'attempt', 'verified', 'grant', 'intent', 'association'}
                 and (record['association'] is None or hex_key(record['association'], 64))
                 and (record['intent'] == 'initial' or hex_key(record['intent'], 32)) and hex_key(record['grant'], 64)
                 and text(record['device']))
    return (shape and isinstance(scope, list) and len(scope) == 3 and text(scope[0])
            and hex_key(scope[1], 64) and hex_key(scope[2], 64)
            and text(record['subject']) and text(record['generation'])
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
    if device_channel_release.SHIPS_V1:
        from storage import device_link_read_proof as links
        return links.reserve(config, store, observed)
    pid = os.getpid()
    generation = _generation(pid)
    if not generation:
        return None
    with config_file_lock():
        scope = _scope(V2Config.load(), health=True)
        if not scope or scope != _scope(config, health=True) or not observed:
            return None
        with _registry(timeout=0) as reg, store.transaction(timeout=0) as db:
            dev = MobileStore.read_enrollment(db)
            if (not dev or dev['id'] != observed['id'] or not dev['owner_subject'] or dev['instance_id'] != scope[0]
                    or _retired(reg, scope[2]) or _pending(reg, dev['id'])):
                return None
            record = dict(scope=scope, device=dev['id'], subject=dev['owner_subject'], pid=pid, generation=generation,
                          intent=_intent_generation(reg, dev['id']), grant=dev['grant'],
                          association=_association(reg, dev['id']))
            old = _slot()
            # Only carry an already-admissible timestamp, never repair invalid
            # evidence into a positive reservation while a live check is pending.
            if (_age(old) is not None and all(old[k] == v for k, v in record.items())
                    and MobileStore.read_owner_settled(db, dev['owner_subject'])):
                record['verified'] = old['verified']
            record['attempt'] = secrets.token_hex(16)
            write_atomic(_path(), json.dumps(record))
            return record, suspend_elapsed()


def _private_admits(record, db, *, selection=None):
    if selection is not None:
        from storage.device_health_selection import enrollment
        dev = enrollment(selection.device(db))
        return dev == dict(id=record['device'], instance_id=record['scope'][0], grant=record['grant'])
    dev = MobileStore.read_enrollment(db)
    return (dev and dev['id'] == record.get('device') and dev['instance_id'] == record['scope'][0]
            and dev['owner_subject'] and dev['owner_subject'] == record.get('subject')
            and dev['grant'] == record['grant']
            and MobileStore.read_owner_settled(db, dev['owner_subject']))


@_optional
def publish(store, reservation, identity):
    if not reservation:
        return
    if device_channel_release.SHIPS_V1:
        from storage import device_link_read_proof as links
        return links.endorse(store, reservation)
    record, started = reservation
    if identity['owner_subject'] != record['subject'] or identity['id'] != record['scope'][0]:
        return
    with config_file_lock():
        if _scope(V2Config.load(), health=True) != record['scope']:
            return
        with _registry(timeout=0) as reg, store.transaction(timeout=0) as db:
            if _slot() != record or not _registry_admits(record, reg) or not _private_admits(record, db):
                return
            verified = {**record, 'verified': started}
            if _age(verified) is not None:
                write_atomic(_path(), json.dumps(verified))


class _Miss(Exception):
    """Discard the staged result and let the caller run the original live path."""


class ReadAdmission:
    def __init__(self, record, *, open_source=None):
        self.open_source, self.selection = open_source, None
        self.record = record
        self.health = {**record, **(record['health'] or {})} if device_channel_release.SHIPS_V1 else record

    def check_external(self):
        from vibe.system_secrets import try_remote_config_lock as try_config_file_lock
        record = self.record
        enabled = device_channel_release.SHIPS_V1
        with (try_config_file_lock() if enabled else config_file_lock()):
            if _scope(V2Config.load(), health=True) != record['scope'] or _slot() != record:
                raise _Miss
            with _registry(writer=False, timeout=0 if enabled else 5) as reg:
                # _retired's SELECT, not BEGIN, pins the admission snapshot.
                evidence = _registry_admits(record, reg)
                if not evidence or _slot() != record or _age(record) is None:
                    raise _Miss
                if self.open_source is not None:
                    if not enabled or not record['health']:
                        raise _Miss
                    from storage.device_health_selection import Selection
                    selected = Selection.published(self.open_source(reg), reg, evidence)
                    from core.handlers.mobile_health import remembered_owner
                    try:
                        identity, _ = remembered_owner(V2Config.load())
                    except MobileError:
                        identity = {}
                    email = identity.get('owner') if (identity.get('id'), identity.get('owner_subject')) == (selected.instance, record['subject']) else None
                    selected = selected.for_history(reg, record['subject'], email)
                    if self.selection is not None and self.selection != selected:
                        raise _Miss
                    self.selection = selected
                if enabled:
                    from storage.device_health_data import stored_manifest
                    zone = stored_manifest(evidence).get('timezone')
                    if hasattr(self, 'source_zone') and self.source_zone != zone:
                        raise _Miss  # do not audit a window reduced in the previous zone
                    self.source_zone = zone
                    self.source_device = (evidence['device_id'], evidence['display_name'] or 'iPhone')

    def check_producer(self, db, device):
        # Bind the actual producing row, not just a second active-device lookup.
        if not device or device['id'] != self.health['device']:
            raise _Miss
        self.check_private(db)

    def check_private(self, db):
        if not _private_admits(self.health, db, selection=self.selection):
            raise _Miss

    def check_release(self, db):
        self.check_private(db)
        if _age(self.record) is None:
            raise _Miss


@_optional
def local_result(operation, *, open_source=None):
    from core.mobile_health_authority import require_health_command_authority

    require_health_command_authority()  # A refusal is not a cache miss.
    record = _slot()
    if _age(record) is None:
        return None
    proof = ReadAdmission(record, open_source=open_source)
    try:
        proof.check_external()
        # A paired miss must go to live paired admission, never a released constructor.
        store = proof.selection if open_source is not None else MobileStore(existing_only=True)
        return operation(store, proof)
    except Exception:
        # The entire optional producer (private open, parsing, reduction and
        # commit) is speculative. Only the live path may return a diagnostic.
        # Do not log device-derived exceptions or intercept process cancellation.
        return None


def _retired(reg, binding):
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    return execute('SELECT 1 FROM state_meta WHERE key=?', ('remote_access.retired_registry.v1:' + binding,)).fetchone()


def _association(reg, mid):
    import hashlib
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    link = execute('SELECT binding,subject,device_id,linked_at FROM device_health_links WHERE mobile_id=?',
                   (mid,)).fetchone()
    return hashlib.sha256(json.dumps(list(link)).encode()).hexdigest() if link is not None else None


def _registry_admits(record, reg):
    if device_channel_release.SHIPS_V1:
        from storage import device_link_read_proof as links
        return links.endorsed_producer(reg, record)
    return _legacy_registry_admits(record, reg)


def _legacy_registry_admits(record, reg):
    mid = record['device']
    return (not _retired(reg, record['scope'][2]) and not _pending(reg, mid)
            and _intent_generation(reg, mid) == record['intent'] and _association(reg, mid) == record['association'])


@dataclass(frozen=True)
class OwnerProof:
    instance_id: str
    binding: str
    pairing_epoch: str
    owner_subject: str
    age_seconds: float


@dataclass(frozen=True)
class ScheduleOwnerProof(OwnerProof):
    witness_subject: str
    witness_device: str
    witness_epoch: str
    witness_idle_until: float
    verified: float
    service_pid: int
    service_generation: str

    def decision_wall(self, *, wall, elapsed):
        # Read the wall clock once after generation validation. The caller must
        # use this very sample for bearer, target, lease and push expiry too.
        try:
            if _generation(self.service_pid) != self.service_generation:
                return None
            now = wall()
            from storage.device_channel_registry import idle_window_start
            return now if (idle_window_start(self.witness_idle_until) <= now < self.witness_idle_until
                           and 0 <= elapsed() - self.verified < MAX_AGE) else None
        except (OSError, ValueError, OverflowError, AttributeError):
            return None


def _validated_locked(record, scope, registry, db):
    if not _well_formed(record) or not scope or scope != record['scope'] or reset_in_progress():
        return None
    if not _registry_admits(record, registry) or not _private_admits(record, db):
        return None
    age = _age(record)
    return None if age is None else OwnerProof(scope[0], scope[2], scope[1], record['subject'], age)


@_optional
def validate_schedule_proof_locked(config, registry_conn, *, health_conn=None) -> OwnerProof | None:
    """Schedule only. Call first in a fresh, explicit registry transaction under the config lock.

    A channel reader can use BEGIN; a mutation retains its write transaction.
    Do not carry the result outside the releasing transaction. While the witness
    is a Health enrollment, its private writer transaction must still be held.
    No network, new transactions, migration or value-row access.
    """
    if device_channel_release.SHIPS_V1:
        from sqlalchemy.exc import DBAPIError
        from storage import device_link_read_proof as links
        try:
            raw = (registry_conn if isinstance(registry_conn, sqlite3.Connection)
                   else registry_conn.connection.driver_connection)
            if not raw.in_transaction:
                return None  # SQLAlchemy's logical autobegin alone does not pin SQLite.
            scope = _scope(V2Config.load(), health=False)
            record = _slot()
            if not scope or scope != _scope(config, health=False) or scope != record.get('scope') or not _well_formed(record):
                return None
            cutoff = links.witness_idle_cutoff(registry_conn, record)
            if cutoff is None or _slot() != record:
                return None
            age = _age(record)
            return None if age is None else ScheduleOwnerProof(scope[0], scope[2], scope[1], record['subject'], age,
                record['witness_subject'], *record['witness'], cutoff, record['verified'], record['pid'], record['generation'])
        except (DBAPIError, MobileError):
            return None  # A failed evidence read is a proof miss; caller owns rollback.
    if health_conn is None or not health_conn.in_transaction:
        return None
    scope = _scope(V2Config.load(), health=True)  # The predecessor's witness is Health.
    if not scope or scope != _scope(config, health=True):
        return None
    return _validated_locked(_slot(), scope, registry_conn, health_conn)


_flight_lock = threading.Lock()
_flight: Future | None = None


def refresh_service_proof(store=None, *, periodic=False) -> bool:
    """Controller only. An eligibility sweep and overlapping misses share its one GET."""
    from core.handlers.mobile_health import current_identity

    if device_channel_release.SHIPS_V1:
        from storage.device_link_read_proof import coordinated_refresh
        # A Health sweep re-resolves in each registry snapshot. A link-only
        # refresh (including the proof IPC) must never open private storage.
        if store is not None:
            from storage.device_cutover import open_paired_source
            return coordinated_refresh(None, periodic=periodic, open_source=open_paired_source)
        return coordinated_refresh(None, periodic=periodic)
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
        if not scheduled and local_result(_ready_hint):
            ready = True  # Hint only. Admission must use validate_schedule_proof_locked.
        elif not scheduled and not mobile_store_path().is_file():
            ready = False
        else:
            store = store or MobileStore(existing_only=True)
            if store.active_device():
                current_identity(store, service_sweep=True)
            ready = bool(local_result(_ready_hint)) if not scheduled else _age(_slot()) is not None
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


def _ready_hint(store, proof):
    with store.transaction(read_only=True) as db:
        proof.check_private(db)
    return True  # Hint only; schedule release revalidates inside the caller’s write transaction.


def prepare_schedule_proof() -> bool | None:
    """Outside all locks, only after local schedule/caller/link preflight. Not authority.

    True proceeds to locked validation; None means no witness, False a failed refresh.
    """
    if device_channel_release.SHIPS_V1:
        from storage import device_link_read_proof as links
        # An inconclusive try-read can neither refuse the request nor justify a refresh.
        if links.ready() is not False:
            return True
        witness = links.has_witness()
        if witness is None:
            return True
        if not witness:
            from vibe.health_refusal_log import log_device_cause
            log_device_cause('schedule_proof', 'no_witness')
            return None
    elif local_result(_ready_hint):
        return True
    if current_process_owns_service_instance():
        return refresh_service_proof()
    from vibe.internal_client import prepare_schedule_proof_sync
    return prepare_schedule_proof_sync()
