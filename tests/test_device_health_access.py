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
