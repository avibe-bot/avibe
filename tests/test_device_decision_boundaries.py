"""Positive evidence before an externally visible device decision."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import pytest

from core import device_channel_release
from core.handlers import device_schedule, mobile_health
from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
from storage import device_channel_registry as registry
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_device_origin  # noqa: F401
from tests.fixtures.device_test_helpers import ASYNC_WAIT_TIMEOUT_SECONDS
from tests.test_device_channel_registry import engine as engine, issue, redeem, write
from tests.test_device_channel_schedule_flow import create, paired_store, retained_result, started_flow as started_flow
from tests.test_device_channel_service import enrollment as enrollment
from tests.test_device_legacy_attachment import registry_of_today
from tests.test_device_link_read_proof import channel as channel, clock as clock, enroll, store as store
from tests.test_instance_device_registry import ORIGIN, client, install as install, sign_out
from tests.test_device_health_cleanup import pair_health_install, phone
from tests.test_mobile_health_owner_subject import new_pair, subject_identity
from vibe import ui_device_channel_routes as routes


@pytest.mark.no_sqlite_template
def test_equivalent_saved_fire_at_is_not_receipt_conflict(started_flow):
    ctx, _, _, post = started_flow
    create(ctx)
    packet = retained_result(post)
    assert post(routes.RESULT_PATH, packet).json() == {'device_channel': 1, 'state':'done'}
    with paired_store().transaction() as db:
        saved = json.loads(db.execute('SELECT receipt FROM channel_requests WHERE id=?', (packet['id'],)).fetchone()[0])
        saved['fireAt'] = saved['fireAt'].replace('Z','+00:00')
        db.execute('UPDATE channel_requests SET receipt=? WHERE id=?', (json.dumps(saved),packet['id']))
    assert post(routes.RESULT_PATH, packet).json() == {'device_channel': 1, 'state':'done'}


@pytest.mark.parametrize('saved,status', [('bad',503), (None,503), ('0'*32,409)])
def test_rotation_classifies_saved_epoch_before_consumption(engine,saved,status):
    old, code = issue(engine)
    epoch = redeem(engine,code,old)['link_epoch']
    new, code = issue(engine,now=102,rotate=True)
    with write(engine) as db:
        db.execute(registry.codes.update().values(epoch=saved))
    with pytest.raises(MobileError) as refused:
        redeem(engine,code,new,old=old,now=103)
    assert refused.value.status == status
    with write(engine) as db:
        assert registry.known_device(db,old,103)['epoch'] == epoch
        db.execute(registry.codes.update().values(epoch=epoch))
    assert redeem(engine,code,new,old=old,now=104)['link_epoch'] == epoch


@pytest.mark.usefixtures('precut_registry')
@pytest.mark.parametrize('ships,stage,channel', [(True,'reserve','started'),(True,'publish','started'),
                                               (False,'off','released')], indirect=['channel'])
def test_live_health_reconciles_independently_of_channel_reader(channel,request,monkeypatch,ships,stage):
    from storage.mobile_store import MobileStore
    _, _, calls = channel
    enroll(channel)
    calls.clear()
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',ships)
    # An OFF reader belongs on its compatible registry, never on a cut pair.
    store = request.getfixturevalue('store') if ships else MobileStore()
    new_pair(store, subject_identity())
    reads, reconciled = [], []
    read = registry.read_links
    def reader(*a,**kw):
        reads.append(len(calls))
        assert ships
        if stage=='reserve' or calls:
            raise ChannelRegistryUnavailable()
        return read(*a,**kw)
    reconcile = mobile_health.reconcile_live_owner
    def live(*a,**kw):
        reconciled.append(True)
        return reconcile(*a,**kw)
    monkeypatch.setattr(registry,'read_links',reader)
    monkeypatch.setattr(mobile_health,'reconcile_live_owner',live)
    assert mobile_health.refresh_health_owner(store) is False
    assert calls == [True] and reconciled == [True]
    assert bool(reads) == ships
    if stage == 'publish':
        assert 0 in reads and 1 in reads


@pytest.mark.parametrize('ships', [False, True])
@pytest.mark.parametrize('entry', ['list','single','bulk'])
@pytest.mark.usefixtures('historical_parent_writer')
def test_settings_registry_failure_is_retryable_only_on_enabled_build(install,monkeypatch,ships,entry):
    registry_of_today()
    pair_health_install(install,monkeypatch)
    owner, _, _ = phone(install,'owner-a')
    _, _, target = phone(install,'owner-b')
    browser = client(owner)
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',ships)
    calls = []
    def unavailable(*a,**kw):
        calls.append(True)
        raise ChannelRegistryUnavailable()
    monkeypatch.setattr(registry,'read_links',unavailable)
    response = (browser.get('/api/devices', base_url=ORIGIN) if entry=='list' else
                sign_out(browser,'sign-out-others' if entry=='bulk' else target+'/sign-out'))
    assert response.status_code == (503 if ships else 200), response.get_json()
    if ships:
        assert calls == [True] and response.get_json() == {'error':'instance_eligibility_unavailable'}
        # No partial sign-out commits: the same signed installation is still listed.
        monkeypatch.setattr(device_channel_release,'SHIPS_V1',False)
        assert any(r['id']==target for r in browser.get('/api/devices',base_url=ORIGIN).get_json()['mine'])
    else:
        assert calls == []


@pytest.mark.parametrize('event', ['revoke', 'rotate'])
def test_rotation_preflight_pins_snapshot_and_writer_rechecks(channel,monkeypatch,event):
    import time
    from core.handlers import devices
    from storage.db import get_cached_sqlite_engine
    from tests.test_device_channel_service import candidate
    cfg, viewer, _ = channel
    original, _ = enroll(channel)
    token, challenge = candidate()
    instance = cfg.remote_access.vibe_cloud.instance_id
    code = devices.issue_link(viewer, instance, {'challenge':challenge,'mode':'rotate'})['code']
    known, commits = registry.known_device, []
    def after_auth(conn, *args, **kwargs):
        row = known(conn, *args, **kwargs)
        if not commits:
            assert conn.connection.driver_connection.in_transaction
            commits.append(event)
            with write(get_cached_sqlite_engine()) as other:
                if event == 'revoke':
                    registry.revoke(other, registry.links.c.device_id==row['device_id'], int(time.time()))
                else:
                    owner = registry.Owner(row['binding'], instance, row['subject'], row['pairing_epoch'])
                    registry.redeem(other,owner,code,token,original,int(time.time()))
        return row
    monkeypatch.setattr(registry,'known_device',after_auth)
    with pytest.raises(MobileError) as denied:
        devices.redeem_link({'code':code,'credential':token},original)
    assert (denied.value.status, denied.value.code) == (401,'device_unauthorized') and commits == [event]
    if event == 'rotate':
        with get_cached_sqlite_engine().connect() as db:
            assert known(db,token,int(time.time()))['device_id'] == 'phone'


@pytest.mark.parametrize('failure', ['checkout', 'open', 'busy'])
@pytest.mark.parametrize('entry', ['single', 'bulk', 'schedule'])
def test_settings_writer_entry_failure_is_not_acknowledged(install,monkeypatch,entry,failure):
    from contextlib import contextmanager
    import sqlite3
    from types import SimpleNamespace
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    from storage.db import get_cached_sqlite_engine
    from tests.ui_server_test_helpers import csrf_headers
    pair_health_install(install,monkeypatch)
    owner, _, _ = phone(install,'owner-a')
    _, _, target = phone(install,'owner-b')
    browser = client(owner)
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    attempts = []
    @contextmanager
    def enter():
        attempts.append(True)
        if failure == 'checkout':
            raise PoolTimeout('checkout detail must stay private')
        if failure == 'open':
            raise sqlite3.OperationalError('open detail must stay private')
        with write(get_cached_sqlite_engine()) as holder, get_cached_sqlite_engine().begin() as conn:
            assert holder.connection.driver_connection is not conn.connection.driver_connection
            conn.exec_driver_sql('PRAGMA busy_timeout=0')
            yield conn  # real competing writer: the boundary's BEGIN IMMEDIATE fails
    monkeypatch.setattr(registry,'get_cached_sqlite_engine',lambda *_a, **_kw: SimpleNamespace(begin=enter))
    if entry == 'schedule':
        response = browser.put('/api/devices/'+target+'/schedule', json={'on':False}, base_url=ORIGIN,
                               headers=csrf_headers(browser,ORIGIN))
    else:
        response = sign_out(browser,'sign-out-others' if entry == 'bulk' else target+'/sign-out')
    assert attempts == [True] and response.status_code == 503
    assert response.get_json() == {'error':'instance_eligibility_unavailable'}
    assert any(r['id']==target for r in browser.get('/api/devices',base_url=ORIGIN).get_json()['mine'])


def test_settings_writer_leaves_operation_errors_unchanged(engine):
    import sqlite3
    error = sqlite3.OperationalError('operation, not checkout')
    with pytest.raises(sqlite3.OperationalError) as raised, registry.settings_writer() as conn:
        assert conn.connection.driver_connection.in_transaction
        raise error
    assert raised.value is error


@pytest.mark.parametrize('cancel',[False, True])
def test_poll_signal_does_not_need_a_spare_executor_worker(monkeypatch, cancel, serving_device_origin):
    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        started, notified = asyncio.Event(), asyncio.Event()
        release = Event()
        class Attached(device_schedule.PollAttachment):
            def signal(self):
                super().signal()
                loop.call_soon_threadsafe(notified.set)
        monkeypatch.setattr(device_schedule,'PollAttachment',Attached)
        class Request:
            async def receive(self):
                await started.wait()
                if cancel:
                    await asyncio.Future()
                return {'type':'http.disconnect'}
        # Cancelling the ASGI task need not join the already-running poll thread.
        observed = loop.create_future()
        from storage.device_cutover import open_paired_source
        def poll(*_, detached, open_source, recheck):
            assert open_source is open_paired_source
            loop.call_soon_threadsafe(started.set)
            assert release.wait(4)
            loop.call_soon_threadsafe(observed.set_result, detached.is_set())
        from vibe.ui_server import device_listener_ticket
        ticket = await device_listener_ticket()
        assert ticket and ticket[2] == serving_device_origin
        task = asyncio.create_task(routes._attached_claim(Request(),poll,None,{},open_source=open_paired_source, ticket=ticket))
        await asyncio.wait_for(started.wait(), ASYNC_WAIT_TIMEOUT_SECONDS)
        if cancel:
            task.cancel()
        try:
            await asyncio.wait_for(notified.wait(), ASYNC_WAIT_TIMEOUT_SECONDS)
        finally:
            release.set()
            await asyncio.gather(task,return_exceptions=True)
        assert await asyncio.wait_for(observed, ASYNC_WAIT_TIMEOUT_SECONDS) is True
    asyncio.run(exercise())
