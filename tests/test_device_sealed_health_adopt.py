"""An actual v3.2.9 producer keeps its values and upload sequence without a consent prompt."""
from contextlib import closing
import hashlib
import json
import sqlite3

import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from tests.fixtures.device_serving_origin import paired_http_client
from core.handlers import devices, device_schedule as schedule, device_health_service as health
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_cutover as cut
from storage import mobile_health_history as history
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import mobile_store_path
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_channel_service import candidate
from tests.fixtures.device_legacy_upgrade import upgraded_home
from tests.test_device_health_cleanup import pair_health_install, phone
from tests.test_device_health_release_compat import run_phone, source as released_source
from tests.test_device_legacy_attachment import registry_of_today
from tests.fixtures.device_storage.released_health_days import dated_upload
from vibe.authorization import AuthorizationContext


def evidence(db, mid):
    return (tuple(db.execute('SELECT id,owner_subject,metrics,device_seq FROM devices WHERE id=?',(mid,)).fetchone()),
            tuple(tuple(r) for r in db.execute('SELECT metric,day,item,received_at FROM health_days WHERE device_id=? ORDER BY metric,day',(mid,))),
            tuple(tuple(r) for r in db.execute('SELECT metric,synced_at,last_failure FROM metric_sync WHERE device_id=? ORDER BY metric',(mid,))))


def private_digest(store):
    with store.transaction(read_only=True) as db:
        # The comparison includes even a heartbeat, audit or new table on refusal. Don't print private payloads.
        return hashlib.sha256('\n'.join(db.iterdump()).encode()).hexdigest()


@pytest.mark.parametrize('variant', ['pair','pair-signed-null'])
def test_signed_first_link_carries_actual_tagged_receipt(tmp_path,monkeypatch,variant):
    legacy = pytest.importorskip('storage.device_legacy_attach', reason='composed upgrade case requires S1b')
    from storage import device_legacy_notice as notice
    producer, home = tmp_path/'producer', tmp_path/'released'
    producer.mkdir(); home.mkdir(mode=0o700)
    run_phone(released_source('v3.2.9', producer),home,variant)
    old = json.loads((home/'phone.json').read_text()); mid = old['device_id']
    first, second, _ = old['days']
    monkeypatch.setenv('AVIBE_HOME',str(home/'instance'))
    monkeypatch.delenv('AVIBE_SESSION_ID',raising=False)
    with closing(sqlite3.connect(mobile_store_path().as_uri()+'?mode=ro',uri=True)) as raw:
        assert not raw.execute("SELECT 1 FROM sqlite_schema WHERE name='history_owner'").fetchone()
        before = evidence(raw,mid)
        assert before[0][1:] == (None if variant=='pair-signed-null' else 'owner','["steps"]',20)
        assert len(before[1])==1 and before[1][0][1]==first and len(before[2])==1
    from tests.fixtures.registry_positions import parent_writer_context
    with parent_writer_context(monkeypatch, tmp_path / 'adoption', through_cut=True):
        ensure_sqlite_state()
        registry_of_today()
        cfg = V2Config.load(); pair_health_install(cfg,monkeypatch)
        signed, viewer, did = phone(cfg,'test-iphone')
        _, wrong, _ = phone(cfg,'different-install')
        who = AuthorizationContext(is_remote=True,subject=viewer[1],instance_id=cfg.remote_access.vibe_cloud.instance_id,
                                   instance_role='owner',instance_kind='personal',instance_access_source='owner')
        ctx = schedule.Invocation(None,who)
        with upgraded_home() as verified:
            assert verified.private is not None
    # End the sealing lease before the normal service starts over the same home.
    with paired_http_client(monkeypatch, cfg) as native:
        engine=get_cached_sqlite_engine(); store=verified.mobile_store()
        guard_released_calls(monkeypatch, root_erase=True)
        legacy.prepare(verified,engine,0)
        if notice.stage(verified):
            notice.reconcile(verified,engine)
        with engine.connect() as reg:
            assert schedule._incarnation(reg) is None
        new,challenge = candidate()
        owner_code = devices.issue_paired_link(viewer,who.instance_id,{'challenge':challenge})['code']
        # This is a real signed GET of a visible row with both reconcile aliases fatal.
        from tests.test_instance_device_registry import client, listing, ORIGIN
        browser = client(signed)
        def catalog():
            functions = [f for row in listing(browser)['mine'] if row['id'] == did
                         for f in row['functions'] if f['kind'] == 'health']
            assert len(functions) <= 1
            return functions[0] if functions else None
        def audit_count():
            with store.transaction(read_only=True) as db:
                return db.execute("SELECT count(*) FROM accesses WHERE operation='health.read'").fetchone()[0]

        if variant == 'pair':
            assert catalog()['legacy_health_awaiting_adoption'] is True
        else:
            assert catalog() is None
            prior_audits = audit_count()
            with pytest.raises(MobileError) as refused:
                health.read(ctx,['steps'],start=first,end=first,open_source=cut.open_paired_source)
            assert (refused.value.status, refused.value.code) == (503, 'instance_eligibility_unavailable')
            assert audit_count() == prior_audits
        with store.transaction(read_only=True) as db:
            assert evidence(db,mid)==before
            frontier = history.progress(db,mid)
        baseline = private_digest(store)
        from vibe import ui_device_channel_routes as channel
        routes = [('post','pair'), ('post','binding-ticket'), ('put','manifest'), ('put','health/days'),
                  ('post','requests/claim'), ('post',f"requests/{old['request']}/result"), ('delete','health'), ('delete','')]
        for method, suffix in routes:
            refusal = getattr(native,method)('/api/mobile/device/v1/'+suffix,headers={'Authorization':'Bearer '+old['credential']})
            assert (refusal.status_code, refusal.json()) == (426, {'ok':False,'code':'contract_unsupported'})
            assert refusal.headers['Cache-Control']=='no-store'
        assert private_digest(store)==baseline
        with pytest.raises(MobileError, match='unknown_credential'):
            devices.upload_health_days(old['credential'],{'grant_id':'0'*32})
        assert private_digest(store)==baseline
        other,challenge=candidate()
        code = devices.issue_link(wrong,who.instance_id,{'challenge':challenge})['code']
        prior_auth = {'Authorization':'Bearer '+old['credential']}
        denied = native.post(channel.REDEEM_PATH, json={'code':code,'credential':other}, headers=prior_auth)
        assert (denied.status_code, denied.json()['device_channel'], denied.json()['code']) == (401, 1, 'device_unauthorized')
        assert private_digest(store)==baseline
        adopted = native.post(channel.REDEEM_PATH, json={'code':owner_code,'credential':new}, headers=prior_auth)
        assert adopted.status_code == 200 and adopted.json()['device_channel'] == 1 and adopted.json()['device_id'] == did
        auth = {'Authorization':'Bearer '+new}
        # Before manifest/upload: the first signed link itself published the grant.
        # No separate consent code or Health connect request was issued.
        with engine.connect() as reg:
            assert not reg.scalar(select(links.codes.c.kind).where(links.codes.c.kind == 'consent'))
        with store.transaction(read_only=True) as db:
            assert not db.execute("SELECT 1 FROM channel_requests WHERE operation='health.connect'").fetchone()
        reply = native.put(channel.MANIFEST_PATH, headers=auth, json={'contract':1,'app_version':'1','os_version':'1',
                           'timezone':'UTC','capabilities':{'health':'available'}})
        assert reply.status_code == 200
        gid = reply.json()['grant_id']
        with engine.connect() as reg:
            assert list(reg.scalars(select(links.links.c.grant_id).where(links.links.c.grant_id.is_not(None))))==[gid]
        with store.transaction(read_only=True) as db:
            assert evidence(db,mid)==before and history.progress(db,mid)==frontier
            assert db.execute('SELECT count(*) FROM channel_health_proposals WHERE applied=1').fetchone()[0]==1
        def values():
            count=audit_count()
            result=health.read(ctx,['steps'],start=first,end=second,open_source=cut.open_paired_source)
            assert audit_count()==count+1
            return [r['value'] for r in result['metrics']['steps']['items']]
        assert values()==[{'count':987654321},None]
        payload=dated_upload(seq=21,day=second,names=['steps']); payload['items'][0]['value']={'count':42}
        reply = native.put(channel.DAYS_PATH, headers=auth, json=dict(payload,stream='recent',grant_id=gid))
        assert reply.status_code == 200
        ack = reply.json()
        assert (ack['accepted_seq'],ack['grant_id'])==(21,gid)
        assert values()==[{'count':987654321},{'count':42}]
        # A real rotation renews the registry link without a private heartbeat.
        from datetime import datetime, timezone
        import time
        aged = datetime.fromtimestamp(time.time()-links.IDLE-2,timezone.utc).isoformat()
        with store.transaction() as db:
            db.execute('UPDATE devices SET last_seen=? WHERE id=?',(aged,mid))
        rotated,challenge = candidate()
        code = devices.issue_link(viewer,who.instance_id,{'challenge':challenge,'mode':'rotate'})['code']
        rotated_link = devices.redeem_link({'code':code,'credential':rotated},new)
        with engine.connect() as reg:
            current = reg.execute(select(links.links.c.epoch,links.links.c.grant_id,links.links.c.last_seen).where(links.links.c.device_id==did)).one()
        assert (current.epoch,current.grant_id)==(rotated_link['link_epoch'],gid)
        assert health.status(ctx,open_source=cut.open_paired_source)['connected']
        assert catalog()['data']==['steps']
        detail = browser.get('/api/devices/'+did+'/health',base_url=ORIGIN)
        assert detail.status_code == 200 and detail.get_json()['function']['data']==['steps']
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT last_seen FROM devices WHERE id=?',(mid,)).fetchone()[0] == aged
        # Exercise both paths, not merely a successful read while the optional cache is empty.
        from core.handlers import mobile_health
        from storage import mobile_read_proof as proof
        mobile_health.maintenance_pass(None, check_eligibility=True, open_source=cut.open_paired_source)
        assert proof._slot()['health']['device'] == mid
        with monkeypatch.context() as patch:
            patch.setattr(devices, '_live_transaction', lambda *a,**kw:pytest.fail('cache hit fell back to live'))
            assert values()==[{'count':987654321},{'count':42}]
        proof._path().unlink()
        # A successful staged reduction is not authority to append an audit. Deny the
        # proposal read only inside the actual release snapshot and check for rollback.
        from storage.mobile_store import MobileStore
        release_snapshot = MobileStore._release_snapshot
        denied = []
        def final_snapshot(db, version, admission):
            def fail_proposal(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and table == 'channel_health_proposals' and column == 'applied':
                    denied.append(True)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(fail_proposal)
            try:
                return release_snapshot(db,version,admission)
            finally:
                db.set_authorizer(None)
        before_refusal = private_digest(store)
        with monkeypatch.context() as patch:
            patch.setattr(MobileStore,'_release_snapshot',staticmethod(final_snapshot))
            with pytest.raises(MobileError,match='private_storage_unavailable'):
                values()
        assert denied and private_digest(store) == before_refusal
        assert values()==[{'count':987654321},{'count':42}]
        # Conversely, private freshness cannot revive a genuinely idle registry link.
        # Restore only the fixture clocks before exercising the two later end paths.
        with store.transaction() as db:
            db.execute('UPDATE devices SET last_seen=? WHERE id=?',(datetime.now(timezone.utc).isoformat(),mid))
        with engine.begin() as reg:
            reg.execute(links.links.update().where(links.links.c.device_id == did).values(last_seen=int(time.time())-links.IDLE-1))
        frozen = private_digest(store)
        with pytest.raises(MobileError,match='not_connected'):
            values()
        assert private_digest(store) == frozen
        with engine.begin() as reg:
            reg.execute(links.links.update().where(links.links.c.device_id == did).values(last_seen=current.last_seen))
        with store.transaction(read_only=True) as db:
            saved = evidence(db,mid)[1]
        if variant == 'pair':
            assert health.disconnect(ctx, device=did, open_source=cut.open_paired_source)['disconnected']
        else:
            from core.handlers import device_schedule_recovery as recovery
            from storage import device_health_retirement as retire
            # Commit only the main revocation. The actual worker must finish this
            # grant's journal, without an interactive caller or a released writer.
            with devices._live_transaction() as (reg,owner,now,_):
                links.revoke(reg,links.links.c.grant_id == gid,now)
                assert retire.cleanup_due(reg)
            with store.transaction(read_only=True) as db:
                assert db.execute('SELECT revoked_at FROM devices WHERE id=?',(mid,)).fetchone()[0] is None
            recovery.recover_paired(None)
            with engine.connect() as reg:
                assert not retire.cleanup_due(reg)
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT revoked_at FROM devices WHERE id=?',(mid,)).fetchone()[0]
            assert evidence(db,mid)[1] == saved
        with pytest.raises(MobileError,match='not_connected'):
            health.read(ctx,['steps'],period='today',open_source=cut.open_paired_source)
        assert health.erase(ctx,open_source=cut.open_paired_source)=={'purged':True}
        with store.transaction(read_only=True) as db:
            assert evidence(db,mid)[1] == () and evidence(db,mid)[0][-1] == 0
