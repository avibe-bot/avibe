"""The CLI and native route share a lease and recheck authority inside the releasing transaction."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace

import pytest

from core.handlers import devices, device_schedule
from core.mobile_health_contract import MobileError
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_link_read_proof import channel as channel, enroll
from tests.test_device_channel_service import candidate, enrollment as enrollment
from vibe import ui_device_channel_routes as routes


@pytest.fixture
def flow(fresh_paired_home, monkeypatch, request):
    return _started_flow(monkeypatch, request)


@pytest.fixture
def paired_flow(fresh_paired_home, monkeypatch, request):
    return _started_flow(monkeypatch, request)


@pytest.fixture
def started_flow(fresh_paired_home, monkeypatch, request):
    return _started_flow(monkeypatch, request)


def _started_flow(monkeypatch, request, *, with_controller=False):
    # Write the signed session into the physical registry that startup paired.
    enrollment = request.getfixturevalue('enrollment')
    from core import inbox_events
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)  # local bus only, no controller IPC
    from tests.device_channel_fixture import accept_instance_account
    accept_instance_account('instance', enrollment[1], 'owner')
    token, challenge = candidate()
    admission = devices.issue_link(enrollment, 'instance', {'challenge': challenge})
    devices.redeem_link({'code': admission['code'], 'credential': token}, None)
    devices.report_manifest(token, {'contract':1,'app_version':'1','os_version':'1','timezone':'UTC','capabilities':{'alarm':'authorized'}})
    monkeypatch.setattr(device_schedule, 'V2Config', devices.V2Config)
    proof = SimpleNamespace(instance_id='instance', binding='binding', pairing_epoch='epoch', owner_subject='person', age_seconds=1)
    def validate(config, db):
        assert db.connection.driver_connection.in_transaction
        origin = device_schedule.suspend_elapsed()
        proof.decision_wall = lambda *, wall, elapsed: wall() if 0 <= proof.age_seconds + elapsed() - origin < 180 else None
        return proof
    provider = SimpleNamespace(prepare_schedule_proof=lambda: True, validate_schedule_proof_locked=validate)
    monkeypatch.setattr(device_schedule, 'mobile_read_proof', provider)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(agent_sessions.insert().values(id='source',agent_backend='fixture',agent_variant='default',session_anchor='source',
                   native_session_id='source',status='active',metadata_json='{}',created_at='2026-01-01T00:00:00Z',updated_at='2026-01-01T00:00:00Z'))
    monkeypatch.setenv('AVIBE_SESSION_ID', 'source')
    ctx = devices.invocation()
    assert ctx.session_id == 'source'
    from config.paths import get_config_path
    from config.v2_config import V2Config
    import httpx
    from tests.fixtures.device_serving_origin import serving_paired_origin

    if get_config_path().exists():
        config = V2Config.load()
    else:
        config = V2Config.default()
        config.save()
    stack = ExitStack()
    request.addfinalizer(stack.close)
    origin, controller = stack.enter_context(serving_paired_origin(monkeypatch, config))
    client = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=40))
    def post(path,data):
        return client.post(path,json=data,headers={'Authorization':'Bearer '+token})
    flow = ctx,proof,provider,post
    return (flow, controller) if with_controller else flow


def paired_store():
    from storage.device_cutover import open_paired_source
    with devices._preflight_read() as reg:
        return open_paired_source(reg).mobile_store()


def create(ctx):
    return devices.create_request(ctx,'alarm.create',{'title':'Wake up','at':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()})['request']


@pytest.mark.parametrize('first_state,winner', [
    ('overdue', 'second'), ('sticky_overdue', 'first'), ('ready', 'first'),
    ('cancel_pending', 'cancel'), ('excluded', 'second'),
])
def test_first_general_claim_preserves_schedule_order(paired_flow, first_state, winner):
    ctx, _, _, post = paired_flow
    poll = dict(wait_seconds=0, allow_create=True, exclude=[])
    first = create(ctx)['id']
    second = devices.create_request(ctx, 'alarm.create', {'title':'Second', 'at':(
        datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()})['request']['id']
    ids = {'first': first, 'second': second}
    if first_state in {'sticky_overdue','excluded','cancel_pending'}:
        held, = post(routes.CLAIM_PATH, {**poll,'request_id':first}).json()['requests']
        if first_state == 'excluded':
            poll['exclude'] = [held['lease_token']]
        if first_state == 'cancel_pending':
            ids['cancel'] = devices.cancel_item(ctx,'alarm',first)['request']['id']
    if first_state in {'overdue', 'sticky_overdue'}:
        with paired_store().transaction() as db:
            db.execute('UPDATE channel_requests SET deadline=0 WHERE id=?',(first,))
    selected, = post(routes.CLAIM_PATH, poll).json()['requests']
    assert selected['id'] == ids[winner]
    if first_state == 'sticky_overdue':
        assert selected['lease_token'] == held['lease_token']


@pytest.mark.parametrize('witness,target', [('phone','second'), ('second','phone')])
@pytest.mark.parametrize('boundary', ['witness','bearer','generation','bystander','candidates'])
@pytest.mark.parametrize('channel', ['paired'], indirect=True)
def test_release_uses_provider_witness_and_only_decision_targets(channel, monkeypatch, witness, target, boundary):
    import time
    from sqlalchemy import select
    from core import inbox_events
    from storage import device_channel_registry as registry, device_request_store as queue, mobile_read_proof as proof
    from tests.test_device_link_read_proof import validated
    cfg, viewer, calls = channel
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    credentials = {}
    for device in (witness,target,'third'):
        sid = viewer[3]
        if device != 'phone':
            sid = 'fixture-'+device
            with get_cached_sqlite_engine().begin() as db:
                original = db.execute(select(registry.sessions).where(registry.sessions.c.session_id==viewer[3])).mappings().one()
                db.execute(registry.sessions.insert().values({**dict(original),'session_id':sid,'device_id':device}))
        credentials[device], _ = enroll((cfg, (*viewer[:3],sid), calls))
        devices.report_manifest(credentials[device], {'contract':1,'app_version':'1','os_version':'1','timezone':'UTC',
                                                     'capabilities':{'alarm':'authorized'}})
    now = int(time.time())
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(last_seen=now-2))
        db.execute(registry.links.update().where(registry.links.c.device_id==witness).values(last_seen=now))
    assert proof.prepare_schedule_proof() and validated(cfg).witness_device == witness
    ctx = devices.invocation()
    args = {'title':'Scoped', 'at':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}
    rid = devices.create_request(ctx, 'alarm.create', args, device=target)['request']['id']
    expires = {'bearer':target,'witness':witness,'generation':'third','bystander':'third','candidates':'third'}[boundary]
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id==expires).values(last_seen=now-registry.IDLE+10))
    wall = [now+1]
    monkeypatch.setattr(device_schedule, 'time', SimpleNamespace(time=lambda:wall[0], monotonic=time.monotonic))
    if boundary in ('bystander','candidates'):
        select_args = device_schedule._select_args
        def select_then_cross(*a, **kw):
            try:
                return select_args(*a, **kw)
            finally:
                wall[0] = now+11
        monkeypatch.setattr(device_schedule,'_select_args',select_then_cross)
        if boundary == 'bystander':
            assert devices.create_request(ctx,'alarm.create',args,device=target)['request']['device_id'] == target
        else:
            with pytest.raises(MobileError) as denied:
                devices.create_request(ctx,'alarm.create',args)
            assert (denied.value.code, denied.value.details) == ('instance_eligibility_unavailable', None)
        return
    claim = queue.claim
    def cross_after_claim(*a, **kw):
        staged = claim(*a, **kw)
        assert staged['requests'][0]['id'] == rid
        wall[0] = now+11
        if boundary == 'generation':
            monkeypatch.setattr(proof,'_generation',lambda pid:None)
        return staged
    monkeypatch.setattr(queue, 'claim', cross_after_claim)
    with pytest.raises(MobileError) as denied:
        device_schedule.claim_once(credentials[target], {'wait_seconds':0,'allow_create':True,'exclude':[]}, open_source=ctx.open_source)
    assert denied.value.code == 'instance_eligibility_unavailable'
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?', (rid,)).fetchone()[0] is None


@pytest.mark.parametrize('channel', ['serving'], indirect=True)
def test_production_link_proof_serves_cli_and_native_receipt(channel, monkeypatch):
    from core import inbox_events
    from storage import mobile_read_proof
    from vibe import permissions

    from tests.device_channel_fixture import enable_channel
    enable_channel(monkeypatch)  # exercise the enabled ASGI router, without changing production registration
    cfg, viewer, calls, client = channel  # Only the external permissions GET is a fixture.
    token, epoch = enroll((cfg, viewer, calls))
    devices.report_manifest(token, {'contract':1,'app_version':'1','os_version':'1','timezone':'UTC',
                                    'capabilities':{'alarm':'authorized'}})
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    calls.clear()
    ctx = devices.invocation()
    req = create(ctx)
    assert len(calls) == 1
    assert device_schedule.mobile_read_proof is mobile_read_proof
    def post(path, data):
        return client.post(path, json=data, headers={'Authorization':'Bearer '+token})
    response = post(routes.CLAIM_PATH, {'wait_seconds':0,'allow_create':True,'exclude':[],'request_id':req['id']})
    assert response.status_code == 200, response.text
    claim, = response.json()['requests']
    assert claim['link_epoch'] == epoch and claim['args']['title'] == 'Wake up'
    result = {k:claim[k] for k in ('id','item_id','generation','lease_token','operation')}
    result['receipt'] = dict(contract=1, requestId=req['id'], operationId=claim['item_id'], kind='alarm',
        state='scheduled', systemIdentifier='test-id', fireAt=claim['args']['fire_at'], timeZone='UTC',
        authorization='authorized', error=None)
    assert post(routes.RESULT_PATH,result).json() == {'device_channel': 1, 'state':'done'}
    assert devices.list_items(ctx,'alarm')['items'][0]['state'] == 'set' and len(calls) == 1
    # A recorded contrary owner plus unavailable refresh cannot serve the retained title.
    mobile_read_proof.observe('other-owner')
    monkeypatch.setattr(permissions,'_get_current_permissions',lambda _:SimpleNamespace(source='cache'))
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        devices.show_request(ctx, req['id'])


def test_discovery_reads_registry_not_private_queue(paired_flow, monkeypatch):
    from core import computer_use
    from storage.device_channel_registry import links

    ctx, _, provider, _ = paired_flow
    monkeypatch.setattr(computer_use, 'desktop_computer_use_shell_is_live', lambda: False)
    monkeypatch.setattr(device_schedule, 'MobileStore', lambda **kw: pytest.fail('discovery opened private storage'))
    host, phone = devices.list_devices(ctx)['devices']
    assert host['id'] == 'host' and host['host']
    assert (phone['id'], phone['linked'], phone['reach'], phone['capabilities']) == ('phone', True, 'none', {'alarm': 'ready'})
    with get_cached_sqlite_engine().begin() as db:
        db.execute(links.update().values(revoked_at=1))
    provider.prepare_schedule_proof = lambda: pytest.fail('unlinked discovery contacted proof service')
    # The surviving login SID proves a past owner role, not current ownership.
    assert devices.list_devices(ctx)['devices'] == [host]


@pytest.mark.parametrize('field', ['systemIdentifier','error','key','valid'])
def test_wire_text_at_decode(field):
    import asyncio
    import json
    class Request:
        headers = {'content-type':'application/json'}
        async def stream(self):
            receipt = {'systemIdentifier':'réveil ⏰','error':None}
            if field == 'key':
                receipt[chr(0xd800)] = 'x'
            elif field == 'error':
                receipt['error'] = {'code':'error', 'message':chr(0xdfff)}
            elif field != 'valid':
                receipt[field] = chr(0xd800)
            yield json.dumps({'receipt':receipt}, ensure_ascii=True).encode('ascii')
    if field == 'valid':
        assert asyncio.run(routes.body(Request()))['receipt']['systemIdentifier'] == 'réveil ⏰'
    else:
        with pytest.raises(MobileError, match='invalid_payload'):
            asyncio.run(routes.body(Request()))


def test_cli_schedule_through_native_receipt(paired_flow):
    ctx,proof,_,post = paired_flow
    req = create(ctx)
    response = post(routes.CLAIM_PATH,{'wait_seconds':0,'allow_create':True,'exclude':[],'request_id':req['id']})
    assert response.status_code==200, response.text
    claim, = response.json()['requests']
    assert claim['args']['title']=='Wake up'
    progress = {'id': claim['id'], 'lease_token': claim['lease_token'], 'phase': 'waiting_for_user'}
    for _ in range(2):
        assert post(routes.PROGRESS_PATH, progress).json() == {'device_channel': 1, 'state': 'waiting_for_user'}
    receipt = dict(contract=1,requestId=claim['id'],operationId=claim['item_id'],kind='alarm',state='scheduled',
                   systemIdentifier='fixture-os-id',fireAt=claim['args']['fire_at'],timeZone='UTC',authorization='authorized',error=None)
    payload = {key:claim[key] for key in ('id','item_id','generation','lease_token','operation')}
    payload['receipt'] = receipt
    wrong_attempt = post(routes.RESULT_PATH,{**payload,'generation':2})
    assert (wrong_attempt.status_code, wrong_attempt.json()) == (409, {'device_channel': 1, 'ok':False,'code':'receipt_mismatch'})
    absent = 'dreq_'+'0'*32
    contradictory = post(routes.RESULT_PATH, {**payload, 'id':absent})
    assert (contradictory.status_code, contradictory.json()) == (409, {'device_channel': 1, 'ok':False,'code':'receipt_mismatch'})
    invisible = post(routes.RESULT_PATH, {**payload, 'id':absent, 'receipt':{**receipt, 'requestId':absent}})
    assert (invisible.status_code, invisible.json()) == (404, {'device_channel': 1, 'ok':False,'code':'request_not_found'})
    for _ in range(2):
        res = post(routes.RESULT_PATH,payload)
        assert res.status_code == 200 and res.json()=={'device_channel': 1, 'state':'done'},res.text
    assert post(routes.PROGRESS_PATH, progress).json() == {'device_channel': 1, 'state': 'done'}
    different = {**payload, 'receipt':{**receipt,'systemIdentifier':'another-fixture-os-id'}}
    conflict = post(routes.RESULT_PATH, different)
    assert (conflict.status_code, conflict.json()) == (409, {'device_channel': 1, 'ok':False,'code':'receipt_conflict'})
    item, = devices.list_items(ctx,'alarm')['items']
    assert (item['id'],item['title'],item['state'])==(req['id'],'Wake up','set')
    shown = devices.show_request(ctx, req['id'])['request']
    assert (shown['state'], shown['title'], shown['fire_at'], shown['time_zone']) == (
        'done', 'Wake up', claim['args']['fire_at'], 'UTC')
    withdrawn = devices.cancel_request(ctx, req['id'])['request']
    assert withdrawn == {k:shown[k] for k in ('id','capability','operation','device_id','device','state','notified')}
    removal = devices.cancel_item(ctx, 'alarm', req['id'])['request']
    assert removal['operation'] == 'alarm.cancel' and removal['id'] != req['id']
    assert 'title' not in removal
    assert devices.cancel_item(ctx, 'alarm', req['id']) == {'request': removal, 'reused': True}
    proof.pairing_epoch = 'retired'
    with pytest.raises(MobileError,match='instance_eligibility_unavailable'):
        devices.list_items(ctx,'alarm')


def retained_result(post):
    claim, = post(routes.CLAIM_PATH, {'wait_seconds':0, 'allow_create':True, 'exclude':[]}).json()['requests']
    payload = {k:claim[k] for k in ('id','item_id','operation','generation','lease_token')}
    payload['receipt'] = dict(contract=1, requestId=claim['id'], operationId=claim['item_id'], kind='alarm',
        state='scheduled', systemIdentifier='fixture', fireAt=claim['args']['fire_at'], timeZone='UTC',
        authorization='authorized', error=None)
    return payload


@pytest.mark.parametrize('claimed', [False, True], ids=['unclaimed', 'claimed'])
def test_overdue_schedule_result_needs_committed_terminality(paired_flow, claimed):
    from core import scheduled_tasks
    from core.handlers import device_schedule_recovery as recovery

    ctx, _, _, post = paired_flow
    req = create(ctx)
    held = retained_result(post) if claimed else None
    store = paired_store()
    def snapshot():
        with store.transaction(read_only=True) as db:
            return dict(db.execute('SELECT * FROM channel_requests WHERE id=?', (req['id'],)).fetchone())

    with store.transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0 WHERE id=?', (req['id'],))
    before = snapshot()
    wrong = {k: before[k] for k in ('id', 'operation', 'item_id', 'generation')}
    wrong.update(lease_token='X'*43, receipt=dict(contract=1, requestId=req['id'], operationId=before['item_id'],
                 kind='alarm', state='scheduled', systemIdentifier='fixture', fireAt=req['fire_at'], timeZone='UTC',
                 authorization='authorized', error=None))
    for _ in range(2):
        response = post(routes.RESULT_PATH, wrong)
        assert (response.status_code, response.json()) == (409, {'device_channel': 1, 'ok': False, 'code': 'claim_mismatch'})
        assert snapshot() == before
    recovery.recover_paired(scheduled_tasks.TaskExecutionStore())
    response = post(routes.RESULT_PATH, wrong)
    if claimed:
        assert (response.status_code, response.json()) == (409, {'device_channel': 1, 'ok': False, 'code': 'claim_mismatch'})
        assert snapshot() == before and post(routes.RESULT_PATH, held).json() == {'device_channel': 1, 'state': 'done'}
    else:
        assert snapshot()['state'] == 'expired' and snapshot()['receipt'] is None
        assert (response.status_code, response.json()) == (410, {'device_channel': 1, 'ok': False, 'code': 'request_terminal'})


def test_lost_disclosure_access_does_not_erase_or_block_held_receipt(paired_flow):
    from storage.models import remote_access_authorizations as auth
    ctx, _, _, post = paired_flow
    req = create(ctx)
    held = retained_result(post)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(auth.update().where(auth.c.subject == 'person').values(authorization_state='revoked'))
    assert post(routes.CLAIM_PATH, {'wait_seconds': 0, 'allow_create': True, 'exclude': [],
                                    'request_id': req['id']}).json() == {'device_channel': 1, 'requests': []}
    progress = {'id': req['id'], 'lease_token': held['lease_token'], 'phase': 'waiting_for_user'}
    assert post(routes.PROGRESS_PATH, progress).json() == {'device_channel': 1, 'state': 'waiting_for_user'}
    assert post(routes.RESULT_PATH, held).json() == {'device_channel': 1, 'state': 'done'}


def test_result_does_not_infer_absence_from_missing_queue(paired_flow):
    ctx, _, _, post = paired_flow
    create(ctx)
    payload = retained_result(post)
    from contextlib import closing
    import sqlite3

    store = paired_store()
    with store.transaction() as db:
        db.execute('ALTER TABLE channel_requests RENAME TO unavailable_requests')
    poll = post(routes.CLAIM_PATH, {'wait_seconds': 0, 'allow_create': True, 'exclude': []})
    assert poll.status_code == 503
    response = post(routes.RESULT_PATH, payload)
    assert response.status_code == 503
    # Admission must now refuse this store. Inspect only the test-owned physical file.
    with closing(sqlite3.connect(store.path.as_uri() + '?mode=ro', uri=True)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert 'channel_requests' not in names and 'unavailable_requests' in names


@pytest.mark.parametrize('fence', ['allow', 'age', 'veto', 'pairing', 'rotate', 'policy', 'archive', 'operation',
                                    'handoff_age','handoff_manifest','handoff_archive','handoff_kindless','cancel_only'])
def test_push_discloses_only_to_exact_attested_native_target(paired_flow, monkeypatch, fence):
    from core import web_push
    from storage import device_push_registry as pushes, web_push_service

    ctx, proof, provider, _ = paired_flow
    from storage import device_channel_registry as registry
    def prepare():
        # A witnessed-empty home has a sentinel directory, not a queue. Inspect only
        # the store selected by the serving registry, and never create it to probe.
        with devices._preflight_read() as reg:
            store = ctx.open_source(reg).existing_store()
        if store is None:
            return True
        with store.transaction() as private:
            if not private.execute("SELECT 1 FROM sqlite_master WHERE name='channel_pushes'").fetchone():
                return True
            if not private.execute('SELECT 1 FROM channel_pushes').fetchone():
                return True
            if fence == 'operation':
                private.execute("UPDATE channel_requests SET operation='health.refresh'")
        if fence == 'age':
            proof.age_seconds = 180
        elif fence == 'pairing':
            proof.pairing_epoch = 'retired'
        elif fence == 'rotate':
            with get_cached_sqlite_engine().begin() as db:
                db.execute(registry.links.update().values(credential_hash='rotated'))
        elif fence == 'policy':
            with get_cached_sqlite_engine().begin() as db:
                db.execute(device_schedule.settings.insert().values(binding='binding', subject='person', device_id='phone', schedule_on=0))
        elif fence == 'archive':
            with get_cached_sqlite_engine().begin() as db:
                db.execute(agent_sessions.update().values(status='archived'))
        return fence != 'veto'

    provider.prepare_schedule_proof = prepare
    with get_cached_sqlite_engine().begin() as db:
        for marker, logical in [('a', 'phone'), ('b', 'other')]:
            endpoint = 'https://avibe.bot/api/push/apns/' + marker * 43
            sub = web_push_service.upsert_subscription(db, user_key='remote:person', device_id=marker,
                payload={'endpoint': endpoint, 'keys': {'p256dh': 'fixture', 'auth': 'fixture'}})
            pushes.attest(db, sub, 'signed', 'binding', 'person', logical, 'fixture@example.invalid', 'owner')
    deliveries = []
    import json
    def transport(*, subscription, payload, admit_payload):
        assert payload is None  # no title crosses this boundary without admission
        if fence == 'handoff_age':
            proof.age_seconds = 180
        elif fence == 'handoff_kindless':
            from storage.models import remote_access_authorizations as auth
            with get_cached_sqlite_engine().begin() as db:
                db.exec_driver_sql("UPDATE remote_access_authorizations SET claims_json=json_remove(claims_json, '$.vibe_instance_kind') WHERE subject=?", ('person',))
                assert db.scalar(auth.select().with_only_columns(auth.c.authorization_state)) == 'current'
        elif fence in ('handoff_manifest', 'handoff_archive'):
            with get_cached_sqlite_engine().begin() as db:
                if fence == 'handoff_manifest':
                    db.execute(registry.links.update().values(manifest=json.dumps({'timezone':'UTC','capabilities':{}})))
                else:
                    db.execute(agent_sessions.update().values(status='archived'))
        data, ttl = admit_payload()
        deliveries.append({'subscription':subscription,'payload':json.loads(data),'ttl':ttl})
    monkeypatch.setattr(web_push, 'send_web_push', transport)
    if fence in {'age', 'veto', 'pairing', 'archive', 'operation','handoff_age','handoff_archive'}:
        accepted = create(ctx)
        assert accepted['id'].startswith('dreq_') and 'title' not in accepted and not accepted['notified']
        assert not deliveries
        return
    if fence == 'cancel_only':
        _, _, _, post = paired_flow
        requests = []
        def during_poll(*_):
            response = devices.create_request(ctx,'alarm.create',{'title':'Wake up','at':(
                datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()},wait=10)
            requests.append(response['request'])
            with get_cached_sqlite_engine().begin() as db:
                db.execute(registry.links.update().values(poll_id=None))
        monkeypatch.setattr(device_schedule.device_poll_wake, 'wait', during_poll)
        monkeypatch.setattr(device_schedule,'_wait_sleep',lambda _:pytest.fail('cancel-only poll reserved create waiter'))
        assert post(routes.CLAIM_PATH,{'wait_seconds':5,'allow_create':False,'exclude':[]}).json() == {'device_channel': 1, 'requests':[]}
        req, = requests
    else:
        req = create(ctx)
    if fence not in {'allow','cancel_only'}:
        assert not req['notified'] and not deliveries
        return
    alert, = deliveries
    assert alert['subscription']['endpoint'].endswith('a' * 43)
    assert alert['payload']['request_id'] == req['id'] and alert['payload']['intent']['title'] == req['title']
    assert req['notified'] and 0 < alert['ttl'] <= 3600
    assert devices.show_request(ctx, req['id'])['request']['notified']


@pytest.mark.asyncio
async def test_restart_expires_unclaimed_request_and_drains_origin_once(fresh_paired_home, request, tmp_path, monkeypatch):
    import json
    from core import scheduled_tasks

    (ctx, _, _, _), controller = _started_flow(monkeypatch, request, with_controller=True)
    req = create(ctx)
    from storage.models import agent_runs
    # This controller hosts the real readiness proof, not a runtime-work supervisor.
    controller.runtime_work_supervisor = None
    controller.platform_settings_managers = {}
    service = scheduled_tasks.ScheduledTaskService(controller=controller,
                                                 store=scheduled_tasks.ScheduledTaskStore(tmp_path / 'tasks.json'))
    # Register real APScheduler jobs, but advance only the device deadline in this test.
    from functools import partial
    monkeypatch.setattr(service.scheduler, 'start', partial(service.scheduler.start, paused=True))
    with paired_store().transaction(read_only=True) as private:
        row = private.execute('SELECT deadline, callback_run FROM channel_requests WHERE id=?', (req['id'],)).fetchone()
        deadline, run = row['deadline'], row['callback_run']
    service.start()
    try:
        await service._mobile_probe
        job = service.scheduler.get_job('device-channel-deadline')
        assert job is not None and job.trigger.run_date.timestamp() == pytest.approx(deadline, abs=1e-5, rel=0)
        with get_cached_sqlite_engine().connect() as reg:
            assert reg.execute(agent_runs.select().where(agent_runs.c.id == run)).first() is None
        with paired_store().transaction() as private:
            private.execute('UPDATE channel_requests SET deadline=0 WHERE id=?', (req['id'],))
        for _ in range(2):  # A duplicate dequeued timer must not spend the obligation twice.
            await job.func(*job.args)
            await service._mobile_probe
        with paired_store().transaction(read_only=True) as private:
            assert tuple(private.execute('SELECT state,continuation,callback_run FROM channel_requests WHERE id=?',
                                         (req['id'],)).fetchone()) == ('expired', 'sent', run)
    finally:
        await service.stop()
    with get_cached_sqlite_engine().connect() as db:
        callback, = db.execute(agent_runs.select().where(agent_runs.c.source_actor == 'device:'+req['id'])).mappings()
    assert (callback['session_id'], callback['id']) == ('source', run)
    assert json.loads(callback['prompt']) == {'id': req['id'], 'operation': 'alarm.create', 'state': 'expired',
                                               'reason': 'deadline_elapsed'}


def test_offline_wait_leaves_origin_callback_owed(paired_flow, monkeypatch):

    ctx, _, _, _ = paired_flow
    monkeypatch.setattr(device_schedule, '_wait_sleep', lambda _: pytest.fail('offline target waited'))
    req = devices.create_request(ctx, 'alarm.create', {
        'title': 'Offline', 'at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }, wait=20)['request']
    assert devices.wait_request(ctx, req['id'], 20) == {'request': req}
    with paired_store().transaction(read_only=True) as db:
        row = db.execute('SELECT waiter, continuation, callback_run FROM channel_requests WHERE id=?', (req['id'],)).fetchone()
        assert row['waiter'] is None and row['continuation'] == 'pending' and row['callback_run']


def test_claim_of_migrated_attempt_preserves_both_ids(paired_flow):
    ctx, _, _, post = paired_flow
    req = create(ctx)
    # Seed the persisted post-copy shape, not a migration or a new producer.
    from storage.system_schedule_service import _new_lease_token
    retained = _new_lease_token()
    attempt, operation = 'ssr_' + '1' * 32, 'original-agent-operation'
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_items SET id=? WHERE id=?', (operation,req['id']))
        db.execute('UPDATE channel_requests SET id=?,item_id=?,lease_token=? WHERE id=?',
                   (attempt,operation,retained,req['id']))
    response = post(routes.CLAIM_PATH, {'wait_seconds':0, 'allow_create':True, 'exclude':[], 'request_id':attempt})
    claim, = response.json()['requests']
    assert (claim['id'], claim['item_id'], claim['lease_token']) == (attempt, operation, retained)
    other = create(ctx)['id']
    second = post(routes.CLAIM_PATH, {'wait_seconds':0, 'allow_create':True, 'exclude':[claim['lease_token']]})
    assert [r['id'] for r in second.json()['requests']] == [other]


def test_archive_during_prepare_prevents_release(paired_flow):
    ctx,proof,provider,post = paired_flow
    req = create(ctx)
    def archive():
        with get_cached_sqlite_engine().begin() as db:
            db.execute(agent_sessions.update().where(agent_sessions.c.id=='source').values(status='archived'))
        return True
    provider.prepare_schedule_proof = archive
    body = {'wait_seconds':0,'allow_create':True,'exclude':[],'request_id':req['id']}
    assert post(routes.CLAIM_PATH,body).json()=={'device_channel': 1, 'requests':[]}
    proof.age_seconds = 180
    assert post(routes.CLAIM_PATH,body).status_code==503


@pytest.fixture
def existing_private_flow(tmp_path, monkeypatch, request, tagged_device_seed, layout):
    import shutil
    from config import paths
    from config.v2_config import V2Config
    from storage.mobile_store import mobile_store_path
    from tests.fixtures.device_fresh_paired import started_pair

    # These cases move a real original released home (main and private file),
    # not the witnessed-absence sentinel.
    seed = tagged_device_seed('empty-file')
    home = tmp_path / 'existing-private'
    shutil.copytree(seed, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(home) and not registry.samefile(seed / 'state/vibe.sqlite')
    original = mobile_store_path()
    assert original.is_file() and not original.samefile(seed / 'state/mobile/mobile.sqlite3')
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        assert source.existing_store().path == original and original.is_file()
    if layout == 'restored-empty':
        from core.private_fs import ensure_private_directory

        # Restore the whole paired home so its registry and private seals move together.
        restored_home = tmp_path / 'restored-private'
        # copytree preserves POSIX modes. Windows children inherit the destination ACL.
        ensure_private_directory(restored_home)
        shutil.copytree(home, restored_home, dirs_exist_ok=True)
        monkeypatch.setenv('AVIBE_HOME', str(restored_home))
        assert not paths.get_sqlite_state_path().samefile(registry)
        restored = mobile_store_path()
        assert not restored.samefile(original)
        original = restored
    return _started_flow(monkeypatch, request), original


@pytest.mark.parametrize('layout', [
    'original-empty',
    'restored-empty',
    'absent',
    'foreign-private',
    pytest.param('foreign-nonprivate', marks=pytest.mark.skipif(os.name == 'nt', reason='POSIX mode check')),
    'generation-name',
    'named-in-main',
])
def test_poll_only_reports_empty_for_verified_store(existing_private_flow, layout, monkeypatch):
    import sqlite3
    from pathlib import Path
    from stat import S_IMODE
    from urllib.parse import parse_qsl, urlsplit
    from urllib.request import url2pathname

    from storage.device_cutover import SealedMobileStore

    (_, _, _, post), path = existing_private_flow
    verified_empty = layout in ('original-empty', 'restored-empty')
    expects_read = verified_empty or layout == 'foreign-private'
    displaced = path.with_name('device-' + 'a'*32 + '.sqlite3')
    saved = path.with_name('saved-original.sqlite3')
    if layout in ('generation-name', 'named-in-main'):
        # Even the original bytes and inode at a generation-looking name are not authority.
        path.rename(displaced)
        if layout == 'named-in-main':
            import json
            with get_cached_sqlite_engine().begin() as db:
                db.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                                   ('fixture.untrusted.private_filename', json.dumps(displaced.name), '0'))
    elif not verified_empty:
        path.rename(saved)
    if layout in ('foreign-private', 'foreign-nonprivate'):
        path.write_bytes(b'foreign fixture data')
        if os.name != 'nt':
            mode = 0o600 if layout == 'foreign-private' else 0o644
            path.chmod(mode)
            assert S_IMODE(path.stat().st_mode) == mode

    entries = set(path.parent.iterdir())
    stored = {p: (p.read_bytes(), p.stat().st_mode) for p in (path, saved, displaced) if p in entries}
    private_opens = []
    connect = sqlite3.connect
    transaction = SealedMobileStore.transaction

    def checked_transaction(store, **options):
        assert verified_empty and store.path == path
        assert options.get('read_only') is True and not options.get('exclusive')
        return transaction(store, **options)

    def checked_connect(database, *args, **kwargs):
        name = str(database)
        uri = urlsplit(name) if name.startswith('file:') else None
        target = Path(url2pathname(uri.path) if uri else name)
        if target.is_relative_to(path.parent):
            mode = parse_qsl(uri.query) if uri is not None and kwargs.get('uri') is True else []
            private_opens.append((target, mode))
            # Only a verified store can proceed past the read-only seal probe
            # to the existing-file queue inspection guarded above.
            allowed = mode == [('mode', 'ro')] or (verified_empty and mode == [('mode', 'rw')])
            if not (expects_read and target == path and allowed):
                pytest.fail('unexpected private SQLite open during poll')
        return connect(database, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(sqlite3, 'connect', checked_connect)
        guard.setattr(SealedMobileStore, 'transaction', checked_transaction)
        response = post(routes.CLAIM_PATH, {'wait_seconds':0,'allow_create':True,'exclude':[]})

    if verified_empty:
        assert private_opens and private_opens[0] == (path, [('mode', 'ro')])
    elif expects_read:
        assert private_opens and all(entry == (path, [('mode', 'ro')]) for entry in private_opens)
    else:
        assert private_opens == []
    assert set(path.parent.iterdir()) == entries
    assert {p: (p.read_bytes(), p.stat().st_mode) for p in stored} == stored
    if verified_empty:
        assert response.status_code == 200
        assert response.json() == {'device_channel': 1, 'requests': []}
        with paired_store().transaction(read_only=True) as db:
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='channel_requests'").fetchone()
    else:
        assert response.status_code == 503
        assert response.json() == {'device_channel': 1, 'ok': False, 'code': 'private_storage_unavailable'}


@pytest.mark.parametrize('wake,expected', [('allowed', 200), ('stale', 503), ('veto', 503), ('retired', 403)])
def test_held_poll_releases_only_on_new_authority(paired_flow, monkeypatch, wake, expected):
    from sqlalchemy import select
    from storage.device_channel_registry import links

    ctx, proof, provider, post = paired_flow
    created = []

    def on_sleep(*_):
        assert not created
        with get_cached_sqlite_engine().connect() as db:
            assert db.scalar(select(links.c.poll_id))
        created.append(create(ctx)['id'])
        if wake == 'stale':
            proof.age_seconds = 180
        elif wake == 'veto':
            provider.prepare_schedule_proof = lambda: False
        elif wake == 'retired':
            with get_cached_sqlite_engine().begin() as db:
                db.execute(links.update().values(revoked_at=1))

    monkeypatch.setattr(device_schedule.device_poll_wake, 'wait', on_sleep)
    response = post(routes.CLAIM_PATH, {'wait_seconds': 5, 'allow_create': True, 'exclude': []})
    assert response.status_code == expected, response.text
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(links.c.poll_id)) is None
    if expected == 200:
        assert [r['id'] for r in response.json()['requests']] == created
    else:
        assert 'Wake up' not in response.text
        with paired_store().transaction(read_only=True) as db:
            assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?', created).fetchone()[0] is None
