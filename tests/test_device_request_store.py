"""Scope, scheduling and lease invariants in the actual private SQLite store."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from core.mobile_health_contract import MobileError
from storage import device_request_store as q
from storage.mobile_store import MobileStore


@pytest.fixture
def queue(tmp_path):
    store = MobileStore(tmp_path / 'private' / 'mobile.sqlite3')
    q.install(store)
    return store


PHONE = q.Target('epoch-a', 'phone-a', 'Phone A', 'instance', 'owner', 1)
OTHER = q.Target('epoch-b', 'phone-b', 'Phone B', 'instance', 'owner', 1)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
ARGS = {'title': 'Private label', 'fire_at': '2026-01-01T00:30:00.000Z', 'time_zone': 'UTC'}


def claim(db, target=PHONE, now=NOW, *, allow_create=True, rid=None):
    return q.claim(db, target, now, allowed=lambda _: True, exclude=[], allow_create=allow_create, request_id=rid)['requests']


def test_same_session_concurrent_retry_has_one_identity_and_continuation(queue):
    barrier = Barrier(2)

    def create():
        barrier.wait(5)
        with queue.transaction() as db:
            row, fresh = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
            return row['id'], row['callback_run'], fresh

    with ThreadPoolExecutor(2) as pool:
        a, b = (f.result(10) for f in [pool.submit(create), pool.submit(create)])
    assert a[:2] == b[:2] and a[2] != b[2]
    with queue.transaction() as db:
        assert q.create(db, PHONE, 'alarm.create', ARGS, 'different', NOW)[1]
        assert q.create(db, OTHER, 'alarm.create', ARGS, 'origin', NOW)[1]


@pytest.mark.parametrize('capability', ['alarm', 'reminder'])
def test_ensure_uses_item_evidence_even_after_request_collection(queue, capability):
    operation = capability + '.create'
    with queue.transaction() as db:
        original, _ = q.create(db, PHONE, operation, ARGS, 'origin', NOW)
        rid = original['id']
        claim(db, rid=rid)
        q.settle(db, q.lookup(db, PHONE.epoch, rid), receipt={'s':'scheduled'}, state='done', reason=None, now=NOW)
        db.execute("UPDATE channel_requests SET continuation='sent' WHERE id=?", (rid,))
        q.collect(db, db.execute('SELECT collect_at FROM channel_requests WHERE id=?', (rid,)).fetchone()[0])
        assert not db.execute('SELECT 1 FROM channel_requests WHERE id=?', (rid,)).fetchone()
        reused, fresh = q.create(db, PHONE, operation, ARGS, 'origin', NOW)
        assert not fresh and (reused['id'], reused['state']) == (rid, 'done')
        cancel, _ = q.cancel_item(db, PHONE, capability, rid, 'different', NOW)
        for expect, outcome in [('canceling', 'failed'), ('unknown', 'done')]:
            reused, fresh = q.create(db, PHONE, operation, ARGS, 'origin', NOW)
            assert not fresh and q.public(reused)['item_state'] == expect and reused['id'] == rid
            cancel, _ = q.cancel_item(db, PHONE, capability, rid, 'different', NOW)
            claim(db, rid=cancel['id'])
            q.settle(db, q.lookup(db, PHONE.epoch, cancel['id']), receipt={'s':outcome}, state=outcome, reason=None, now=NOW)
        new, fresh = q.create(db, PHONE, operation, ARGS, 'origin', NOW)
        assert fresh and new['id'] != rid


def test_sticky_os_evidence_after_fire_and_cancel_before_late_create(queue):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'first', NOW)
        rid = row['id']
        assert not claim(db, OTHER)
        first = claim(db)[0]
    late = NOW + 1801
    with queue.transaction() as db:
        assert claim(db, now=late)[0] == first
        assert q.create(db, PHONE, 'alarm.create', ARGS, 'first', late)[0]['id'] == rid
        removal, _ = q.cancel_item(db, PHONE, 'alarm', rid, 'second', late)
        assert q.lookup(db, PHONE.epoch, rid)['continuation'] == 'pending'
        assert not claim(db, rid=rid, now=late)
        cancel = claim(db, now=late, allow_create=False)[0]
        assert cancel['id'] == removal['id'] and cancel['item_id'] == rid
    # A delayed OS acceptance is evidence only; cancellation wins.
    with queue.transaction() as db:
        old = q.leased(db, PHONE, rid, first['lease_token'], late)
        assert q.settle(db, old, receipt={'s': 'scheduled'}, state='done', reason=None, now=late)['state'] == 'canceled'
        assert q.items(db, PHONE, 'alarm', late)[0]['state'] == 'canceling'
        after_cancel_deadline = late + 86410
        old = q.leased(db, PHONE, cancel['id'], cancel['lease_token'], after_cancel_deadline)
        q.settle(db, old, receipt={'s': 'cancelled'}, state='done', reason=None, now=after_cancel_deadline)
        assert not q.items(db, PHONE, 'alarm', after_cancel_deadline)
        old = q.lookup(db, PHONE.epoch, cancel['id'])
        assert q.settle(db, old, receipt={'s': 'cancelled'}, state='done', reason=None, now=after_cancel_deadline)['state'] == 'done'
        with pytest.raises(MobileError, match='receipt_conflict'):
            q.settle(db, old, receipt={'s': 'failed'}, state='failed', reason='internal', now=after_cancel_deadline)


@pytest.mark.parametrize('capability', ['alarm', 'reminder'])
@pytest.mark.parametrize('prior', ['set', 'unknown'])
@pytest.mark.parametrize('claimed', [False, True])
def test_expired_removal_preserves_item_for_bound_retry(queue, capability, prior, claimed):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, capability + '.create', ARGS, 'origin', NOW)
        attempt = claim(db)[0]
        if prior == 'set':
            q.settle(db, q.leased(db, PHONE, row['id'], attempt['lease_token'], NOW), receipt={'s':'scheduled'},
                     state='done', reason=None, now=NOW)
        # With a claimed but unsettled create, canceling the create leaves an unknown OS item.
        old, _ = q.cancel_item(db, PHONE, capability, row['id'], 'other', NOW)
        assert q.items(db, PHONE, capability, NOW)[0]['state'] == 'canceling'
        assert not claim(db, OTHER, rid=old['id'])
        if claimed:
            lease, = claim(db, rid=old['id'])
    deadline = NOW + 86400
    with queue.transaction() as db:
        if claimed:
            # A server claim alone proves neither admission nor nonadmission.
            assert q.items(db, PHONE, capability, deadline)[0]['state'] == 'canceling'
            held = q.leased(db, PHONE, old['id'], lease['lease_token'], deadline)
            q.settle(db, held, receipt={'s':'expired'}, state='expired', reason='expired', now=deadline)
        assert q.items(db, PHONE, capability, deadline)[0]['state'] == prior
        assert q.lookup(db, PHONE.epoch, old['id'])['state'] == 'expired'
        new, fresh = q.cancel_item(db, PHONE, capability, row['id'], 'third', deadline)
        assert fresh and new['generation'] == 2 and new['id'] != old['id']
        assert new['epoch'] == old['epoch'] and new['item_id'] == row['id']


def test_cached_schedule_paths_do_not_expire_health_work(queue):
    with queue.transaction() as db:
        refresh, _ = q.create(db, PHONE, 'health.refresh', {'metrics': ['steps']}, 'origin', NOW)
        alarm, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW + 901)
        q.items(db, PHONE, 'alarm', NOW + 902)
        q.claim(db, PHONE, NOW + 903, request_id=alarm['id'], allow_create=True, exclude=[],
                schedule_only=True, allowed=lambda row: row['operation'] == 'alarm.create')
        q.withdraw(db, PHONE, alarm['id'], 'origin', NOW + 904)
        assert q.lookup(db, PHONE.epoch, refresh['id'])['state'] == 'waiting_for_device'


def test_callback_recovery_respects_waiter_and_reuses_run(queue):
    with queue.transaction() as db:
        r, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW,
                        waiter='a' * 32, waiter_until=NOW + 30)
        q.expire(db, PHONE.epoch, NOW + 1801)
        row = q.lookup(db, PHONE.epoch, r['id'])
        assert not q.claim_callback(db, row, NOW + 1801, waiter_status=lambda _: 'held')
        assert q.claim_callback(db, row, NOW + 1801, waiter_status=lambda _: 'free')
    with queue.transaction() as db:
        retry = q.lookup(db, PHONE.epoch, r['id'])
        assert retry['callback_run'] == r['callback_run'] and retry['waiter'] is None
        assert q.claim_callback(db, retry, NOW + 1802, waiter_status=lambda _: pytest.fail('no waiter'))


def test_health_deadline_applies_after_claim_and_self_withdraw_consumes(queue):
    with queue.transaction() as db:
        args = {'metrics': ['steps']}
        r, _ = q.create(db, PHONE, 'health.refresh', args, 'health', NOW)
        token = claim(db)[0]['lease_token']
        expired = q.leased(db, PHONE, r['id'], token, NOW+901)
        assert expired['state'] == 'expired'
        with pytest.raises(MobileError, match='request_terminal'):
            q.settle(db, expired, receipt={}, state='done', reason=None, now=NOW+901)
        r, _ = q.create(db, PHONE, 'health.refresh', args, 'health', NOW+902)
        assert q.withdraw(db, PHONE, r['id'], 'health', NOW+903)['request']['state'] == 'canceled'
        assert q.lookup(db, PHONE.epoch, r['id'])['continuation'] == 'consumed'
