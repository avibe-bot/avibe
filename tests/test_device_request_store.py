"""Scope, scheduling and lease invariants in the actual private SQLite store."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from threading import Barrier

import pytest

from core.mobile_health_contract import MobileError
from storage import device_request_store as q
from tests.fixtures.device_moved_home import moved_device_source, tagged_device_seed  # noqa: F401


@pytest.fixture
def queue(moved_device_source):
    store = moved_device_source.mobile_store()
    q.install(store)
    return store


PHONE = q.Target('a' * 32, 'phone-a', 'Phone A', 'instance', 'owner', 1)
OTHER = q.Target('b' * 32, 'phone-b', 'Phone B', 'instance', 'owner', 1)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
ARGS = {'title': 'Private label', 'fire_at': '2026-01-01T00:30:00.000Z', 'time_zone': 'UTC'}


def claim(db, target=PHONE, now=NOW, *, allow_create=True, rid=None):
    return q.claim(db, target, now, allowed=lambda _: True, exclude=[], allow_create=allow_create, request_id=rid)['requests']


def receipt(row, state):
    return dict(contract=1, requestId=row['id'], operationId=row['item_id'], kind=row['operation'].split('.')[0],
                state=state, systemIdentifier='os-id' if state == 'scheduled' else None, fireAt=ARGS['fire_at'],
                timeZone='UTC', authorization='authorized', error=None)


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
        q.settle(db, q.lookup(db, PHONE.epoch, rid), receipt=receipt(original, 'scheduled'), state='done', reason=None, now=NOW)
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
            q.settle(db, q.lookup(db, PHONE.epoch, cancel['id']), receipt=receipt(cancel, 'cancelled' if outcome == 'done' else 'failed'), state=outcome, reason=None, now=NOW)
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
        assert q.settle(db, old, receipt=receipt(old, 'scheduled'), state='done', reason=None, now=late)['state'] == 'canceled'
        assert q.items(db, PHONE, 'alarm', late)[0]['state'] == 'canceling'
        after_cancel_deadline = late + 86410
        old = q.leased(db, PHONE, cancel['id'], cancel['lease_token'], after_cancel_deadline)
        q.settle(db, old, receipt=receipt(old, 'cancelled'), state='done', reason=None, now=after_cancel_deadline)
        assert not q.items(db, PHONE, 'alarm', after_cancel_deadline)
        old = q.lookup(db, PHONE.epoch, cancel['id'])
        assert q.settle(db, old, receipt=receipt(old, 'cancelled'), state='done', reason=None, now=after_cancel_deadline)['state'] == 'done'
        with pytest.raises(MobileError, match='receipt_conflict'):
            q.settle(db, old, receipt=receipt(old, 'failed'), state='failed', reason='internal', now=after_cancel_deadline)


@pytest.mark.parametrize('capability', ['alarm', 'reminder'])
@pytest.mark.parametrize('prior', ['set', 'unknown'])
@pytest.mark.parametrize('claimed', [False, True])
def test_expired_removal_preserves_item_for_bound_retry(queue, capability, prior, claimed):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, capability + '.create', ARGS, 'origin', NOW)
        attempt = claim(db)[0]
        if prior == 'set':
            q.settle(db, q.leased(db, PHONE, row['id'], attempt['lease_token'], NOW), receipt=receipt(row, 'scheduled'),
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
            q.settle(db, held, receipt=receipt(held, 'expired'), state='expired', reason='expired', now=deadline)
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
        q.expire(db, PHONE, NOW + 1801)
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


def snapshot(db):
    return [list(map(tuple, db.execute(f'SELECT * FROM {table} ORDER BY id')))
            for table in ('channel_requests', 'channel_items')]


@pytest.mark.parametrize('consumer,table,field,bad', [
    ('lease', 'requests', 'epoch', 'A' * 32),
    ('lease', 'requests', 'epoch', b'a' * 32),
    ('lease', 'requests', 'epoch', PHONE.epoch + '\0'),
    ('lease', 'requests', 'device_id', b'phone-a'),
    ('lease', 'requests', 'instance_id', ''),
    ('lease', 'requests', 'subject', 'owner\0'),
    ('lease', 'requests', 'lease_token', b'corrupt'),
    ('lease', 'requests', 'state', 'settled?'),
    ('lease', 'requests', 'generation', 1.25),
    ('lease', 'requests', 'receipt', '{}'),
    ('lease', 'requests', 'receipt', '{"state": "scheduled"}'),
    ('lease', 'requests', 'receipt', None),
    ('claim', 'requests', 'id', 'dreq_short'),
    ('claim', 'requests', 'deadline', float('inf')),
    ('claim', 'requests', 'args', b'{}'),
    ('claim', 'requests', 'state', 'broken'),
    ('ensure', 'requests', 'epoch', 'corrupt'),
    ('ensure', 'requests', 'callback_run', '../bad'),
    ('ensure', 'items', 'epoch', 'corrupt'),
    ('ensure', 'items', 'state', 'maybe'),
    ('ensure', 'items', 'updated', 'never'),
    ('cancel', 'items', 'capability', 'other'),
    ('cancel', 'items', 'epoch', 'corrupt'),
    ('cancel', 'items', 'last_removal', -1),
    ('cancel', 'requests', 'epoch', 'corrupt'),
    ('cancel', 'requests', 'operation', 'other'),
    ('list', 'items', 'args', '{"title": "a"}'),
    ('expire', 'items', 'subject', b'bad'),
    ('retire', 'requests', 'continuation', 'maybe'),
    ('retire', 'items', 'updated', 'bad'),
    ('collect', 'requests', 'ended', 'bad'),
    ('collect', 'items', 'args', '{}'),
    ('collect', 'items', 'origin_request', None),
])
def test_unreadable_evidence_is_retryable_and_preserved(queue, consumer, table, field, bad):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        rid = row['id']
        if consumer in ('lease', 'collect', 'retire'):
            token = claim(db)[0]['lease_token']
            saved = receipt(row, 'scheduled')
            q.settle(db, q.require_lease(db, PHONE, rid, token), receipt=saved, state='done', reason=None, now=NOW)
            db.execute("UPDATE channel_requests SET continuation='sent'")
        db.execute(f'UPDATE channel_{table} SET {field}=?', (bad,))
        before = snapshot(db)
    with pytest.raises(MobileError) as exc, queue.transaction() as db:
        if consumer == 'lease':
            # Exercise the result path an app holding its settled receipt actually
            # calls, not just a generic request lookup.
            from core.handlers.device_schedule import _result_evidence
            link = dict(epoch=PHONE.epoch, device_id=PHONE.device_id, display_name=PHONE.name,
                        instance_id=PHONE.instance, subject=PHONE.subject, binding=PHONE.binding,
                        grant_revision=PHONE.grant_revision)
            _result_evidence(db, link, dict(id=rid, lease_token=token, generation=1, item_id=rid,
                                            operation='alarm.create', receipt=saved))
        elif consumer == 'claim':
            claim(db, rid=bad if field == 'id' else rid)
        elif consumer == 'ensure':
            q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        elif consumer == 'cancel':
            q.cancel_item(db, PHONE, 'alarm', rid, 'origin', NOW)
        elif consumer == 'list':
            q.items(db, PHONE, 'alarm', NOW)
        elif consumer == 'expire':
            q.expire(db, PHONE, NOW + 3600)
        elif consumer == 'retire':
            q.retire(db, db.execute('SELECT * FROM channel_epochs WHERE epoch=?', (PHONE.epoch,)).fetchone(), NOW)
        else:
            q.collect(db, 2**32)
    assert (exc.value.status, exc.value.code) == (503, 'private_storage_unavailable')
    with queue.transaction(read_only=True) as db:
        assert snapshot(db) == before


@pytest.mark.parametrize('field,bad', [('state', 'waiting_for_device'), ('notified', 'false'), ('device_id', 'other'),
                                       ('id', 'dreq_' + '0' * 32), ('title', 'unverified'), ('capability', 'health')])
def test_ensure_validates_collected_origin_receipt(queue, field, bad):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        token = claim(db)[0]['lease_token']
        q.settle(db, q.require_lease(db, PHONE, row['id'], token), receipt=receipt(row, 'scheduled'),
                 state='done', reason=None, now=NOW)
        db.execute("UPDATE channel_requests SET continuation='sent'")
        q.collect(db, q.collection_due(db))
        facts = json.loads(db.execute('SELECT origin_request FROM channel_items').fetchone()[0])
        db.execute('UPDATE channel_items SET origin_request=?', (json.dumps({**facts, field: bad}),))
    with pytest.raises(MobileError, match='private_storage_unavailable') as exc, queue.transaction() as db:
        q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
    assert exc.value.status == 503
    with queue.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM channel_requests').fetchone()


def test_exact_lookup_foreign_and_absent_are_indistinguishable(queue):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        token = claim(db)[0]['lease_token']
        # A bad epoch on another phone is not evidence for this caller.
        db.execute("UPDATE channel_requests SET epoch=CAST(x'ff' AS TEXT)")
        db.execute("UPDATE channel_items SET epoch=CAST(x'ff' AS TEXT)")
        for rid in (row['id'], 'dreq_' + '0' * 32):
            with pytest.raises(MobileError) as lease:
                q.require_lease(db, OTHER, rid, token)
            assert (lease.value.status, lease.value.code) == (404, 'request_not_found')
            with pytest.raises(MobileError) as item:
                q.cancel_item(db, OTHER, 'alarm', rid, 'origin', NOW)
            assert (item.value.status, item.value.code) == (404, 'item_not_found')
        db.execute('UPDATE channel_requests SET epoch=?', (OTHER.epoch,))
        with pytest.raises(MobileError, match='request_not_found'):
            q.require_lease(db, PHONE, row['id'], token)


def test_exact_migrated_attempt_and_original_item_are_still_readable(queue):
    with queue.transaction() as db:
        q.create(db, PHONE, 'reminder.create', ARGS, 'origin', NOW)
        rid, iid, lease = 'ssr_' + 'X' * 24, 'original.operation.1', 'ssl_' + 'Y' * 32
        db.execute('UPDATE channel_requests SET id=?, item_id=?, lease_token=?', (rid, iid, lease))
        db.execute('UPDATE channel_items SET id=?', (iid,))
        row = q.require_lease(db, PHONE, rid, lease)
        assert (row['id'], row['item_id']) == (rid, iid)
        assert q.cancel_item(db, PHONE, 'reminder', iid, 'origin', NOW)[0]['item_id'] == iid


def test_ensure_and_retirement_probes_use_bounded_item_indexes(queue):
    with queue.transaction() as db:
        row, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        calls = []
        db.set_trace_callback(calls.append)
        try:
            assert q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)[0]['id'] == row['id']
            q.retire(db, db.execute('SELECT * FROM channel_epochs WHERE epoch=?', (PHONE.epoch,)).fetchone(), NOW)
        finally:
            db.set_trace_callback(None)
        for predicate, index in [('WHERE origin_intent=', 'chi_ensure'), ('generation IN (1,', 'chq_item_history'),
                                 ('continuation NOT IN', 'chq_item_undisposed')]:
            sql, = [s for s in calls if s.startswith('SELECT *') and predicate in s]
            plan = ' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + sql))
            assert 'SEARCH' in plan and index in plan and 'SCAN ' not in plan and 'TEMP B-TREE' not in plan, plan


@pytest.mark.parametrize('field,foreign', [('device_id','another'), ('instance','elsewhere'), ('subject','someone')])
def test_expiry_never_borrows_another_targets_epoch(queue, field, foreign):
    from dataclasses import replace

    other = replace(PHONE, **{field: foreign})  # well-formed work, colliding stored epoch
    with queue.transaction() as db:
        first, _ = q.create(db, PHONE, 'alarm.create', ARGS, 'origin', NOW)
        second, _ = q.create(db, other, 'alarm.create', ARGS, 'origin', NOW)
        assert q.expire(db, PHONE, NOW+1801) == 1
        assert q.find_request(db, first['id'])['state'] == 'expired'
        assert q.find_item(db, first['id'])['state'] == 'absent'
        assert q.find_item(db, second['id'])['state'] == 'pending'
        assert claim(db, other, rid=second['id'])[0]['id'] == second['id']


def test_failing_exact_query_is_not_absence(queue):
    with queue.transaction() as db:
        db.execute('DROP TABLE channel_items')
        with pytest.raises(MobileError) as exc:
            q.find_item(db, 'missing')
        assert (exc.value.status, exc.value.code) == (503, 'private_storage_unavailable')
