"""One owner's real consent, released private data and channel command retirement."""
from datetime import datetime, timezone
import pytest
from sqlalchemy import select

from core.handlers import devices, device_schedule as schedule
from core.mobile_health_contract import MobileError
from storage import device_health_retirement as retire, device_channel_registry as links
from storage.db import get_cached_sqlite_engine
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_cleanup import install  # noqa: F401
from vibe.authorization import instance_owner_context


def invocation():
    return schedule.Invocation(None, instance_owner_context())


def values(store):
    with store.transaction(read_only=True) as db:
        return [tuple(r) for r in db.execute('SELECT device_id,day,item FROM health_days ORDER BY device_id,day')]


def connect(phone, ctx, names):
    req = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']
    assert devices.show_request(ctx,req['id'])['request']['id'] == req['id']
    claim = phone.claim(req['id'])
    g = phone.consume(claim,names,phone.approve(claim,names))
    phone.upload(g,1,names)
    return g


def test_commands_admit_one_source_until_offline_withdrawal(phones):
    store, add = phones
    ctx = invocation()
    phone = add('owner','service-phone').enroll()
    assert not devices.health_status(ctx)['connected']
    grant = connect(phone,ctx,['steps'])
    assert devices.health_status(ctx)['device']['id'] == phone.device
    result = devices.health_read(ctx,['steps'],period='today')
    assert result['metrics']['steps']['items'][0]['availability'] == 'empty'
    previous = values(store)
    assert previous
    assert devices.disconnect_health(ctx,device='another-phone')['reason'] == 'not_source'
    refresh = devices.create_request(ctx,'health.refresh',{'metrics':['steps']})['request']
    assert devices.cancel_request(ctx,refresh['id'])['request']['state'] == 'canceled'
    assert devices.disconnect_health(ctx)['disconnected']
    assert values(store) == previous and not devices.health_status(ctx)['connected']
    with pytest.raises(MobileError, match='grant_retired'):
        phone.upload(grant,2,['steps'])
    assert values(store) == previous


def test_erase_old_worker_cannot_clear_reconnected_history(phones):
    store, add = phones
    ctx = invocation()
    phone = add('owner','erase-phone').enroll()
    old = connect(phone,ctx,['steps'])
    with pytest.raises(MobileError,match='invalid_payload'):
        devices.erase_health(ctx,device=phone.device)
    with retire.writer() as db:
        frozen = retire.begin_erase(db,caller='local')
    assert values(store)
    with retire.writer() as db:
        assert retire.begin_erase(db,caller='another') == frozen
    with pytest.raises(MobileError):
        phone.upload(old,2,['steps'])
    retire.finish_erase(frozen)
    assert not values(store)
    new = connect(phone,ctx,['steps'])
    assert new != old
    fresh = values(store)
    assert fresh
    retire.finish_erase(frozen)
    assert values(store) == fresh and devices.health_status(ctx)['connected']
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(links.links.c.grant_id)) == new
