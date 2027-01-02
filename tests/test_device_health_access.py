"""Ordered membership decisions on two real Health producers and one private file."""
from types import SimpleNamespace

import pytest

from core.handlers import devices
from core.mobile_health_contract import MobileError
from storage import device_health_access as access
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_people import count, retained, send_count
from tests.test_device_health_service import _asks, invocation
from tests.test_device_native_health_delivery import delivery, delivery_pair  # noqa: F401


@pytest.fixture
def family(phones, monkeypatch):
    store, add = phones
    parent = add('owner', 'a').enroll()
    send_count(parent, parent.setup(['steps'])[2], 111)
    assert access.reserve(1) is None
    member = add('member', 'b').enroll()
    grant = member.setup(['steps'])[2]
    send_count(member, grant, 222)
    now = access.time.time()
    clock = SimpleNamespace(now=now)
    monkeypatch.setattr(access, 'time', SimpleNamespace(time=lambda: clock.now))
    yield store, member, grant, clock


def answer(batch, value, revision=1):
    assert batch.subs == ('member',)
    result = access.apply(batch, {'authorization_revision': revision, 'members': [{'sub': 'member', 'access': value}]})
    return result['member']


def test_only_a_fresh_proven_none_after_seven_days_erases_one_series(family):
    # A deadline, a late answer, an outage, and a viewer grant are all
    # different. Neither personal clear nor handover exercises that distinction.
    store, member, grant, clock = family
    before = retained(store, 'owner')
    assert answer(access.reserve(1), 'none') == 'closed'
    assert access.reserve(1) is None
    assert all(p['self'] for p in devices.health_people(invocation())['people'])
    with pytest.raises(MobileError):
        count(_asks(member))
    with pytest.raises(MobileError):
        send_count(member, grant, 999, seq=3)
    assert retained(store, 'member')
    clock.now += 7 * 86400
    assert answer(access.reserve(1), 'viewer') == 'closed'
    assert retained(store, 'member')
    assert answer(access.reserve(2), 'none', 2) == 'closed'
    clock.now += 6 * 86400
    assert answer(access.reserve(2), 'unknown', 2) == 'ignored'
    clock.now += 86400 - 1
    assert answer(access.reserve(2), 'none', 2) == 'closed'
    assert retained(store, 'member')
    clock.now += 3600
    assert answer(access.reserve(2), 'none', 2) == 'deleted'
    assert not retained(store, 'member') and retained(store, 'owner') == before
    assert access.reserve(2) is None


def test_membership_poll_uses_the_registry_only_and_rejects_unproved_answers(family, monkeypatch):
    # No phone, config mutation or private I/O is a prerequisite for a due
    # check. Query ordering alone cannot validate the issuer revision or sub.
    store, member, _, clock = family
    from vibe import remote_access
    with monkeypatch.context() as patch:
        patch.setattr(access.retire, 'paired', lambda *a: pytest.fail('opened private file'))
        pending = access.reserve()
        assert pending.instance == member.ctx.instance_id
        assert access.reserve() is None
        assert access.apply(pending, {'authorization_revision': 1, 'members': [
            {'sub': 'owner', 'access': 'none'}]}) == {'member': 'ignored'}
        assert answer(pending, 'none') == 'ignored'  # even the malformed reply consumed the ticket
        unproved = access.reserve(5)
        assert answer(unproved, 'unknown', 6) == 'ignored'
        assert access.reserve(5) is None  # throttle this question, don't record it as an answer
        clock.now += 3600
        assert answer(access.reserve(), 'member', 4) == 'open'
        clock.now += 3600
        patch.setattr(remote_access, '_load_authorization_revision_snapshot', lambda cfg: (6, clock.now))
        assert answer(access.reserve(4), 'none', 5) == 'ignored'
        assert answer(access.reserve(6), 'owner', 6) == 'reconcile_owner'
    assert count(_asks(member)) == 222 and retained(store, 'owner')


def test_oldest_due_first_across_batches_and_dropped_answers(family):
    # Scheduler-only boundary: seed just index entries, never private grants
    # or readings. One family cannot show starvation at the batch cutoff.
    _, member, _, clock = family
    from core.handlers import devices
    from storage import device_health_source as sources
    with access.retire.writer() as reg:
        owner = access.retire.observed_owner(reg, devices._scope(access.V2Config.load()))
        grant = sources.current(reg, owner, clock.now, member.ctx.subject).grant
        from dataclasses import replace
        for i in range(20):
            access.track(reg, replace(grant, account=f'sibling-{i}'))
    first = access.reserve(1)
    clock.now += 1
    second = access.reserve(1)
    assert len(first.subs) == 20 and len(second.subs) == 1
    assert not set(first.subs).intersection(second.subs) and access.reserve(1) is None
    assert access.reserve(2).subs == first.subs
    assert access.reserve(2).subs == second.subs
    assert access.reserve(2) is None


def test_closed_health_does_not_block_manifest_alarm_or_former_link_retirement(delivery):
    # A shared link is not a shared permission. Exercise a real mixed queue,
    # including a refresh at its head, not just the retained link in SQLite.
    from core.handlers import device_schedule as schedule
    from storage import device_health_instance_repair as repair
    from tests.test_device_instance_pool import args
    from tests.test_device_native_health_delivery import POLL, MANIFEST
    _, phone, _ = delivery
    grant = phone.setup(['steps'])[2]
    send_count(phone, grant, 222)
    source = access.open_paired_source
    manifest = {**MANIFEST, 'capabilities': {'alarm': 'authorized', 'health': 'available'}}
    assert devices.report_manifest(phone.token, manifest, open_source=source)['grant_id'] == grant
    refresh = phone.enqueue('health.refresh', ['steps'])
    alarm = devices.create_request(_asks(phone), 'alarm.create', args('Keep'), device=phone.device)['request']['id']
    assert answer(access.reserve(1), 'viewer') == 'closed'
    reply = devices.report_manifest(phone.token, manifest, open_source=source)
    assert 'history' not in reply and 'grant_id' not in reply
    claim, = schedule.claim_once(phone.token, POLL, open_source=source)['requests']
    assert claim['id'] == alarm
    assert not schedule.claim_once(phone.token, {**POLL, 'request_id': refresh}, open_source=source)['requests']
    with access.retire.writer() as reg:
        assert repair._candidate(reg, 'successor', 'member')[1].id == grant
    assert answer(access.reserve(2), 'member', 2) == 'open'
    assert devices.report_manifest(phone.token, manifest, open_source=source)['grant_id'] == grant


@pytest.mark.parametrize('phase', ['open', 'cleanup'])
def test_private_failure_keeps_sibling_decision_and_does_not_claim_deletion(family, phones, monkeypatch, phase):
    # A single account cannot expose a rollback of the batch or a lost result.
    store, _, _, clock = family
    assert answer(access.reserve(1), 'none') == 'closed'
    sibling = phones[1]('sibling', 'c').enroll()
    send_count(sibling, sibling.setup(['steps'])[2], 333)
    clock.now += 7 * 86400
    batch = access.reserve(2)
    roles = {'member': 'none', 'sibling': 'viewer'}
    def refuse(*args, **kwargs):
        raise MobileError('private_storage_unavailable', 503)
    with monkeypatch.context() as patch:
        if phase == 'open':
            patch.setattr(access.retire, 'paired', refuse)
        else:
            patch.setattr(access.personal, 'finish', refuse)
        result = access.apply(batch, {'authorization_revision': 2, 'members': [
            {'sub': sub, 'access': roles[sub]} for sub in batch.subs]})
    assert result == {'member': 'closed', 'sibling': 'closed'}
    assert retained(store, 'member') and retained(store, 'sibling')
    with access.retire.writer() as reg:
        assert access.closed(reg, access._current(reg, access.V2Config.load()), 'sibling')
        orders = list(access.personal.obligations(reg))
    assert bool(orders) is (phase == 'cleanup')
    for order in orders:
        access.personal.finish(order, open_source=access.open_paired_source)
    assert bool(retained(store, 'member')) is (phase == 'open')


def test_late_refusal_does_not_hit_rejoin_or_new_consent(family):
    # Revision alone cannot order permission changes or discriminate a
    # replacement enrollment from the one for which the question was asked.
    store, member, grant, clock = family
    before = retained(store, 'owner')
    assert answer(access.reserve(1), 'none') == 'closed'
    clock.now += 7 * 86400
    late = access.reserve(1)
    rejoined = access.reserve(2)
    assert answer(rejoined, 'member', 2) == 'open'
    assert answer(late, 'none', 2) == answer(rejoined, 'none', 2) == 'ignored'
    assert count(_asks(member)) == 222
    send_count(member, grant, 333, seq=3)
    clock.now += 3600
    stale = access.reserve(2)
    devices.erase_health(_asks(member, 'viewer'))
    send_count(member, member.setup(['steps'])[2], 444)
    assert answer(stale, 'none', 2) == 'ignored'
    assert count(_asks(member)) == 444 and retained(store, 'owner') == before
    assert answer(access.reserve(2), 'viewer', 2) == 'closed'
    assert devices.disconnect_health(_asks(member, 'viewer'))['disconnected']
    assert answer(access.reserve(3), 'none', 3) == 'closed'
    devices.erase_health(_asks(member, 'viewer'))
    assert not retained(store, 'member') and retained(store, 'owner') == before
