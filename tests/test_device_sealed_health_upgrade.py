"""Only first *work*, not linking, may initialize a sealed Health-only home.

The released writer makes the predecessor rows and associations. This test supplies
S3's explicit store selection; it does not install a queue, grant, or owner stamp.
"""
from functools import partial
import json

import pytest

from config.v2_config import V2Config
from core import device_channel_release
from core.handlers import device_schedule as schedule, devices, device_health_service as health, device_health_transaction as tx
from core.mobile_health_contract import MobileError
from storage import device_health_source as sources
from storage import device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_channel_schedule_flow import create as create_alarm
from tests.test_device_health_cleanup import pair_health_install, phone
from tests.test_device_health_consent import Phone
from tests.test_device_health_release_compat import run_phone, source as released_source
from tests.test_device_cutover import main_seal, service, verified  # noqa: F401
from vibe.authorization import AuthorizationContext


@pytest.mark.parametrize('tag,phase', [('v3.2.9','pair-local'),('gh-v3.2.10rc4','pair-ended')])
@pytest.mark.parametrize('first', ['alarm','health'])
def test_first_private_work_without_an_index(tmp_path, monkeypatch, tag, phase, first, request):
    legacy = pytest.importorskip('storage.device_legacy_attach', reason='composed upgrade case requires S1b')
    from storage import device_legacy_health as index
    from core import inbox_events
    producer, home = tmp_path/'producer', tmp_path/'released-home'
    producer.mkdir(); home.mkdir(mode=0o700)
    run_phone(released_source(tag, producer),home,phase)
    old = json.loads((home/'phone.json').read_text())
    monkeypatch.setenv('AVIBE_HOME',str(home/'instance'))
    monkeypatch.setattr(inbox_events,'is_controller_process',lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID',raising=False)
    ensure_sqlite_state()
    config = V2Config.load()
    pair_health_install(config,monkeypatch)
    _, viewer, did = phone(config,'replacement-installation')
    who = AuthorizationContext(is_remote=True,subject=viewer[1],instance_id=config.remote_access.vibe_cloud.instance_id,
                               instance_kind='personal',instance_role='owner')
    p = Phone(viewer,did,who)
    ctx = schedule.Invocation(None,who)
    engine = get_cached_sqlite_engine()
    with request.getfixturevalue('service'):
        main_seal()
        paired = verified()
        guard_released_calls(monkeypatch)
        monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
        # Wire the real serving resolver at the admitted seams, as the switch will do.
        monkeypatch.setattr(schedule,'_release',partial(schedule._release,open_source=cut.open_paired_source))
        prepare, writer = health._prepare, tx.private_writer
        monkeypatch.setattr(health,'_prepare',lambda reg,*a,**kw: prepare(reg,*a,**{**kw,'source':cut.open_paired_source(reg)}))
        monkeypatch.setattr(tx,'private_writer',lambda reg,*a,**kw: writer(reg,*a,**kw,source=cut.open_paired_source(reg)))
        legacy.prepare(paired, engine, 1)
        with devices._live_transaction() as (reg, owner, _now, _start):
            assert not index.index_health(paired, reg, owner)
            assert schedule._incarnation(reg) is None and sources.slot(reg, owner) is None
        def before_work():
            with paired.mobile_store().transaction(read_only=True) as db:
                assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE 'channel_%'").fetchone()
                rows = list(db.execute('SELECT id,revoked_at,owner_subject FROM devices'))
                assert len(rows) == 1 and rows[0]['id'] == old['device_id']
                assert (rows[0]['revoked_at'] is None) == (phase == 'pair-local')
                if phase == 'pair-local':
                    assert rows[0]['owner_subject'] is None
                return [tuple(row) for row in db.execute('SELECT device_id,metric,day,item FROM health_days')]
        days = before_work()
        assert days
        if phase == 'pair-local':
            values = health.read(ctx,['steps'],start='2026-11-17',end='2026-11-17',open_source=cut.open_paired_source)
            assert values['metrics']['steps']['items'][0]['value'] == {'count':987654321}
        else:
            with pytest.raises(MobileError,match='not_connected'):
                health.read(ctx,['steps'],period='today',open_source=cut.open_paired_source)
        raw, code = p.admission()
        linked = devices.redeem_link({'code':code,'credential':raw},None)
        p.token,p.epoch = raw,linked['link_epoch']
        manifest = devices.report_manifest(raw,dict(contract=1,app_version='1',os_version='1',timezone='UTC',
                                                    capabilities={'health':'available','alarm':'authorized'}))
        assert linked['device_id']==did and 'grant_id' not in manifest and before_work()==days
        def connect():
            result = devices.create_request(ctx,'health.connect',{},device=did)['request']
            claim = p.claim(result['id'])
            approval = p.approve(claim,['steps'])
            if phase == 'pair-local' and first == 'health':
                # Change the incumbent generation after its sheet was approved. Even the
                # same private ID must not let yesterday's approval displace today's producer.
                from tests.test_device_sealed_health_adopt import private_digest
                store = paired.mobile_store()
                with store.transaction() as db:
                    db.execute('UPDATE devices SET credential_hash=? WHERE id=?',('a'*64,old['device_id']))
                frozen = private_digest(store)
                with pytest.raises(MobileError,match='source_changed'):
                    p.consume(claim,['steps'],approval)
                assert private_digest(store) == frozen
                with devices._live_transaction() as (reg,owner,now,_):
                    assert sources.slot(reg,owner) is None
                with tx.live_writer() as w:
                    refreshed = w.display_connect(raw,claim)
                assert refreshed['display_id'] != claim['display_id'] and refreshed['lease_token'] != claim['lease_token']
                claim = refreshed
                approval = p.approve(claim,['steps'])
            grant = p.consume(claim,['steps'],approval)
            assert p.upload(grant,1,['steps'])['accepted_seq'] == 1
            return grant
        if first=='alarm':
            assert create_alarm(ctx)['state'] == 'waiting_for_device'
        grant = connect()
        if first=='health':
            assert create_alarm(ctx)['state'] == 'waiting_for_device'
        with devices._live_transaction() as (reg,owner,now,_):
            assert schedule._incarnation(reg) is not None
            current = sources.current(reg,owner,now).grant
            assert current.id==grant and current.mobile != old['device_id']
            with paired.mobile_store().transaction(read_only=True) as db:
                assert db.execute('SELECT revoked_at FROM devices WHERE id=?',(old['device_id'],)).fetchone()[0]
                assert [tuple(r) for r in db.execute('SELECT device_id,metric,day,item FROM health_days WHERE device_id=?',
                                                     (old['device_id'],))] == days
