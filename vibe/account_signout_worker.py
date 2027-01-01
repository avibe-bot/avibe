"""Leased account sign-out outbox. No network under a DB lock or in the sign-out handler."""

from __future__ import annotations

import asyncio
import logging
import time
from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from storage.db import get_cached_sqlite_engine
from storage.device_account_signout import RECEIPT_TTL, refusal_key
from storage.models import (remote_account_refs as refs, remote_account_revocations as jobs,
                            remote_account_pairings as pairings, remote_signout_items as items,
                            remote_signout_receipt_roles as receipt_roles,
                            remote_signout_receipts as receipts)
from vibe.account_session_revoke import credential_scope, dispatch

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


def _outside(key, current, generation):
    above = key > current
    if key is pairings.c.epoch and generation:
        above &= key != refusal_key(current, generation)
    return key < current, above


def _blocked_until(conn, epoch, generation):
    """None means refused. An issuer rate limit still applies to the whole pairing."""
    gate = conn.execute(select(pairings.c.blocked_until, pairings.c.refused).where(pairings.c.epoch == epoch)).first()
    refused = (conn.scalar(select(pairings.c.refused).where(pairings.c.epoch == refusal_key(epoch, generation)))
               if generation else gate and gate.refused)
    if refused:
        return None
    return gate.blocked_until if gate else 0


def _retire_old_pairings(conn, epoch, generation, now):
    # Range searches avoid scanning the live pairing's entire enrollment/fence history on idle ticks.
    for table in (refs, jobs, pairings):
        key = next(iter(table.primary_key.columns))
        for outside in _outside(table.c.epoch, epoch, generation):
            page = select(key).where(outside).limit(32)
            if table is jobs:
                keys = conn.execute(page).scalars().all()
                if not keys:
                    continue
                _finish(conn, key.in_(keys), 'not_applicable', 'binding_changed', now)
                page = keys
            conn.execute(table.delete().where(key.in_(page)))


def _claim(config, now):
    from vibe.system_secrets import resolve_remote_access
    if config is not None and resolve_remote_access(config)[1].error:
        config = None
    epoch, generation = credential_scope(config)
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        _expire_page(conn, refs, refs.c.sid, refs.c.expires_at, now)
        expired_receipts = select(receipts.c.id).where(receipts.c.expires_at <= now).order_by(receipts.c.expires_at).limit(32)
        conn.execute(items.delete().where(items.c.receipt.in_(expired_receipts)))
        conn.execute(receipt_roles.delete().where(receipt_roles.c.receipt.in_(expired_receipts)))
        conn.execute(receipts.delete().where(receipts.c.id.in_(expired_receipts)))
        _expire_page(conn, jobs, jobs.c.digest, jobs.c.forget_at, now)
        if config is not None:
            _retire_old_pairings(conn, epoch or '', generation, now)
            from vibe.remote_access import device_binding
            cookie = device_binding(config)
            for retired in (refs.c.cookie_binding < cookie, refs.c.cookie_binding > cookie):
                conn.execute(refs.delete().where(refs.c.sid.in_(select(refs.c.sid).where(retired).limit(32))))
        if not epoch or not config.remote_access.vibe_cloud.runtime_credentials():
            return None  # A paused/missing config is not an attempt or rejection.
        until = _blocked_until(conn, epoch, generation)
        if until is None or until > now:
            return None
        row = conn.execute(select(jobs).where(jobs.c.epoch == epoch, jobs.c.next_at <= now)
                           .order_by(jobs.c.next_at).limit(1)).mappings().first()
        if row is None:
            return None
        attempt = row['attempts'] + 1
        conn.execute(jobs.update().where(jobs.c.digest == row['digest']).values(attempts=attempt, next_at=now + LEASE))
        return row['digest'], row['reference'], (row['epoch'], generation), attempt


def _pairing_gate(conn, epoch, *, until=0, refused=0):
    stmt = insert(pairings).values(epoch=epoch, blocked_until=until, refused=refused)
    conn.execute(stmt.on_conflict_do_update(index_elements=['epoch'], set_={
        'blocked_until': func.max(pairings.c.blocked_until, until), 'refused': func.max(pairings.c.refused, refused)}))


def _settle(digest, attempt, code, now, *, generation=None):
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
            _pairing_gate(conn, refusal_key(row.epoch, generation), refused=1)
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


def _proven_config(config):
    # This reader needs the published binding, not permission to rewrite the
    # whole config. Recovery in another section does not obscure remote_access.
    if config is None or config.remote_binding_unreadable:
        return None
    from vibe.system_secrets import resolve_remote_access
    if resolve_remote_access(config)[1].error:
        return None
    return config


def _load_proven_config(load_config):
    try:
        return _proven_config(load_config())
    except Exception:
        return None  # Bad/unreadable config cannot authorize retirement or block ordinary TTLs.


def _fresh_signout_config():
    from config import paths
    from config.v2_config import V2Config
    # Neither a warm stat revision nor the scheduling hint is authority to revoke.
    _, config = V2Config.load_if_changed(paths.get_config_path(), previous=None)
    return config


def run_once(load_config, hint=None):
    from vibe.system_secrets import remote_config_lock as config_file_lock, request_credentials
    from vibe.binding_admission import reset_in_progress
    # Retiring other epochs is destructive. Keep the config read and its DB
    # write on the same side of publication, never around the issuer request.
    with config_file_lock():
        if reset_in_progress():
            return False
        config = _load_proven_config(load_config)
        _drop_roles_left_behind()
        job = _claim(config, int(time.time()))
        if hint is not None:
            hint.align(config)
    if job is None:
        return False
    digest, reference, claimed, attempt = job
    # Snapshot credentials, never re-read them inside the send. The issuer revalidates current pairing.
    config = _load_proven_config(load_config)
    credentials = request_credentials(config.remote_access.vibe_cloud) if credential_scope(config) == claimed else None
    if not credentials or reset_in_progress():
        return False  # Nothing was sent. Let the next claimant recheck this binding.
    code = dispatch(credentials, reference)
    if code == 401:
        # Only this answer erases *all* pending work and enrollments. Let the lease
        # expire instead if a different proof now owns them, or custody is uncertain.
        with config_file_lock():
            if not reset_in_progress() and credential_scope(_load_proven_config(load_config)) == claimed:
                _settle(digest, attempt, code, int(time.time()), generation=claimed[1])
    else:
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


def _binding(config):
    from vibe.remote_access import device_binding
    from vibe.system_secrets import resolve_remote_access
    if config is not None and not resolve_remote_access(config)[1].error:
        epoch, generation = credential_scope(config)
        return epoch or '', device_binding(config), bool(config.remote_access.vibe_cloud.runtime_credentials()), generation
    return None


class _BindingHint:
    """Only scheduling identity is cached, never credentials or permission to retire a row."""
    def __init__(self):
        self.stamp = self.digest = self.binding = None
        self.verify_at = 0

    def current(self):
        from config import paths
        from config.v2_config import V2Config
        try:
            path = paths.get_config_path()
            stat = path.stat()
            stamp = (path, stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size)
            if stamp != self.stamp or monotonic() >= self.verify_at:
                # In-place restore can preserve every stat field. Hash the exact snapshot
                # at least once per fallback, parsing only if its contents changed. When no
                # binding is proven (e.g. custody was locked), re-evaluate even on identical bytes.
                digest, config = V2Config.load_if_changed(path, None if self.binding is None else self.digest)
                if config is not None:
                    self.binding = _binding(_proven_config(config))
                self.stamp, self.digest, self.verify_at = stamp, digest, monotonic() + _FALLBACK
            return self.binding
        except Exception:
            # Config I/O and projection failures affect binding work, not expiration.
            self.stamp = self.digest = self.binding = None
            self.verify_at = 0
            return None

    def align(self, config):
        actual = _binding(config)
        if self.binding != actual:
            # A publication raced the probe. Trust the claimant's observation for the
            # next drain tick, not an indefinite pairing of that observation with old bytes.
            self.binding, self.digest = actual, None


def _account_due(conn, hint):
    if any(conn.scalar(select(table.c.epoch).limit(1)) is not None for table in (refs, jobs, pairings)):
        binding = hint.current()
        if binding is not None:
            epoch, cookie, enabled, generation = binding
            for key, current in ((refs.c.epoch, epoch), (jobs.c.epoch, epoch), (pairings.c.epoch, epoch),
                                 (refs.c.cookie_binding, cookie)):
                if any(conn.scalar(select(key).where(outside).limit(1)) is not None
                       for outside in _outside(key, current, generation)):
                    return 0
            if epoch and enabled:
                until = _blocked_until(conn, epoch, generation)
                if until is not None:
                    due = conn.scalar(select(func.min(jobs.c.next_at)).where(jobs.c.epoch == epoch))
                    if due is not None:
                        return max(due, until)
    else:
        hint.verify_at = 0  # No ledger, no content verification timer.
    return float('inf')


def _account_delay(hint):
    from vibe.binding_admission import reset_in_progress

    if reset_in_progress():
        return _FALLBACK
    delay = _FALLBACK
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        if _roles_checked_to is not None:
            page = _role_page(conn)
            if any(parent is None for _, parent in page):
                return 0  # Re-read under the existing reset fence before deleting.
            _advance_roles(page)
            if _roles_checked_to is not None:
                delay = 0.25
        deadlines = [conn.scalar(select(func.min(date))) for date in (refs.c.expires_at, receipts.c.expires_at, jobs.c.forget_at)]
        if any(d is not None and d <= time.time() for d in deadlines):
            return 0  # An already-expired row needs no config probe.
        deadlines.append(_account_due(conn, hint))
    if hint.verify_at:
        delay = min(delay, max(0.001, hint.verify_at - monotonic()))  # Re-probe, not a write.
    return min(delay, max(0, min(d for d in deadlines if d is not None) - time.time()))


def _health_delay():
    from storage.models import device_health_owner_checks as checks
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        due = conn.scalar(select(func.min(checks.c.next_at)))
    return _FALLBACK if due is None else min(_FALLBACK, max(0, due - time.time()))


async def _poll(probe, operation, event, label):
    from vibe import runtime

    while True:
        if await asyncio.to_thread(runtime.database_migration_in_progress):
            await asyncio.sleep(1)
            continue
        # Clear BEFORE the scan: a commit racing the read must wake the next scan.
        event.clear()
        try:
            delay = await asyncio.to_thread(probe)
            if delay <= 0:
                await asyncio.to_thread(operation)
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
    from vibe import new_device_notices as notices
    global _waiters
    account_event, health_event, notice_event = asyncio.Event(), asyncio.Event(), asyncio.Event()
    _waiters = asyncio.get_running_loop(), (account_event, health_event)
    notices.attach(asyncio.get_running_loop(), notice_event)
    hint = _BindingHint()
    try:
        await asyncio.gather(_poll(lambda: _account_delay(hint), lambda: run_once(_fresh_signout_config, hint), account_event, 'Device account sign-out'),
                             _poll(_health_delay, lambda: health.run_once(load_config), health_event, 'Device Health owner proof'),
                             _poll(notices.delay, lambda: notices.run_once(lambda: _load_proven_config(_fresh_signout_config)), notice_event, 'New device notice'))
    finally:
        _waiters = None
        notices.detach()
