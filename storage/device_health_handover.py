"""Resolve a published pairing's conditional order. Never run on the pairing or read path."""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import logging
import sqlite3

from config.v2_config import V2Config
from core.handlers.mobile_health import live_owner
from storage import device_channel_registry as links, device_health_source as sources
from storage import device_pool_erase as pool, device_registry, mobile_read_proof as proof
from storage.db import get_cached_sqlite_engine, try_admitted_sqlite_writer
from storage.device_cutover import open_paired_source
from storage.device_detach import Detachment
from storage.device_private_namespace import TABLES
from vibe.binding_admission import reset_in_progress
from vibe.system_secrets import try_remote_config_lock

# Acknowledgement is independent of the settings file. A newer pairing cannot
# be acknowledged by a delayed worker from an older publication.
logger = logging.getLogger(__name__)
RETAINED = 'device.health.handover-retained.v1'
SETTLED = 'device.storage.handover.v1'
DETACHING = 'device.health.handover.v1'  # consumed with the pool fence


def _subject(value):
    return isinstance(value, str) and value and value.strip() == value


def _pool_owner(db):
    """Each enrollment must independently name the same account. No email fallback.

    Sealed channel enrollments deliberately have a NULL owner_subject. Only
    the checked, applied proposal for that exact phone and instance attributes it.
    """
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    accounts = set()
    applied = {}
    if 'channel_health_proposals' in tables:
        for raw, in db.execute('SELECT identity FROM channel_health_proposals WHERE applied=1'):
            grant = sources.published_grant(dict(grant=json.loads(raw), replay=None))
            proposal, _ = sources.data.checked_proposal(db, grant)
            if proposal['applied'] != 1 or not _subject(grant.owner):
                return None
            applied[sources.data.private_key(grant), grant.mobile] = grant.owner
            # A pairing may arrive before Health has partitioned an older enrollment.
            applied[grant.instance, grant.mobile] = grant.owner
            accounts.add(grant.owner)
    for instance, mobile, subject in db.execute('SELECT instance_id,id,owner_subject FROM devices'):
        if subject is None:
            subject = applied.get((instance, mobile))
        if not _subject(subject):
            return None
        accounts.add(subject)
    for table in ('history_owner', 'requests', 'pairings'):
        if TABLES[table] in tables:
            for subject, in db.execute(f'SELECT DISTINCT owner_subject FROM {table}'):
                if not _subject(subject):
                    return None
                accounts.add(subject)
    if len(accounts) > 1:
        return None
    # Unattributed orphan days cannot be destroyed with an otherwise known pool.
    if db.execute('SELECT 1 FROM health_days h LEFT JOIN devices d ON d.id=h.device_id '
                  'WHERE d.id IS NULL LIMIT 1').fetchone():
        return None
    return accounts.pop() if accounts else ''


def _successor_work(reg, binding):
    # Reset owns the whole pool, including schedules. Do not take the new
    # installation's rows even if it has not submitted a single day yet.
    return reg.exec_driver_sql('SELECT 1 FROM device_channel_links WHERE binding=? '
                               'UNION ALL SELECT 1 FROM device_channel_codes WHERE binding=? '
                               'UNION ALL SELECT 1 FROM device_schedule_links WHERE registry_binding=? '
                               'UNION ALL SELECT 1 FROM device_health_links WHERE binding=? LIMIT 1',
                               (binding,) * 4).first() is not None


def _candidate(reg, binding, publication):
    if (pool._get(reg, SETTLED) == publication or pool._get(reg, pool.INTENT) is not None
            or pool._get(reg, pool.CLEANUP_ONLY) is not None or pool._get(reg, pool.RESTAGE_KEY) is not None
            or device_registry.binding_retired(reg, binding)):
        return None
    return open_paired_source(reg)


def _version(db):
    return db.execute('PRAGMA data_version').fetchone()[0]


def _retain(reg, publication):
    if pool._get(reg, RETAINED) != publication:
        pool._set(reg, RETAINED, publication)
        logger.info('Health handover: mixed or unattributed pool retained')


def _resume():
    with get_cached_sqlite_engine().connect() as reg:
        reg.exec_driver_sql('BEGIN')
        token = pool._get(reg, DETACHING)
        if token is None:
            return False
        item = Detachment.from_record(pool._get(reg, pool.INTENT))
    # The decision and the exact directory receipt committed together. Even
    # after a crash on the far side of rename, never capture the live name again.
    if token != item.token:
        raise pool.DetachUnavailable('Device handover receipt changed')
    with pool.exclude_move():
        pool.fence(item, reset='handover:' + token)
    return True


def reconcile() -> None:
    """A failed check leaves the order outstanding. Physical removal uses pool.cleanup."""
    if reset_in_progress() or _resume():
        return
    cfg = V2Config.load()
    cloud = cfg.remote_access.vibe_cloud
    if not cloud._health_handover:
        return
    prior, epoch, publication = cloud._health_handover.split(':')
    if prior == 'foreign' or not sources.valid_digest(publication):
        return
    with get_cached_sqlite_engine().connect() as reg:
        if pool._get(reg, SETTLED) == publication:
            return
    scope = proof._scope(cfg, health=False)
    if not scope or scope[1] != epoch:
        return
    with ExitStack() as stack:
        _decide(cfg, scope, publication, stack)
    _resume()


def _decide(cfg, scope, publication, stack):
    binding = scope[2]
    with get_cached_sqlite_engine().connect() as reg:
        reg.exec_driver_sql('BEGIN')
        source = _candidate(reg, binding, publication)
        if source is None:
            return
        keep = _successor_work(reg, binding)
        if keep and pool._get(reg, RETAINED) == publication:
            return
        store = None if keep else source.existing_store()
    if keep:
        with try_admitted_sqlite_writer() as writer:
            _retain(writer, publication)
        return
    previous = subject = None
    if store is not None:
        db = stack.enter_context(closing(store.open_reader(0)))
        db.row_factory = sqlite3.Row
        version = _version(db)
        previous = _pool_owner(db)
        if previous is None:
            with try_admitted_sqlite_writer() as reg:
                _retain(reg, publication)
            return
        # Keep only the handle, not its read transaction, over the GET. A
        # commit from any other connection invalidates this scan. No scan of
        # historical days under the registry writer or the configuration lock.
        db.rollback()
    if previous:
        # No network call under a lock. A newer observation during this GET
        # must not let a delayed answer authorize a destructive operation.
        with try_admitted_sqlite_writer() as reg:
            ticket = links.reserve_observation(reg, binding, scope[0])
        started = proof.suspend_elapsed()
        subject = live_owner(cfg).get('owner_subject')
        if not _subject(subject):
            return
    with try_remote_config_lock(), pool.exclude_move():
        current = V2Config.load()
        if (current.remote_access.vibe_cloud._health_handover != cfg.remote_access.vibe_cloud._health_handover
                or proof._scope(current, health=False) != scope):
            return
        with try_admitted_sqlite_writer() as reg:
            if _candidate(reg, binding, publication) != source:
                return
            if _successor_work(reg, binding):
                _retain(reg, publication)
                return
            if store is not None and _version(db) != version:
                return
            if previous:
                issued = reg.exec_driver_sql('SELECT issued FROM device_channel_observations '
                                             'WHERE binding=? AND instance_id=?', (binding, scope[0])).scalar()
                if issued != ticket or not 0 <= proof.suspend_elapsed() - started < 180:
                    return
            if previous and previous != subject:
                item = pool.begin(reg, reset=True)
                pool._set(reg, DETACHING, item.token)
            pool._set(reg, SETTLED, publication)
