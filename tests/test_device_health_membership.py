"""The question to avibe.bot about who is still here, on real producers and the real store; only the wire is a fake."""
import asyncio
from types import SimpleNamespace

import pytest

from core.handlers import device_health_membership as membership, devices
from core.mobile_health_contract import MobileError
from core.scheduled_tasks import ScheduledTaskService
from storage import device_health_access as access
from tests.test_device_health_access import family  # noqa: F401
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_people import count, retained, send_count
from tests.test_device_health_service import _asks
from vibe import remote_access


@pytest.fixture
def issuer(family, monkeypatch):  # noqa: F811
    asked, answers, revision = [], [], [1]

    def request(config, method, suffix, payload=None, **kwargs):
        assert (method, suffix) == ('POST', 'member-access')
        asked.append(payload['subs'])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {'authorization_revision': revision[0], 'members': [{'sub': s, 'access': answer} for s in payload['subs']]}

    monkeypatch.setattr(remote_access, '_device_json_request', request)
    monkeypatch.setattr(remote_access, 'current_authorization_revision', lambda config: revision[0])
    return SimpleNamespace(asked=asked, answers=answers, revision=revision)


def test_it_asks_when_due_and_deletes_only_on_proof_after_seven_days(family, issuer):  # noqa: F811
    store, _, _, clock = family
    issuer.answers += ['none']
    membership.ask()
    membership.ask()  # nobody is due: no second question
    assert issuer.asked == [['member']] and retained(store, 'member')
    clock.now += 7 * 86400 + 1
    before = retained(store, 'owner')
    issuer.answers += ['none']
    membership.ask()
    assert not retained(store, 'member') and retained(store, 'owner') == before
    membership.ask()
    assert len(issuer.asked) == 2


def test_a_change_of_rights_is_asked_about_at_once(family, issuer):  # noqa: F811
    issuer.answers += ['member', 'none']
    membership.ask()
    issuer.revision[0] = 2
    membership.ask()
    assert len(issuer.asked) == 2
    assert all(person['self'] for person in devices.health_people(devices.invocation())['people'])


def test_somebody_put_back_within_the_week_finds_his_days_and_his_phone_goes_on(family, issuer):  # noqa: F811
    store, member, grant, clock = family
    before = retained(store, 'member')
    issuer.answers += ['none', 'none', 'member', 'none']
    membership.ask()
    clock.now += 6 * 86400
    membership.ask()
    with pytest.raises(MobileError):
        count(_asks(member))
    clock.now += 3600
    membership.ask()
    assert retained(store, 'member')[:len(before)] == before
    assert count(_asks(member)) == 222
    send_count(member, grant, 333, seq=3)  # the same consent: nobody is asked again
    assert count(_asks(member)) == 333
    clock.now += 86400
    membership.ask()  # out once more: the seven days begin anew
    assert len(issuer.asked) == 4 and retained(store, 'member')


@pytest.mark.parametrize('failure', [404, 401, 429, 503, 'offline'])
def test_no_answer_closes_nobody_and_is_not_asked_every_minute(family, issuer, monkeypatch, failure):  # noqa: F811
    store, _, _, _ = family
    issuer.answers += [RuntimeError('offline') if failure == 'offline' else
                       remote_access.BackendRequestError(failure, {'error': 'x'})] * 2
    service = SimpleNamespace(_run_runtime_sync=lambda call: asyncio.to_thread(call))
    clock = [1000.0]
    monkeypatch.setattr('core.scheduled_tasks.time.monotonic', lambda: clock[0])
    ask = lambda: asyncio.run(ScheduledTaskService._ask_who_is_still_here(service))
    ask()
    clock[0] += 120
    ask()
    assert len(issuer.asked) == 1 and retained(store, 'member')
    assert len(devices.health_people(devices.invocation())['people']) == 2


def test_another_owner_is_for_the_owner_check_and_ends_the_pass(family, issuer, monkeypatch):  # noqa: F811
    store, _, _, _ = family
    checked = []
    monkeypatch.setattr(devices, '_live_observation', lambda: checked.append(True))
    issuer.answers += ['owner']
    membership.ask()
    assert checked == [True] and retained(store, 'member')


def test_an_avibe_where_only_the_owner_connected_asks_nothing(phones, monkeypatch):  # noqa: F811
    _, add = phones
    add('owner', 'his').enroll().setup(['steps'])
    monkeypatch.setattr(remote_access, '_device_json_request', lambda *a, **k: pytest.fail('asked'))
    monkeypatch.setattr(access.retire, 'writer', lambda: pytest.fail('took the registry'))
    membership.ask()
