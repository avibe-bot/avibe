"""Service-issued, read-only proof. The registry writer lock serializes the single slot.

A sweep reserves its slot before network I/O. Contrary evidence removes that
reservation too: a late success cannot resurrect an invalidated observation.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from functools import wraps
import json
import os
import secrets
import sqlite3
import stat
import sys

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config, config_file_lock
from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore, mobile_store_path
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.connection_settings import suspend_elapsed
from vibe.device_metadata import binding_key
from vibe.runtime import process_start_token, service_lock_held_by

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
def _registry():
    # Both registry checks are primary-key reads. Do not initialize/migrate the
    # main database or load its ORM in a fresh CLI process just to check them.
    uri = paths.get_sqlite_state_path().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        yield conn  # no registry writes; close releases the reservation


def _optional(fn):
    """Failure of an optimization must not skip the ordinary live operation."""
    @wraps(fn)
    def attempt(*args):
        try:
            return fn(*args)
        except (OSError, ValueError, sqlite3.DatabaseError):
            return None
    return attempt


def invalidate_device_locked(mid):
    """At full disconnect/owner-check intent, even if the worker later expires."""
    if _slot().get('device') == mid:
        write_atomic(_path(), '{}')


def observe(subject):
    """Before returning live Health evidence, durably veto any conflicting slot."""
    if not _slot():
        return
    with _registry():
        record = _slot()
        if record and (not subject or record.get('subject') != subject):
            write_atomic(_path(), '{}')


def _scope(cfg):
    cloud = cfg.remote_access.vibe_cloud
    if reset_in_progress() or cloud.instance_kind != 'personal' or cloud.runtime_credentials() is None:
        return None
    return [cloud.instance_id, pairing_epoch(cfg), binding_key(cloud.instance_id, cloud.session_secret)]


def _pending(conn, mid):
    return conn.execute(
        'SELECT 1 FROM device_health_links WHERE mobile_id=? AND cleanup_pending=1 '
        'UNION ALL SELECT 1 FROM device_health_owner_checks WHERE mobile_id=? LIMIT 1', (mid, mid),
    ).fetchone() is not None


def _generation(pid):
    if type(pid) is not int or pid <= 0 or not (sys.platform.startswith('linux') or sys.platform in ('darwin', 'win32')):
        return None
    return process_start_token(pid) if service_lock_held_by(pid) else None


def _fresh(record):
    started = record.get('verified')
    if type(started) not in (int, float) or not record.get('generation'):
        return False
    try:
        return (_generation(record.get('pid')) == record['generation'] and 0 <= suspend_elapsed() - started < MAX_AGE)
    except (OSError, OverflowError, ValueError, AttributeError):
        return False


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
            dev = store.active_device(db)
            if (not dev or dev['id'] != observed['id'] or not dev['owner_subject'] or dev['instance_id'] != scope[0]
                    or _pending(reg, dev['id'])):
                return None
            record = dict(scope=scope, device=dev['id'], subject=dev['owner_subject'], pid=pid, generation=generation)
            old = _slot()
            if all(old.get(k) == v for k, v in record.items()):
                record['verified'] = old.get('verified')
            record['attempt'] = secrets.token_hex(16)
            write_atomic(_path(), json.dumps(record))
            return record, suspend_elapsed()


def _admitted(record, store, db, reg):
    dev = store.active_device(db)
    return (dev and dev['id'] == record.get('device') and dev['instance_id'] == record['scope'][0]
            and dev['owner_subject'] and dev['owner_subject'] == record.get('subject')
            and not _pending(reg, dev['id']) and store.read_owner_settled(db, dev['owner_subject']))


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
            if _slot() != record or not _admitted(record, store, db, reg):
                return
            verified = {**record, 'verified': started}
            if _fresh(verified):
                write_atomic(_path(), json.dumps(verified))


@_optional
def local_result(operation):
    """A miss is not a denial. Do not open private SQLite for a missing/stale preflight."""
    hint = _slot()
    if not _fresh(hint):
        return None
    with config_file_lock():
        scope = _scope(V2Config.load())
        if not scope or scope != hint.get('scope'):
            return None
        with _registry() as reg:
            record = _slot()
            if record.get('scope') != scope or not _fresh(record) or not isinstance(record.get('device'), str):
                return None
            if _pending(reg, record['device']):
                return None
            try:
                store = MobileStore(existing_only=True)
            except MobileError:
                return None  # A surviving hint cannot replace the live status preflight.
            store.cleanup()
            with store.transaction() as db:
                if not _admitted(record, store, db, reg) or reset_in_progress() or not _fresh(record):
                    return None
                return operation(store, db)
