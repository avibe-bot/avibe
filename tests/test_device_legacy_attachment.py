"""Released claims can follow an installation, not a display name or a later description."""
from dataclasses import replace
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect

from core import device_channel_release, inbox_events
from core.handlers import device_schedule as schedule, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_legacy_attach as attach, device_registry
from storage.db import get_cached_sqlite_engine
from storage.models import metadata, remote_device_passkey_asks, remote_device_passkeys, remote_known_devices, remote_new_device_mails
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_device_channel_registry import OWNER, write
from tests.test_device_channel_service import candidate
from tests.test_device_legacy_cut import released_home
from vibe.authorization import AuthorizationContext


def registry_of_today(engine=None):
    """The home stands at the cut, and these units write through the registry of today: with what 0165 and 0170 add."""
    with (engine or get_cached_sqlite_engine()).begin() as conn:
        metadata.create_all(conn, tables=[remote_known_devices, remote_new_device_mails, remote_device_passkeys, remote_device_passkey_asks])
        if 'detail' not in {column['name'] for column in inspect(conn).get_columns('device_activity_events')}:
            conn.exec_driver_sql('ALTER TABLE device_activity_events ADD COLUMN detail TEXT')


def signin(sid, now, *, installation=None, previous=None):
    identity = dict(browser_session_id=sid,sub=OWNER.subject,email='owner@example.invalid',auth_time=now,exp=now+2000)
    result = device_registry.record_session(OWNER.binding,identity,'owner',dict(kind='iphone_app'),
                                            now=now,expires_at=now+4000,fresh=True,previous=previous)
    if installation:
        describe(sid, installation, now)
    return result


def describe(sid, installation, now):
    assert device_registry.describe_self(OWNER.binding,OWNER.subject,sid,dict(installation_id=installation,
                    kind='iphone_app',display_name='Shared name',schedule_alias='ledger'),now) == 200


def link(engine, sid, now, *, owner=OWNER):
    raw, challenge = candidate()
    with write(engine) as reg:
        code = links.issue(reg,owner,owner.subject,sid,now,challenge=challenge)['code']
    with write(engine) as reg:
        return links.redeem(reg,owner,code,raw,None,now)


@pytest.mark.parametrize('path', ['renew','sign_out','push_only_sign_out','reinstall','promotion_after_seal','keep_installation','claim-after-return','pruned-return'])
def test_first_epoch_only_after_proved_continuity(tmp_path, monkeypatch, seal_home, path):
    opts = ['--session-only'] if path=='promotion_after_seal' else []
    if path in ('claim-after-return','pruned-return'):
        opts = ['--'+path]
    released_home(tmp_path,'v3.2.9',monkeypatch,'released_schedule_items.py',*opts)
    source = seal_home()
    registry_of_today()
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    engine, now = get_cached_sqlite_engine(), int(time.time())
    if path=='promotion_after_seal':
        describe('signed','first',now)
    attach.prepare(source,engine,now)
    if path=='renew':
        prior = dict(sid='signed',binding=OWNER.binding,subject=OWNER.subject,auth_time=now-1,
                     valid_until=now+2000,cap=now+4000)
        assert signin('returning',now,previous=prior)[0]=='signed'
    elif path=='sign_out':
        with write(engine) as reg:
            device_registry.revoke_sid(reg,'signed',now+4000,now)
        signin('returning',now,installation='first')
    elif path == 'push_only_sign_out':
        from storage import web_push_service
        identity = dict(browser_session_id='signed', sub=OWNER.subject, _device_binding=OWNER.binding)
        with engine.begin() as reg:
            assert device_registry.begin_push_change(reg, identity, now=now)
            sub = web_push_service.upsert_subscription(reg, user_key='remote:'+OWNER.subject, device_id='phone-push',
                    payload={'endpoint':'https://example.invalid/first', 'keys':{'auth':'fixture','p256dh':'fixture'}})
            device_registry.attach_push(reg, identity, sub)
            web_push_service.upsert_subscription(reg, user_key='remote:'+OWNER.subject, device_id='unattributed',
                    payload={'endpoint':'https://example.invalid/unattributed', 'keys':{'auth':'fixture','p256dh':'fixture'}})
        now += 5000  # both the released browser cookie and registry session have expired
        signin('settings',now,installation='settings-device')
        def devices_in_settings():
            return device_registry.list_devices(OWNER.binding,OWNER.subject,owner=True,caller='settings',now=now)
        visible = [d for d in devices_in_settings() if d['push_only']]
        phone, = [d['id'] for d in visible if d['account'] and d['account']['subject'] == OWNER.subject]
        unattributed, = [d['id'] for d in visible if not d['account']]
        for selected in (unattributed, phone):
            ids, live_count, _, _ = device_registry.sign_out(OWNER.binding,OWNER.subject,owner=True,
                    caller='settings',device_id=selected,now=now,lifetime=4000)
            assert not ids and live_count == 0
            assert selected not in {d['id'] for d in devices_in_settings()}
            with engine.connect() as reg:
                # Only the actual installation/account gets a fence; no identity is guessed for the bucket.
                assert attach._get(reg,attach._key('detached',OWNER.binding,None,unattributed)) is None
                assert attach._get(reg,attach._key('detached',OWNER.binding,OWNER.subject,unattributed)) is None
                assert bool(attach._get(reg,attach._key('detached',OWNER.binding,OWNER.subject,phone))) == (selected == phone)
        signin('returning',now+1,installation='first')
        now += 1
    elif path == 'keep_installation':
        signin('sibling',now,installation='first')
        device_registry.sign_out(OWNER.binding,OWNER.subject,owner=True,caller='signed',device_id=None,now=now,lifetime=4000)
    elif path=='reinstall':
        signin('returning',now,installation='replacement')
    if path=='renew':
        # Another signed installation on another instance is not the heir,
        # even with the very same alias and display name.
        signin('other',now,installation='replacement')
        other = replace(OWNER,instance='other-instance')
        foreign = link(engine,'other',now,owner=other)
        with write(engine) as reg:
            assert attach._get(reg,attach._key('epoch',foreign['link_epoch'])) is None
    sid = ('signed' if path in ('promotion_after_seal','keep_installation','claim-after-return') else
           'returned' if path=='pruned-return' else 'returning')
    actual=link(engine,sid,now)
    inherited = path in ('renew','keep_installation','claim-after-return','pruned-return')
    with write(engine) as reg:
        assert bool(attach._get(reg,attach._key('epoch',actual['link_epoch']))) is inherited
        if path == 'push_only_sign_out':
            from storage import device_request_store as queue
            assert actual['device_id'] == phone
            row, = links.read_links(reg, links.links.c.epoch == actual['link_epoch'], now)
            with source.mobile_store().transaction() as private:
                attach.publish(reg, private, OWNER, row, now)
                assert queue.items(private, schedule._target(row), 'alarm', now) == []
        if inherited:
            from storage import device_request_store as queue
            row, = links.read_links(reg, links.links.c.epoch == actual['link_epoch'], now)
            target = schedule._target(row)
            with source.mobile_store().transaction() as private:
                attach.publish(reg, private, OWNER, row, now)
                assert {i['id'] for i in queue.items(private,target,'alarm',now)} == {'a','b'}
                if path == 'pruned-return':
                    cancel,_ = queue.cancel_item(private,target,'alarm','a','source',now)
                    claim, = queue.claim(private,target,now,allow_create=False,exclude=[],allowed=lambda _:True)['requests']
                    payload = {k:claim[k] for k in ('id','item_id','generation','operation','lease_token')}
                    payload['receipt'] = dict(contract=1,requestId=cancel['id'],operationId='a',kind='alarm',state='failed',
                        systemIdentifier=None,fireAt=None,timeZone=None,authorization='authorized',error={'code':'item_not_found','message':'missing'})
                    req,receipt,state,reason = schedule._result_evidence(private,row,payload)
                    assert reason == 'item_not_managed'
                    queue.settle(private,req,receipt=receipt,state=state,reason=reason,now=now)
                    assert [i['id'] for i in queue.items(private,target,'alarm',now)] == ['b']
    with source.mobile_store().transaction(read_only=True) as db:
        assert db.execute("SELECT outcome FROM channel_legacy_items WHERE id='a'").fetchone()[0] == (
            'quarantine' if path=='promotion_after_seal' else 'staged')


@pytest.mark.parametrize('first', ['create','cancel','show','mixed','quarantine','empty'])
def test_first_foreground_operation_serializes_publication(tmp_path, monkeypatch, seal_home, first):
    opts = {'mixed':['--mixed'], 'quarantine':['--session-only'], 'empty':['--empty']}.get(first, [])
    released_home(tmp_path,'v3.2.9',monkeypatch,'released_schedule_items.py',*opts)
    from config.v2_config import V2Config
    V2Config.default().save()  # configuration of the disposable predecessor, never the desktop's
    src = seal_home()
    registry_of_today()
    engine,now=get_cached_sqlite_engine(),int(time.time())
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    monkeypatch.setattr(inbox_events,'is_controller_process',lambda: True)
    attach.prepare(src, engine, now)
    if first == 'quarantine':
        describe('signed','first',now)
    linked=link(engine,'signed',now)
    did=linked['device_id']
    with write(engine) as reg:
        reg.execute(links.links.update().where(links.links.c.device_id==did).values(manifest=json.dumps(dict(
            contract=1,app_version='1',os_version='1',timezone='UTC',capabilities={'alarm':'authorized'}))))
    # Supply the isolated account observation; let each serving caller select its source.
    scope=OWNER.instance,OWNER.binding,OWNER.pairing_epoch
    monkeypatch.setattr(devices,'_scope',lambda _:scope)
    proof=SimpleNamespace(instance_id=scope[0],binding=scope[1],pairing_epoch=scope[2],owner_subject=OWNER.subject,
                          age_seconds=0,decision_wall=lambda *,wall,elapsed:wall())
    monkeypatch.setattr(schedule,'mobile_read_proof',SimpleNamespace(prepare_schedule_proof=lambda:True,
                        validate_schedule_proof_locked=lambda cfg,reg:proof if reg.connection.driver_connection.in_transaction else None))
    ctx=schedule.Invocation('source',AuthorizationContext(instance_role='owner'))
    if first in ('empty','quarantine'):
        def uninitialized():
            with engine.connect() as reg:
                assert schedule._incarnation(reg) is None
            store = src.existing_store()
            assert (store is None) is (first == 'empty')
            if store:
                with store.transaction(read_only=True) as db:
                    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='channel_identity'").fetchone()
        uninitialized()
        assert schedule.list_items(ctx,'alarm',device=did) == {'items':[]}
        for action,reason in [(lambda:schedule.show_request(ctx,'a'),'request_not_found'),
                              (lambda:schedule.cancel_item(ctx,'alarm','a'),'item_not_found')]:
            with pytest.raises(MobileError,match=reason) as exc:
                action()
            assert exc.value.status == 404
        with pytest.raises(MobileError,match='fire_time_in_past'):
            devices.create_request(ctx,'alarm.create',dict(at='2020-01-01T00:00:00Z',title='Not admitted'),device=did)
        uninitialized()
        manifest = src.baseline/'manifest'
        missing = manifest.with_name('held-manifest')
        manifest.rename(missing)
        try:
            with pytest.raises(MobileError,match='private_storage_unavailable'):
                schedule.list_items(ctx,'alarm',device=did)
        finally:
            missing.rename(manifest)
        uninitialized()
        return
    store=src.mobile_store()
    if first == 'mixed':
        with store.transaction() as db:
            assert {r[0] for r in db.execute("SELECT id FROM channel_legacy_items WHERE outcome='quarantine'")} >= {
                'a-bad-title','a-bad-receipt','a-bad-id','bad-seal'}
            db.execute("UPDATE channel_legacy_items SET args=CAST(X'FF' AS TEXT) WHERE id='bad-publication'")
        listed = schedule.list_items(ctx,'alarm')['items']
        assert {i['id']:i['title'] for i in listed} == {'a':'Buy eggs\nand\tmilk','b':'Shared'}
        with pytest.raises(MobileError):
            devices.create_request(ctx,'alarm.create',dict(title='Buy eggs\nand\tmilk',at=listed[0]['fire_at']),device=did)
        for key in ('a','b'):
            assert schedule.cancel_item(ctx,'alarm',key)['request']['operation']=='alarm.cancel'
        with store.transaction(read_only=True) as db:
            assert db.execute("SELECT publication FROM channel_legacy_items WHERE id='bad-publication'").fetchone()[0]=='quarantine'
        return
    with store.transaction(read_only=True) as db:
        args=json.loads(db.execute("SELECT args FROM channel_legacy_items WHERE id='a'").fetchone()[0])
    def command():
        if first=='create':
            return devices.create_request(ctx,'alarm.create',dict(title=args['title'],at=args['fire_at']),device=did)
        if first=='show':
            return schedule.show_request(ctx,'a')
        return schedule.cancel_item(ctx,'alarm','a')
    with monkeypatch.context() as patch:
        publish=attach.publish
        def interrupted(*arguments):
            publish(*arguments)
            raise MobileError('private_storage_unavailable',503)
        patch.setattr(attach,'publish',interrupted)
        with pytest.raises(MobileError,match='private_storage_unavailable'):
            command()
        with store.transaction(read_only=True) as db:
            for table in ('channel_requests','channel_items','channel_legacy_publications'):
                assert not db.execute(f'SELECT 1 FROM {table}').fetchone()
    # Losing paired-file evidence must not take the released fallback or enqueue.
    manifest = src.baseline / 'manifest'
    saved = manifest.with_name('held-manifest')
    manifest.rename(saved)
    try:
        with pytest.raises(MobileError, match='private_storage_unavailable') as refused:
            command()
        assert refused.value.status == 503
    finally:
        saved.rename(manifest)
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM channel_requests').fetchone()
        assert not db.execute('SELECT 1 FROM channel_legacy_publications').fetchone()
    result=command()['request']
    if first=='cancel':
        assert result['operation']=='alarm.cancel'
    else:
        assert (result['id'],result['state'])==('a','done')
    with store.transaction(read_only=True) as db:
        assert {tuple(r) for r in db.execute('SELECT id,legacy_identifier FROM channel_items')}=={('a','os-a'),('b','os-b')}
        assert [r[0] for r in db.execute('SELECT operation FROM channel_requests')]==(['alarm.cancel'] if first=='cancel' else [])
