"""Leased account sign-out outbox. No network under a DB lock or in the sign-out handler."""

from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from storage.db import get_cached_sqlite_engine
from storage.device_account_signout import RECEIPT_TTL
from storage.models import (remote_account_refs as refs, remote_account_revocations as jobs,
                            remote_account_pairings as pairings, remote_signout_items as items,
                            remote_signout_receipt_roles as receipt_roles,
                            remote_signout_receipts as receipts)
from vibe.account_session_revoke import dispatch, pairing_epoch

MAX_AGE = 7 * 86400
MAX_TRIES = 32
LEASE = 60
logger = logging.getLogger(__name__)


def _finish(conn, predicate, status, reason, now):
    """Resolve attached items including shared refs; start receipt TTL on its last item."""
    from vibe.remote_access import OAUTH_HANDSHAKE_TTL_SECONDS
    selected = select(jobs.c.digest).where(predicate)
    affected = select(items.c.receipt).where(items.c.job.in_(selected))
    other = select(items.c.id).where(items.c.receipt == receipts.c.id, items.c.job.not_in(selected)).exists()
    conn.execute(receipts.update().where(receipts.c.id.in_(affected), ~other).values(expires_at=now + RECEIPT_TTL))
    if status != 'unconfirmed':
        # A sibling still has a local cookie, not another use for this raw ref.
        conn.execute(refs.update().where(refs.c.digest.in_(selected)).values(reference=None, status=status, reason=reason))
    conn.execute(items.update().where(items.c.job.in_(selected)).values(job=None, status=status, reason=reason))
    # Never erase the digest while pending/refused: the upstream login may still exist.
    forget = now + OAUTH_HANDSHAKE_TTL_SECONDS if status == 'accepted' else None
    conn.execute(jobs.update().where(predicate).values(reference=None, next_at=None, status=status, reason=reason,
                                                       forget_at=forget))


def _expire_page(conn, table, pk, date, now):
    page = select(pk).where(date <= now).order_by(date).limit(32)
    conn.execute(table.delete().where(pk.in_(page)))


def _retire_old_pairings(conn, epoch, now):
    # Range searches avoid scanning the live pairing's entire enrollment/fence history on idle ticks.
    for table in (refs, jobs, pairings):
        key = next(iter(table.primary_key.columns))
        for outside in (table.c.epoch < epoch, table.c.epoch > epoch):
            page = select(key).where(outside).limit(32)
            if table is jobs:
                keys = conn.execute(page).scalars().all()
                if not keys:
                    continue
                _finish(conn, key.in_(keys), 'not_applicable', 'binding_changed', now)
                page = keys
            conn.execute(table.delete().where(key.in_(page)))


def _claim(config, now):
    epoch = pairing_epoch(config)
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        _expire_page(conn, refs, refs.c.sid, refs.c.expires_at, now)
        expired_receipts = select(receipts.c.id).where(receipts.c.expires_at <= now).order_by(receipts.c.expires_at).limit(32)
        conn.execute(items.delete().where(items.c.receipt.in_(expired_receipts)))
        conn.execute(receipt_roles.delete().where(receipt_roles.c.receipt.in_(expired_receipts)))
        conn.execute(receipts.delete().where(receipts.c.id.in_(expired_receipts)))
        _expire_page(conn, jobs, jobs.c.digest, jobs.c.forget_at, now)
        if config is not None:
            _retire_old_pairings(conn, epoch or '', now)
            from vibe.remote_access import device_binding
            cookie = device_binding(config)
            for retired in (refs.c.cookie_binding < cookie, refs.c.cookie_binding > cookie):
                conn.execute(refs.delete().where(refs.c.sid.in_(select(refs.c.sid).where(retired).limit(32))))
        if not epoch or not config.remote_access.vibe_cloud.runtime_credentials():
            return None  # A paused/missing config is not an attempt or rejection.
        limit = conn.execute(select(pairings.c.blocked_until, pairings.c.refused).where(pairings.c.epoch == epoch)).first()
        if limit and (limit.refused or limit.blocked_until > now):
            return None
        row = conn.execute(select(jobs).where(jobs.c.epoch == epoch, jobs.c.next_at <= now)
                           .order_by(jobs.c.next_at).limit(1)).mappings().first()
        if row is None:
            return None
        attempt = row['attempts'] + 1
        conn.execute(jobs.update().where(jobs.c.digest == row['digest']).values(attempts=attempt, next_at=now + LEASE))
        return row['digest'], row['reference'], row['epoch'], attempt


def _pairing_gate(conn, epoch, *, until=0, refused=0):
    stmt = insert(pairings).values(epoch=epoch, blocked_until=until, refused=refused)
    conn.execute(stmt.on_conflict_do_update(index_elements=['epoch'], set_={
        'blocked_until': func.max(pairings.c.blocked_until, until), 'refused': func.max(pairings.c.refused, refused)}))


def _settle(digest, attempt, code, now):
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        row = conn.execute(select(jobs.c.created_at, jobs.c.epoch, jobs.c.answers).where(
            jobs.c.digest == digest, jobs.c.attempts == attempt, jobs.c.next_at.is_not(None))).first()
        if row is None:  # A stale worker cannot overwrite the next lease's answer.
            return
        target = jobs.c.digest == digest
        if code == 204:
            _finish(conn, target, 'accepted', None, now)
        elif code == 403:
            _finish(conn, target, 'not_applicable', 'not_eligible', now)
        elif code == 401:
            _pairing_gate(conn, row.epoch, refused=1)
            conn.execute(refs.update().where(refs.c.epoch == row.epoch, refs.c.reference.is_not(None))
                         .values(reference=None, status='refused', reason='credential'))
            _finish(conn, (jobs.c.epoch == row.epoch) & jobs.c.next_at.is_not(None), 'refused', 'credential', now)
        elif code is not None and 300 <= code < 500 and code != 429:
            _finish(conn, target, 'refused', 'protocol', now)
        else:
            delay = min(3600, 5 * 2 ** min(10, attempt - 1))
            if code == 429:
                _pairing_gate(conn, row.epoch, until=now + 600)
                delay = max(delay, 600)
            answers = row.answers + int(code is not None)
            if answers >= MAX_TRIES or now >= row.created_at + MAX_AGE:
                _finish(conn, target, 'unconfirmed', 'retry_exhausted', now)
            else:
                conn.execute(jobs.update().where(target).values(next_at=now + delay, answers=answers, reason='retrying'))
                conn.execute(items.update().where(items.c.job == digest).values(reason='retrying'))


_ROLE_PAGE = 32
_roles_checked_to = ''  # None once every role present at start has been looked at


def _role_page(conn):
    return conn.execute(select(receipt_roles.c.receipt, receipts.c.id).select_from(
        receipt_roles.outerjoin(receipts, receipts.c.id == receipt_roles.c.receipt))
        .where(receipt_roles.c.receipt > _roles_checked_to)
        .order_by(receipt_roles.c.receipt).limit(_ROLE_PAGE)).all()


def _advance_roles(page):
    global _roles_checked_to
    _roles_checked_to = page[-1].receipt if len(page) == _ROLE_PAGE else None


def _drop_roles_left_behind():
    """Remove roles whose receipt an earlier version deleted, a page of keys at a time.

    Only a binary that does not know the table can leave one, and it cannot run
    while this process does: one pass after start is enough, and then no tick
    reads the table for this again. Each step reads at most one page by key.
    """
    if _roles_checked_to is None:
        return
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        page = _role_page(conn)
        left = [key for key, parent in page if parent is None]
        if left:
            conn.execute(receipt_roles.delete().where(receipt_roles.c.receipt.in_(left)))
    _advance_roles(page)


def run_once(load_config):
    from config.v2_config import config_file_lock
    from vibe.binding_admission import reset_in_progress
    # Retiring other epochs is destructive. Keep the config read and its DB
    # write on the same side of publication, never around the issuer request.
    with config_file_lock():
        if reset_in_progress():
            return False
        config = load_config()
        _drop_roles_left_behind()
        job = _claim(config, int(time.time()))
    if job is None:
        return False
    digest, reference, epoch, attempt = job
    # Snapshot credentials, never re-read them inside the send. The issuer revalidates current pairing.
    config = load_config()
    credentials = config.remote_access.vibe_cloud.runtime_credentials() if pairing_epoch(config) == epoch else None
    if not credentials or reset_in_progress():
        return False  # Nothing was sent. Let the next claimant recheck this binding.
    code = dispatch(credentials, reference)
    _settle(digest, attempt, code, int(time.time()))
    return True


_FALLBACK = 30
_waiters = None


def notify_committed():
    """Process-local hint only. Other writers, restarts and lost hints use the durable scan."""
    waiters = _waiters
    if waiters is not None:
        loop, events = waiters
        for event in events:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # The UI loop shut down after the commit.
                return


def _account_delay():
    from vibe.binding_admission import reset_in_progress
    from vibe.network_position import position_snapshot
    from vibe.remote_access import device_binding

    if reset_in_progress():
        return _FALLBACK
    now = time.time()
    delay = _FALLBACK
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        if _roles_checked_to is not None:
            page = _role_page(conn)
            if any(parent is None for _, parent in page):
                return 0  # Re-read under the existing reset fence before deleting.
            _advance_roles(page)
            if _roles_checked_to is not None:
                delay = 0.25
        for date in (refs.c.expires_at, receipts.c.expires_at, jobs.c.forget_at):
            if conn.scalar(select(date).where(date <= now).limit(1)) is not None:
                return 0
        if not any(conn.scalar(select(table.c.epoch).limit(1)) is not None for table in (refs, jobs, pairings)):
            return delay
        # This stat-keyed config snapshot only schedules work. _claim and dispatch
        # still read authoritative config, under the original fences, before acting.
        config, _ = position_snapshot()
        if config is None:
            return delay
        epoch = pairing_epoch(config) or ''
        for key, current in ((refs.c.epoch, epoch), (jobs.c.epoch, epoch), (pairings.c.epoch, epoch),
                             (refs.c.cookie_binding, device_binding(config))):
            if any(conn.scalar(select(key).where(outside).limit(1)) is not None
                   for outside in (key < current, key > current)):
                return 0
        if epoch and config.remote_access.vibe_cloud.runtime_credentials():
            gate = conn.execute(select(pairings.c.blocked_until, pairings.c.refused).where(pairings.c.epoch == epoch)).first()
            if not (gate and gate.refused):
                due = conn.scalar(select(func.min(jobs.c.next_at)).where(jobs.c.epoch == epoch))
                if due is not None:
                    return min(delay, max(0, max(due, gate.blocked_until if gate else 0) - now))
    return delay


def _health_delay():
    from storage.models import device_health_owner_checks as checks
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        due = conn.scalar(select(func.min(checks.c.next_at)))
    return _FALLBACK if due is None else min(_FALLBACK, max(0, due - time.time()))


async def _poll(probe, operation, load_config, event, label):
    while True:
        # Clear BEFORE the scan: a commit racing the read must wake the next scan.
        event.clear()
        try:
            delay = await asyncio.to_thread(probe)
            if delay <= 0:
                await asyncio.to_thread(operation, load_config)
                delay = 0.25  # Drain another page/claim without waiting for a producer.
        except Exception:
            # Neither a transport exception nor a query parameter belongs in the service log.
            logger.warning('%s worker unavailable', label)
            delay = _FALLBACK
        try:
            await asyncio.wait_for(event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass


async def serve(load_config):
    from storage import device_health_owner_checks as health
    global _waiters
    account_event, health_event = asyncio.Event(), asyncio.Event()
    _waiters = asyncio.get_running_loop(), (account_event, health_event)
    try:
        await asyncio.gather(_poll(_account_delay, run_once, load_config, account_event, 'Device account sign-out'),
                             _poll(_health_delay, health.run_once, load_config, health_event, 'Device Health owner proof'))
    finally:
        _waiters = None
