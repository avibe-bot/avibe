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


@pytest.mark.parametrize('via', ['disconnect','settings'])
def test_a_displayed_offer_does_not_block_the_first_connect_after_health_off(phones,via):
    from storage import device_catalog
    import time
    store,add = phones
    phone,ctx = add('owner','displayed-connect').enroll(),invocation()
    previous = []
    if via == 'settings':
        connect(phone,ctx,['steps'])
        previous = values(store)
    rid = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']['id']
    shown = phone.claim(rid)
    approval = phone.approve(shown,['sleep'])
    if via == 'settings':
        with retire.writer() as reg:
            device_catalog.change(reg,phone.viewer,phone.ctx.instance_id,'owner@test.invalid',phone.device,
                'health',False,int(time.time()),health_identity={'id':phone.ctx.instance_id,'owner':'owner@test.invalid','owner_subject':'owner'})
    else:
        devices.disconnect_health(ctx)
    assert values(store) == previous
    assert devices.show_request(ctx,rid)['request']['state'] == 'canceled'
    with pytest.raises(MobileError):
        phone.consume(shown,['sleep'],approval)
    new = devices.create_request(ctx,'health.connect',{},device=phone.device)['request']['id']
    assert new != rid and phone.claim()['id'] == new


def test_current_service_endorsement_and_live_fallback(phones,monkeypatch):
    from storage import mobile_read_proof as proof
    from tests.test_mobile_health_read_proof import offline
    from vibe import runtime
    store,add = phones
    phone,ctx = add('owner','read-proof').enroll(),invocation()
    connect(phone,ctx,['steps'])
    before = values(store)
    runtime.acquire_service_instance_lock()
    try:
        assert proof.refresh_service_proof(store)
        record = proof._slot()
        assert record['health']['channel_grant'][1:3] == [phone.device,phone.epoch]
        with monkeypatch.context() as m:
            calls = offline(m)
            assert devices.health_status(ctx)['device']['id'] == phone.device
            assert devices.health_read(ctx,['steps'],period='today')['metrics']['steps']['items']
            assert not calls
        assert proof.refresh_service_proof(periodic=True)
        assert proof._slot()['health'] is None
        with monkeypatch.context() as m:
            calls = offline(m)
            result = devices.health_status(ctx)
            assert calls and result['read_allowed'] is False and result['sync_state'] == 'unknown'
            assert not {'connected','device','metrics','history'} & result.keys()
        assert values(store) == before
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('superseded', [True,False], ids=['older-observation','confirmed-transfer'])
def test_only_an_ordered_live_owner_change_can_purge_days(phones, monkeypatch, superseded):
    from core.handlers import mobile_health
    from vibe import permissions, runtime
    from storage import mobile_read_proof as proof

    store,add = phones
    phone = add('owner','owner-observation').enroll()
    connect(phone,invocation(),['steps'])
    before = values(store)
    assert before
    original = permissions._get_current_permissions
    def answer(config):
        with monkeypatch.context() as m:
            m.setattr(permissions,'_get_current_permissions',original)
            if superseded:
                with devices._live_transaction():
                    pass  # a newer, affirmative observation of the original owner
            reply = original(config)
        reply.projection['access']['owner']['user_id'] = 'transferred-owner'
        return reply
    runtime.acquire_service_instance_lock()
    try:
        monkeypatch.setattr(permissions,'_get_current_permissions',answer)
        assert not proof.refresh_service_proof(store)
        assert values(store) == (before if superseded else [])
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('cut', ['before_private_commit', 'after_private_commit'])
def test_recovery_retries_one_erase_and_preserves_audits(phones, monkeypatch, cut):
    from storage.mobile_store import MobileStore
    from storage import mobile_read_proof as proof
    from vibe import runtime

    store, add = phones
    ctx = invocation()
    phone = add('owner','cut').enroll()
    grant = connect(phone,ctx,['steps'])
    days = values(store)
    assert days
    runtime.acquire_service_instance_lock()
    try:
        assert proof.refresh_service_proof(store)
        devices.health_read(ctx,['steps'],period='today')
        with store.transaction(read_only=True) as db:
            prior = [tuple(r) for r in db.execute('SELECT * FROM accesses ORDER BY id')]
        with retire.writer() as reg:
            intent = retire.begin_erase(reg,caller='cut')
        assert proof.local_result(lambda *_: pytest.fail('cached result during erase')) is None
        with monkeypatch.context() as m:
            obj, method = (MobileStore, 'revoke_locked') if cut == 'before_private_commit' else (retire, '_purge')
            original = getattr(obj,method)
            def interrupted(*args, **kwargs):
                original(*args, **kwargs)
                raise OSError('interrupted')
            m.setattr(obj, method, interrupted)
            with pytest.raises(OSError,match='interrupted'):
                retire.finish_erase(intent)
        assert values(store) == (days if cut == 'before_private_commit' else [])
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) == intent
        with pytest.raises(MobileError):
            phone.upload(grant,2,['steps'])
        retire.finish_erase(intent)
        with store.transaction(read_only=True) as db:
            after = [tuple(r) for r in db.execute('SELECT * FROM accesses ORDER BY id')]
            assert after[:-1] == prior
            assert tuple(db.execute('SELECT caller,operation FROM accesses WHERE id=?',(after[-1][0],)).fetchone()) == ('cut','health.revoke')
            for table in ('health_days','metric_sync','health_history','health_history_gaps','channel_health_proposals',
                          'channel_health_attempts','channel_health_recent'):
                assert not db.execute('SELECT 1 FROM '+table).fetchone()
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) is None
    finally:
        runtime.release_service_instance_lock()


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
