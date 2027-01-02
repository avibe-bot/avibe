"""Only first *work*, not linking, may initialize a sealed Health-only home.

The released writer makes the predecessor rows and associations. This test supplies
S3's explicit store selection; it does not install a queue, grant, or owner stamp.
"""
import json

import pytest

from config.v2_config import V2Config
from core.handlers import device_schedule as schedule, devices, device_health_service as health, device_health_transaction as tx
from core.mobile_health_contract import MobileError
from storage import device_health_source as sources
from storage import device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.fixtures.registry_positions import parent_writer_context
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_channel_schedule_flow import create as create_alarm
from tests.test_device_health_cleanup import pair_health_install, phone
from tests.test_device_health_consent import Phone
from tests.test_device_health_release_compat import run_phone, source as released_source
from tests.test_device_legacy_attachment import registry_of_today
from tests.fixtures.device_serving_origin import serving_paired_origin
from vibe.authorization import AuthorizationContext


@pytest.mark.parametrize('tag,phase,first', [
    (tag,phase,first) for tag,phase in [('v3.2.9','pair-local'),('gh-v3.2.10rc4','pair-ended')]
    for first in ('alarm','health')
] + [('v3.2.9',phase,'health') for phase in ('restored','expired','pair-local-other-email')])
def test_first_private_work_without_an_index(tmp_path, monkeypatch, tag, phase, first):
    from storage import device_legacy_health as index
    from core import inbox_events
    producer, home = tmp_path/'producer', tmp_path/'released-home'
    producer.mkdir(); home.mkdir(mode=0o700)
    historical_intent = phase in ('restored','expired')
    run_phone(released_source(tag, producer),home,'pair' if historical_intent else phase)
    email_matches = phase != 'pair-local-other-email'
    if not email_matches:
        phase = 'pair-local'
    old = json.loads((home/'phone.json').read_text())
    monkeypatch.setenv('AVIBE_HOME',str(home/'instance'))
    monkeypatch.setattr(inbox_events,'is_controller_process',lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID',raising=False)
    with parent_writer_context(monkeypatch, tmp_path):
        ensure_sqlite_state()
        registry_of_today()
        config = V2Config.load()
        pair_health_install(config,monkeypatch)
        if historical_intent:
            # Before either seal: use the released host sign-out and real owner-check
            # worker. Both outcomes end the check, not the private enrollment.
            import time
            from sqlalchemy import select
            from storage import device_health_owner_checks as checks, mobile_read_proof as proof
            from tests.test_instance_device_registry import sign_out
            from vibe import ui_server
            _,_,original = phone(config,'test-iphone')
            response = sign_out(ui_server.app.test_client(), original+'/sign-out','http://127.0.0.1:5123')
            assert response.status_code == 200 and response.get_json()['health_cleanup_pending']
            engine = get_cached_sqlite_engine()
            with engine.begin() as reg:
                assert proof._pending(reg,old['device_id']) and proof._intent_generation(reg,old['device_id']) != 'initial'
                if phase == 'expired':
                    reg.execute(checks.checks.update().where(checks.checks.c.mobile_id == old['device_id']).values(expires_at=int(time.time())-1))
            if phase == 'restored':
                assert phone(config,'test-iphone')[2] == original
            assert checks.run_once(lambda:config)
            with engine.connect() as reg:
                assert not reg.scalar(select(checks.checks.c.operation)) and not proof._pending(reg,old['device_id'])
            _,returning,_ = phone(config,'test-iphone')
        cookie, viewer, did = phone(config,'replacement-installation')
    who = AuthorizationContext(is_remote=True,subject=viewer[1],instance_id=config.remote_access.vibe_cloud.instance_id,
                               instance_kind='personal',instance_role='owner',instance_access_source='owner')
    p = Phone(viewer,did,who,paired=True)
    ctx = schedule.Invocation(None,who,open_source=cut.open_paired_source)
    with serving_paired_origin(monkeypatch, config):
        engine = get_cached_sqlite_engine()
        with engine.connect() as reg:
            reg.exec_driver_sql('BEGIN')
            paired = cut.open_paired_source(reg)
        guard_released_calls(monkeypatch)
        with index.prepared_health_index(paired) as index_pair, devices._live_transaction() as (reg, owner, _now, _start):
            assert not index_pair(reg, owner)
            assert schedule._incarnation(reg) is None and sources.slot(reg, owner) is None
        def before_work():
            with paired.mobile_store().transaction(read_only=True) as db:
                assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE 'channel_%'").fetchone()
                rows = list(db.execute('SELECT id,revoked_at,owner_subject FROM devices'))
                assert len(rows) == 1 and rows[0]['id'] == old['device_id']
                assert (rows[0]['revoked_at'] is None) == (phase != 'pair-ended')
                if phase == 'pair-local':
                    assert rows[0]['owner_subject'] is None
                    stored_email = db.execute('SELECT owner FROM devices WHERE id=?', (old['device_id'],)).fetchone()[0]
                    assert bool(stored_email) and (stored_email == 'owner@test.invalid') == email_matches
                return [tuple(row) for row in db.execute('SELECT device_id,metric,day,item FROM health_days')]
        days = before_work()
        assert days
        if historical_intent:
            assert health.status(ctx,open_source=cut.open_paired_source)['connected']
            values = health.read(ctx,['steps'],start=old['days'][0],end=old['days'][0],open_source=cut.open_paired_source)
            assert values['metrics']['steps']['items'][0]['value'] == {'count':987654321}
        else:
            # An unassociated enrollment alone never authorizes a read.
            assert not health.status(ctx,open_source=cut.open_paired_source)['connected']
            with pytest.raises(MobileError,match='not_connected'):
                health.read(ctx,['steps'],period='today',open_source=cut.open_paired_source)
            assert before_work() == days
        if historical_intent:
            from tests.test_device_channel_service import candidate
            from tests.test_device_sealed_health_adopt import private_digest
            raw,challenge = candidate()
            code = devices.issue_link(returning,who.instance_id,{'challenge':challenge},open_source=ctx.open_source)['code']
            frozen = private_digest(paired.mobile_store())
            with pytest.raises(MobileError,match='device_unauthorized'):
                devices.redeem_link({'code':code,'credential':raw},old['credential'],open_source=ctx.open_source)
            assert private_digest(paired.mobile_store()) == frozen
        raw, code = p.admission()
        linked = devices.redeem_link({'code':code,'credential':raw},None,open_source=ctx.open_source)
        p.token,p.epoch = raw,linked['link_epoch']
        manifest = devices.report_manifest(raw,dict(contract=1,app_version='1',os_version='1',timezone='UTC',
                                                    capabilities={'health':'available','alarm':'authorized'}),open_source=ctx.open_source)
        assert linked['device_id']==did and 'grant_id' not in manifest and before_work()==days
        def connect():
            result = devices.create_request(ctx,'health.connect',{},device=did)['request']
            claim = p.claim(result['id'])
            approval = p.approve(claim,['steps'])
            if historical_intent or (phase == 'pair-local' and first == 'health'):
                # Leave the tagged credential intact. A later intent invalidates consent
                # for a proven incumbent, not for an unassociated enrollment.
                from storage.device_health_registry import record_disconnect_intent
                with engine.begin() as reg:
                    record_disconnect_intent(reg,old['device_id'])
            if historical_intent:
                from tests.test_device_sealed_health_adopt import private_digest
                store = paired.mobile_store()
                frozen = private_digest(store)
                with pytest.raises(MobileError,match='source_changed'):
                    p.consume(claim,['steps'],approval)
                assert private_digest(store) == frozen
                with devices._live_transaction() as (reg,owner,now,_):
                    assert sources.slot(reg,owner) is None
                with tx.live_writer(open_source=ctx.open_source) as w:
                    refreshed = w.display_connect(raw,claim)
                assert refreshed['display_id'] != claim['display_id'] and refreshed['lease_token'] != claim['lease_token']
                claim = refreshed
                approval = p.approve(claim,['steps'])
            grant = p.consume(claim,['steps'],approval)
            if phase == 'pair-local':
                from tests.test_instance_device_registry import client, listing
                assert listing(client(cookie))['health_history'] is email_matches
                historical = health.read(ctx, ['steps'], start=old['days'][0], end=old['days'][0], open_source=ctx.open_source)
                values = [row['value'] for row in historical['metrics']['steps']['items'] if row.get('value') is not None]
                assert values == ([{'count': 987654321}] if email_matches else [])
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
                old_row = db.execute('SELECT revoked_at,owner_subject FROM devices WHERE id=?',
                                     (old['device_id'],)).fetchone()
                assert old_row is not None
                if phase == 'pair-local':
                    assert tuple(old_row) == (None, None)
                else:
                    assert old_row['revoked_at'] is not None
                assert [tuple(r) for r in db.execute('SELECT device_id,metric,day,item FROM health_days WHERE device_id=?',
                                                     (old['device_id'],))] == days
    if phase == 'pair-local':
        _assert_unassociated_denied(monkeypatch, config, paired, old, grant)


def _assert_unassociated_denied(monkeypatch, config, paired, old, grant):
    from hashlib import sha256
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.fixtures.device_storage.released_health_days import dated_upload
    from vibe import remote_access, ui_device_channel_routes as channel
    from vibe.authorization import context_from_session_payload

    def snapshot():
        with paired.mobile_store().transaction(read_only=True) as db:
            rows = db.execute('SELECT * FROM health_days ORDER BY rowid')
            days = sha256(json.dumps([tuple(row) for row in rows], default=str).encode()).digest()
            return days, db.execute('SELECT count(*) FROM accesses').fetchone()[0]

    # This client is only ever bound to this pytest home's proved loopback origin.
    # No signed session, replacement phone credential or local-owner fallback.
    with paired_http_client(monkeypatch, config) as client:
        before = snapshot()
        auth = {'Authorization': 'Bearer ' + old['credential']}
        upload = dict(dated_upload(seq=22, day=old['days'][1], names=['steps']), stream='recent', grant_id=grant)
        manifest = dict(contract=1, app_version='1', os_version='1', timezone='UTC', capabilities={'health':'available'})
        for method, path, payload in (
            ('PUT', channel.DAYS_PATH, upload), ('PUT', channel.MANIFEST_PATH, manifest),
            ('DELETE', channel.LINK_PATH, {}),
            ('POST', channel.CLAIM_PATH, dict(wait_seconds=0, allow_create=True, exclude=[])),
        ):
            response = client.request(method, path, headers=auth, json=payload)
            assert (response.status_code, response.json().get('device_channel'), response.json().get('code')) == (
                401, 1, 'unknown_credential'), path
            assert snapshot() == before, path

        # Reading metric values is an account operation, not a native bearer route.
        # Offer the actual released credential to the session verifier; don't supply
        # the signed viewer used to connect the replacement or substitute an audit GET.
        identity = remote_access.parse_session_identity(config, old['credential'])
        assert identity is None
        caller = schedule.Invocation(None, context_from_session_payload(identity or {}), open_source=cut.open_paired_source)
        with pytest.raises(MobileError) as denied:
            health.read(caller, ['steps'], start=old['days'][0], end=old['days'][0], open_source=cut.open_paired_source)
        assert (denied.value.status, denied.value.code) == (403, 'health_sign_in_required')
        assert snapshot() == before
