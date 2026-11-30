"""Released claims can follow an installation, not a display name or a later description."""
from dataclasses import replace
from functools import partial
import json
import time
from types import SimpleNamespace

import pytest

from core import device_channel_release, inbox_events
from core.handlers import device_health_commands, device_schedule as schedule, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_cutover, device_legacy_attach as attach, device_registry
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_device_channel_registry import OWNER, write
from tests.test_device_channel_service import candidate
from tests.test_device_legacy_cut import released_home
from vibe.authorization import AuthorizationContext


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


@pytest.mark.parametrize('path', ['renew','sign_out','reinstall','promotion_after_seal'])
def test_first_epoch_only_after_proved_continuity(tmp_path, monkeypatch, seal_home, path):
    opts = ['--session-only'] if path=='promotion_after_seal' else []
    released_home(tmp_path,'v3.2.9',monkeypatch,'released_schedule_items.py',*opts)
    source = seal_home()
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
    actual=link(engine,'signed' if path=='promotion_after_seal' else 'returning',now)
    with write(engine) as reg:
        assert bool(attach._get(reg,attach._key('epoch',actual['link_epoch']))) is (path=='renew')
    with source.mobile_store().transaction(read_only=True) as db:
        assert db.execute("SELECT outcome FROM channel_legacy_items WHERE id='a'").fetchone()[0] == (
            'quarantine' if path=='promotion_after_seal' else 'staged')


@pytest.mark.parametrize('first', ['create','cancel','show'])
def test_first_foreground_operation_serializes_publication(tmp_path, monkeypatch, seal_home, first):
    released_home(tmp_path,'v3.2.9',monkeypatch)
    from config.v2_config import V2Config
    V2Config.default().save()  # configuration of the disposable predecessor, never the desktop's
    src = seal_home()
    engine,now=get_cached_sqlite_engine(),int(time.time())
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    monkeypatch.setattr(inbox_events,'is_controller_process',lambda: True)
    attach.prepare(src, engine, now)
    linked=link(engine,'signed',now)
    did=linked['device_id']
    with write(engine) as reg:
        reg.execute(links.links.update().where(links.links.c.device_id==did).values(manifest=json.dumps(dict(
            contract=1,app_version='1',os_version='1',timezone='UTC',capabilities={'alarm':'authorized'}))))
    # Supply the isolated account observation and S3's opener choice; keep the
    # real registry/Session checks, paired handle, private transaction and command.
    scope=OWNER.instance,OWNER.binding,OWNER.pairing_epoch
    monkeypatch.setattr(devices,'_scope',lambda _:scope)
    proof=SimpleNamespace(instance_id=scope[0],binding=scope[1],pairing_epoch=scope[2],owner_subject=OWNER.subject,
                          age_seconds=0,decision_wall=lambda *,wall,elapsed:wall())
    monkeypatch.setattr(schedule,'mobile_read_proof',SimpleNamespace(prepare_schedule_proof=lambda:True,
                        validate_schedule_proof_locked=lambda cfg,reg:proof if reg.connection.driver_connection.in_transaction else None))
    monkeypatch.setattr(schedule,'_release',partial(schedule._release,open_source=device_cutover.open_paired_source))
    monkeypatch.setattr(device_health_commands,'request_hint',partial(device_health_commands.request_hint,open_source=device_cutover.open_paired_source))
    ctx=schedule.Invocation('source',AuthorizationContext(instance_role='owner'))
    store=src.mobile_store()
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
