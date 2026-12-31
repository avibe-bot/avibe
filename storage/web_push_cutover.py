"""Fence anonymous push grants at the same config/SQLite publication as binding.

Only the serving UI knows its proxy environment. Other publishers leave the
previous grant set intact and invalidate its receipt. Senders never derive a
policy from their own environment or acquire the config lock under SQLite.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import logging
import os
import sqlite3
import stat
import threading
import time

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from config import paths
from config.v2_config import V2Config, config_recovery_refusal
from vibe.system_secrets import remote_config_lock, require_remote_access, resolve_remote_access
from storage.db import _is_sqlite_busy, get_cached_sqlite_engine, try_admitted_sqlite_writer
from storage.models import state_meta, web_push_subscriptions as push
from storage.web_push_service import RETIRED_LOCAL, _utc_now_iso, get_deliverable_by_endpoint
from vibe import declared_proxy
from vibe.network_position import BindingState, binding_state, position_snapshot

_RECEIPT = 'web_push.local_binding.v1'
_listener_pid = None
_POLICY_CHECK_INTERVAL = 1.0
_UNREADABLE = object()


def _is_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


@contextmanager
def listener_publications():
    """Enter after acquiring listening sockets, leave before a replacement. Not inherited by a child."""
    global _listener_pid
    previous, _listener_pid = _listener_pid, os.getpid()
    try:
        yield
    finally:
        _listener_pid = previous


def _digest(values):
    return hashlib.sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()


def _generation(config):
    cloud = require_remote_access(config)
    return _digest([cloud.backend_url, cloud.instance_id, cloud.instance_secret])


def _damaged(config):
    return resolve_remote_access(config)[1].state == 'needs_reentry'


def _generation_before(previous, record):
    """The generation that is replaced. A binding that lost its credentials cannot say it, but every publication
    leaves its receipt pending until a listener attests it: a settled one is that of the last binding here."""
    if not _damaged(previous):
        return _generation(previous)
    return record.get('generation') if isinstance(record, dict) and 'pending' not in record else None


def _stamp(config):
    # Only file evidence, never an environment variable. A changed declaration
    # pauses delivery even if an OS writer bypassed publishing(). A change in
    # spelling/order is harmless: normalization is shared with the listener.
    cloud = config.remote_access.vibe_cloud
    origins = sorted({origin for value in declared_proxy.origin_entries(config, '')
                      if (origin := declared_proxy.normalize_origin(value))})
    return _digest([_generation(config), cloud.enabled, cloud.public_url, origins])


def _raw(conn):
    return conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == _RECEIPT)).scalar_one_or_none()


def _put(conn, record):
    row = insert(state_meta).values(key=_RECEIPT, value_json=json.dumps(record, sort_keys=True), updated_at=_utc_now_iso())
    conn.execute(row.on_conflict_do_update(index_elements=['key'], set_={
        'value_json': row.excluded.value_json, 'updated_at': row.excluded.updated_at,
    }))


@dataclass(frozen=True)
class _Evidence:
    stamp: str | None
    generation: str
    origins: frozenset[str]
    peers: tuple


def _evidence(record):
    if record is None:
        return None
    if _is_digest(record):
        # Original receipt: retirement already ran. Preserve subsequently
        # repaired host grants but require the first listener attestation.
        return _Evidence(None, record, frozenset(), ())
    if not isinstance(record, dict) or record.get('version') != 2:
        raise ValueError('invalid anonymous push receipt')
    stamp, generation = record.get('stamp'), record.get('generation')
    origins, peers = record.get('origins'), record.get('peers')
    if (not _is_digest(stamp) or not _is_digest(generation) or not isinstance(origins, list)
            or not isinstance(peers, list) or bool(origins) != bool(peers)
            or any(not isinstance(s, str) or declared_proxy.normalize_origin(s) != s for s in origins)
            or any(not isinstance(s, str) for s in peers)):
        raise ValueError('invalid anonymous push receipt')
    return _Evidence(stamp, generation, frozenset(origins), tuple(ipaddress.ip_network(s) for s in peers))


def _prior(record):
    if isinstance(record, dict) and record.get('version') == 2 and 'pending' in record:
        return record['pending']
    return record


def _record(raw):
    """A malformed existing row is not evidence of a fresh install."""
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        if isinstance(value, dict) and 'pending' in value:
            if (value.get('version') != 2 or set(value) != {'version', 'pending', 'carry_to'}
                    or (value['carry_to'] is not None and not _is_digest(value['carry_to']))):
                return _UNREADABLE
            _evidence(value['pending'])
        elif value is None or _evidence(value) is None:
            return _UNREADABLE
        return value
    except (ValueError, TypeError, RecursionError):
        return _UNREADABLE


def _target(config, policy):
    return {'version': 2, 'stamp': _stamp(config), 'generation': _generation(config),
            'origins': list(policy.origins), 'peers': [str(net) for net in policy.networks]}


def _attest(conn, config, policy, *, first=False, predecessor=None):
    target = _target(config, policy)
    generation = target['generation']
    record = _record(_raw(conn))
    if record == target and not first:
        return
    # A verified listener can recover missing history only by withdrawing the
    # mixed grants. Retirement and the replacement receipt commit together.
    unreadable = record is _UNREADABLE
    before = None if unreadable else _evidence(_prior(record))
    carry = (before is not None and not first and (
        before.generation == generation or (predecessor is not None and before.generation == _generation_before(predecessor, record))
        or (isinstance(record, dict) and record.get('carry_to') == generation)))
    # Neither adding a declaration nor repeating an attestation enables rows.
    # A narrow/withdrawn policy cannot distinguish the remaining browsers.
    withdrawn = before is not None and (not before.origins.issubset(policy.origins) or any(
        not any(old.version == new.version and old.subnet_of(new) for new in policy.networks) for old in before.peers))
    if unreadable or withdrawn or (not policy.origins and not carry):
        conn.execute(push.update().where(push.c.user_key == 'local',
            (push.c.enabled == 1) | push.c.provider_invalidated_at.is_not(None)).values(
                user_key=RETIRED_LOCAL, enabled=0, provider_invalidated_at=None, updated_at=_utc_now_iso()))
    _put(conn, target)


@contextmanager
def publishing(previous, current):
    """Caller holds config lock. Roll back the decision if file replacement fails."""
    old_bound = binding_state(previous) is BindingState.BOUND
    if old_bound and current.remote_access.vibe_cloud == previous.remote_access.vibe_cloud and (
            current.ui.trusted_public_origins == previous.ui.trusted_public_origins):
        yield
        return
    if binding_state(current) is not BindingState.BOUND or (
            old_bound and not _damaged(previous) and _stamp(previous) == _stamp(current)):
        yield
        return
    listener = _listener_pid == os.getpid()
    policy = declared_proxy.listener_policy(current) if listener else None
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        if policy is not None:
            _attest(conn, current, policy, first=not old_bound, predecessor=previous if old_bound else None)
        else:
            record = _record(_raw(conn))
            if record is not _UNREADABLE:
                before = _evidence(_prior(record))
                old = _generation_before(previous, record) if old_bound else None
                carry = old is not None and before is not None and (before.generation == old
                    or (isinstance(record, dict) and record.get('carry_to') == old))
                _put(conn, {'version': 2, 'pending': _prior(record) if old_bound else None,
                            'carry_to': _generation(current) if carry else None})
        yield


def _pending_path():
    # The Controller sends from another process. An old receipt can match the
    # file even though this listener has a narrower environment. Fence it even
    # across a crash, without a SQLite write while the migrator owns the DB.
    return paths.get_state_dir() / 'web-push-policy.pending'


def attestation_pending() -> bool:
    try:
        _pending_path().lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def _mark_pending():
    path = _pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Exclusive creation also rejects links on platforms without O_NOFOLLOW.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise
    else:
        os.close(fd)


def reconcile_startup(config, *, current_only=False) -> bool:
    """True only after verifying the current receipt, committing, or proving unbound."""
    if _listener_pid != os.getpid():
        return False
    state = binding_state(config)
    if state is not BindingState.BOUND:
        return state is BindingState.UNBOUND
    if resolve_remote_access(config)[1].error:
        return False
    if current_only:
        from storage.importer import probe_current_sqlite_state

        # Never follow this proof with ensure: a second probe can miss and
        # enter unbounded repair, or take the service's upgrade for itself.
        if not probe_current_sqlite_state(
            paths.get_sqlite_state_path(), pending_instance=config.remote_access.vibe_cloud.instance_id,
        ):
            return False
    else:
        from storage.importer import ensure_sqlite_state

        ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    policy = declared_proxy.listener_policy(config)
    if policy is not None:
        # Steady-state ticks need only a read. Do not take either writer lock
        # unless something changed. This path never grants or modifies authority.
        with engine.connect() as conn:
            raw = _raw(conn)
            if raw == json.dumps(_target(config, policy), sort_keys=True):
                return True
    elif current_only:
        return False
    with remote_config_lock(nonblocking=current_only):
        current = V2Config.load()
        if binding_state(current) is not BindingState.BOUND or resolve_remote_access(current)[1].error:
            return False
        policy = declared_proxy.listener_policy(current)
        if policy is None:
            return False
        # A writer can still arrive after the probe. The isolated zero-timeout
        # writer does not modify busy_timeout on pooled connections.
        with try_admitted_sqlite_writer() if current_only else engine.begin() as conn:
            if not current_only:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            _attest(conn, current, policy)
    return True


@contextmanager
def serving_listener():
    """Scope one checker to the UI's listening sockets, including a first run with no config."""
    from storage.migrations import ServiceUpdatePending
    from vibe import runtime

    stop = threading.Event()
    pending = attestation_pending()

    def check(*, initial=False):
        nonlocal pending
        try:
            if runtime.database_migration_in_progress():
                return False
            config, state = position_snapshot()
            owner = None
            if state is BindingState.BOUND:
                # The service rewrites its phase in place. No resolved PID can
                # mean a held but truncated record, not a free home. Conversely
                # a reserved PID alone is not proof of a running service.
                # Even an unreadable reservation must defer the listener.
                owner = runtime.service_occupant_pid()
                available, holder = runtime.service_instance_lock_available()
                if owner is None:
                    if not available:
                        return False
                elif holder != owner or not runtime.service_instance_running(owner):
                    return False
            if state is BindingState.BOUND and (initial or pending or owner is not None):
                if not reconcile_startup(config, current_only=True):
                    return False
            elif not reconcile_startup(config):
                return not pending
        except (ServiceUpdatePending, TimeoutError):
            return False
        except (SQLAlchemyError, sqlite3.Error) as exc:
            if not _is_sqlite_busy(exc):
                raise
            return False
        if pending:
            _pending_path().unlink(missing_ok=True)
            pending = False
        return True

    def poll():
        deadline = time.monotonic() + _POLICY_CHECK_INTERVAL
        failing = False
        while not stop.wait(max(0., deadline - time.monotonic())):
            deadline = time.monotonic() + _POLICY_CHECK_INTERVAL
            try:
                check()
                failing = False
            except Exception:
                # A temporary read/lock/import failure must not silently kill the
                # only process that can release the pause. Log once per outage.
                if not failing:
                    logging.getLogger(__name__).warning('Could not reconcile anonymous push policy', exc_info=True)
                failing = True

    with listener_publications():
        if not check(initial=True):
            _mark_pending()
            pending = True
            logging.getLogger(__name__).info(
                'Deferring anonymous push policy reconciliation until database migration completes'
            )
        worker = threading.Thread(target=poll, name='ui-push-policy', daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()


def receipt_current(conn, config):
    if config_recovery_refusal(config, 'ui', 'remote_access') or resolve_remote_access(config)[1].error:
        return False
    record = _record(_raw(conn))
    return (isinstance(record, dict) and 'pending' not in record and record['stamp'] == _stamp(config)
            and record['generation'] == _generation(config))


def may_dispatch(engine, subscription):
    """Last check on the current grant, not a stale queue snapshot. No lock over I/O."""
    if subscription['user_key'] != 'local':
        return subscription['user_key'] != RETIRED_LOCAL
    if attestation_pending():
        return False
    try:
        initial, state = position_snapshot()
        if state is BindingState.BOUND and resolve_remote_access(initial)[1].error:
            return False
        with engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            current = get_deliverable_by_endpoint(conn, endpoint=subscription['endpoint'], user_key='local')
            if not current or any(current[k] != subscription[k] for k in ('id', 'auth', 'p256dh')):
                return False
            config, state = position_snapshot()
            return state is BindingState.UNBOUND or (state is BindingState.BOUND and receipt_current(conn, config))
    except (OSError, SQLAlchemyError):
        return False
