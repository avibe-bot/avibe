"""The question to avibe.bot about who is still here, on real producers and the real store; only the wire is a fake."""
import asyncio
from types import SimpleNamespace

import pytest

from core.handlers import devices
from core.mobile_health_contract import MobileError
from core.scheduled_tasks import ScheduledTaskService
from storage import device_health_access as access, device_health_source as sources
from storage.db import get_cached_sqlite_engine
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


@pytest.fixture
def service(monkeypatch):
    """The service's own pass, without the rest of the service."""
    made = ScheduledTaskService.__new__(ScheduledTaskService)
    made.controller = SimpleNamespace(device_staged_generation='generation')
    made._mobile_subscription, made._membership_probe, made._membership_after = object(), None, 0.0

    async def through_the_door(call, /, *args):
        return await asyncio.to_thread(call, *args)

    made._run_runtime_sync = through_the_door
    made.clock = [1000.0]
    monkeypatch.setattr('core.scheduled_tasks.time.monotonic', lambda: made.clock[0])
    return made


def tick(service):
    """One tick of the scheduler; the pass it starts, if any, runs to its end."""
    async def run():
        service._request_membership_probe()
        if service._membership_probe is not None and not service._membership_probe.done():
            await service._membership_probe

    asyncio.run(run())


def ask(service):
    """The next tick at which a pass is allowed."""
    service.clock[0] = max(service.clock[0], service._membership_after)
    tick(service)


def test_it_asks_when_due_and_deletes_only_on_proof_after_seven_days(family, issuer, service):  # noqa: F811
    store, _, _, clock = family
    issuer.answers += ['none']
    ask(service)
    ask(service)  # nobody is due: no second question
    assert issuer.asked == [['member']] and retained(store, 'member')
    clock.now += 7 * 86400 + 1
    before = retained(store, 'owner')
    issuer.answers += ['none']
    ask(service)
    assert not retained(store, 'member') and retained(store, 'owner') == before
    ask(service)
    assert len(issuer.asked) == 2


def test_a_change_of_rights_is_asked_about_at_once(family, issuer, service):  # noqa: F811
    issuer.answers += ['member', 'none']
    ask(service)
    issuer.revision[0] = 2
    ask(service)
    assert len(issuer.asked) == 2
    assert all(person['self'] for person in devices.health_people(devices.invocation())['people'])


def test_somebody_put_back_within_the_week_finds_his_days_and_his_phone_goes_on(family, issuer, service):  # noqa: F811
    store, member, grant, clock = family
    before = retained(store, 'member')
    issuer.answers += ['none', 'none', 'member', 'none']
    ask(service)
    clock.now += 6 * 86400
    ask(service)
    with pytest.raises(MobileError):
        count(_asks(member))
    clock.now += 3600
    ask(service)
    assert retained(store, 'member')[:len(before)] == before
    assert count(_asks(member)) == 222
    send_count(member, grant, 333, seq=3)  # the same consent: nobody is asked again
    assert count(_asks(member)) == 333
    clock.now += 86400
    ask(service)  # out once more: the seven days begin anew
    assert len(issuer.asked) == 4 and retained(store, 'member')


@pytest.mark.parametrize('failure', [404, 401, 429, 503, 'offline'])
def test_no_answer_closes_nobody_and_is_not_asked_every_minute(family, issuer, service, failure):  # noqa: F811
    store, _, _, _ = family
    issuer.answers += [RuntimeError('offline') if failure == 'offline' else
                       remote_access.BackendRequestError(failure, {'error': 'x'}), 'member']
    tick(service)
    issuer.revision[0] = 2  # he is due again at once
    service.clock[0] += 599
    tick(service)
    assert len(issuer.asked) == 1 and retained(store, 'member')
    assert len(devices.health_people(devices.invocation())['people']) == 2
    service.clock[0] += 1
    tick(service)
    assert len(issuer.asked) == 2


def test_the_rest_begins_when_a_slow_pass_has_ended_and_no_second_one_runs_beside_it(family, issuer, service):  # noqa: F811
    issuer.answers += ['member', 'member']
    answer = remote_access._device_json_request

    def slow(*args, **kwargs):
        service.clock[0] += 300
        return answer(*args, **kwargs)

    remote_access._device_json_request = slow  # the fixture puts the real one back

    async def run():
        service._request_membership_probe()
        first = service._membership_probe
        service._request_membership_probe()
        assert service._membership_probe is first
        await first

    asyncio.run(run())
    issuer.revision[0] = 2
    service.clock[0] += 59
    tick(service)
    assert len(issuer.asked) == 1
    service.clock[0] += 1
    tick(service)
    assert len(issuer.asked) == 2


def test_another_owner_is_left_to_the_owner_check_and_ends_the_pass(family, issuer, service, monkeypatch):  # noqa: F811
    store, _, _, _ = family
    monkeypatch.setattr(devices, 'live_owner', lambda *a: pytest.fail('observed an owner without settling it'))
    before = retained(store, 'owner')
    issuer.answers += ['owner']
    ask(service)
    with get_cached_sqlite_engine().connect() as reg:
        assert not sources.transfer_pending(reg)
    assert len(issuer.asked) == 1 and retained(store, 'member') and retained(store, 'owner') == before


def test_an_avibe_where_only_the_owner_connected_asks_nothing(phones, service, monkeypatch):  # noqa: F811
    _, add = phones
    add('owner', 'his').enroll().setup(['steps'])
    monkeypatch.setattr(remote_access, '_device_json_request', lambda *a, **k: pytest.fail('asked'))
    monkeypatch.setattr(access.retire, 'writer', lambda: pytest.fail('took the registry'))
    ask(service)
