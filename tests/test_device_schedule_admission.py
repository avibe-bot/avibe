"""Regression cases at the schedule channel's local admission boundaries."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from threading import Event
import time

import pytest

from core.handlers import device_schedule as service, device_schedule_recovery as recovery, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_device_origin  # noqa: F401
from storage.models import agent_runs, agent_sessions, device_schedule_links
from tests.test_device_channel_schedule_flow import create, flow as flow, paired_store, retained_result, started_flow as started_flow
from tests.test_device_channel_service import candidate, enrollment as enrollment
from vibe import ui_device_channel_routes as routes
from vibe.authorization import AuthorizationContext


POLL = {'wait_seconds': 0, 'allow_create': True, 'exclude': []}


@pytest.mark.no_sqlite_template
def test_failed_native_create_with_identifier_stays_removable(started_flow):
    ctx, _, _, post = started_flow
    req = create(ctx)
    claim, = post(routes.CLAIM_PATH, POLL).json()['requests']
    envelope = {k: claim[k] for k in ('id','item_id','generation','lease_token','operation')}
    envelope['receipt'] = dict(contract=1, requestId=claim['id'], operationId=claim['item_id'], kind='alarm',
        state='failed', systemIdentifier='retained-os-identifier', fireAt=claim['args']['fire_at'], timeZone='UTC',
        authorization='authorized', error={'code':'cleanup_pending','message':'Removal is pending.'})
    assert post(routes.RESULT_PATH, envelope).json() == {'device_channel': 1, 'state':'failed'}
    item, = devices.list_items(ctx, 'alarm')['items']
    assert (item['id'], item['state'], item['device_id']) == (req['id'], 'unknown', 'phone')
    assert devices.cancel_item(ctx, 'alarm', item['id'], device='phone')['request']['operation'] == 'alarm.cancel'


@pytest.mark.no_sqlite_template
def test_lost_established_file_is_not_recreated_by_poll(started_flow):
    ctx, _, _, post = started_flow
    create(ctx)
    payload = retained_result(post)
    path = paired_store().path
    path.rename(path.with_suffix('.saved'))
    assert post(routes.CLAIM_PATH, POLL).status_code == 503
    assert post(routes.RESULT_PATH, payload).status_code == 503
    assert not path.exists()


@pytest.mark.parametrize('bad_seen', [-1, 'unreadable', 2**60])
def test_unusable_activity_preserves_native_work(flow, bad_seen):
    ctx, _, _, post = flow
    request = create(ctx)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(last_seen=bad_seen))
    denied = post(routes.CLAIM_PATH, POLL)
    assert (denied.status_code, denied.json()['code']) == (503, 'instance_eligibility_unavailable')
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        devices.show_request(ctx, request['id'])
    recovery._maintain(time.time())
    with paired_store().transaction(read_only=True) as db:
        assert tuple(db.execute('SELECT state,continuation,lease_token FROM channel_requests').fetchone()) == (
            'waiting_for_device','pending',None)
        assert db.execute('SELECT id FROM channel_items').fetchone()[0] == request['id']
    with get_cached_sqlite_engine().begin() as db:
        assert db.scalar(registry.links.select().with_only_columns(registry.links.c.last_seen)) == bad_seen
        db.execute(registry.links.update().values(revoked_at=1))
    denied = post(routes.CLAIM_PATH, POLL)
    assert (denied.status_code, denied.json()['code']) == (403, 'link_revoked')
    recovery._maintain(time.time())
    with paired_store().transaction(read_only=True) as db:
        assert not db.execute('SELECT id FROM channel_items').fetchone()


def test_schedule_cli_editor_floor_not_device_owner(flow):
    _, _, _, _ = flow
    def caller(role, subject, instance):
        return service.Invocation(None, AuthorizationContext(instance_role=role, subject=subject,
                                  instance_id=instance, is_remote=True))
    editor = caller('editor','another-person','instance')
    req = create(editor)
    assert req['device_id'] == 'phone'
    assert devices.list_items(editor, 'alarm')['items'][0]['id'] == req['id']
    for bad in (caller('viewer','another-person','instance'), caller('editor',None,'instance'),
                caller('editor','another-person','elsewhere')):
        with pytest.raises(MobileError, match='instance_access_forbidden'):
            devices.list_items(bad, 'alarm')
    assert devices.cancel_item(editor,'alarm',req['id'])['request']['state'] == 'canceled'


@pytest.mark.parametrize('deny_callback', [False, True])
def test_instance_items_do_not_upgrade_callback_authority(flow, tmp_path, deny_callback):
    from core import scheduled_tasks
    from storage import project_access_service as acl, projects_service, resource_access_service as access
    from tests.test_projects_service import _restrict_project_to

    origin, _, _, _ = flow
    editor = service.Invocation('editor-session', AuthorizationContext(instance_role='editor', instance_id='instance',
        organization_id='org', instance_access_source='email', subject='editor', email='editor@example.invalid', is_remote=True))
    engine = get_cached_sqlite_engine()
    with engine.begin() as db:
        folders = [tmp_path / name for name in ('origin-project', 'editor-project')]
        for folder in folders:
            folder.mkdir()
        other, own = [projects_service.create_project(db, str(folder))['id'] for folder in folders]
        _restrict_project_to(db, other, 'other@example.invalid')
        source = dict(db.execute(agent_sessions.select().where(agent_sessions.c.id == origin.session_id)).mappings().one())
        db.execute(agent_sessions.update().where(agent_sessions.c.id == origin.session_id).values(scope_id=acl.project_scope_id(other)))
        db.execute(agent_sessions.insert().values({**source, 'id': editor.session_id, 'session_anchor': editor.session_id,
            'native_session_id': editor.session_id, 'scope_id': acl.project_scope_id(own)}))
        service._session(db, editor.session_id, editor.authority, edit=True)
        with pytest.raises(MobileError, match='session_not_found'):
            service._session(db, origin.session_id, editor.authority, edit=True)
    foreign = create(origin)
    assert devices.list_items(editor, 'alarm')['items'][0]['id'] == foreign['id']
    assert devices.show_request(editor, foreign['id'])['request']['title'] == 'Wake up'
    assert devices.cancel_item(editor, 'alarm', foreign['id'])['request']['state'] == 'canceled'
    own_request = create(editor)
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0 WHERE id=?', (own_request['id'],))
        snapshot = json.loads(db.execute('SELECT invocation_metadata FROM channel_requests WHERE id=?', (own_request['id'],)).fetchone()[0])
    if deny_callback:
        with engine.begin() as db:
            _restrict_project_to(db, own, 'other@example.invalid')
    recovery.recover(scheduled_tasks.TaskExecutionStore())
    with engine.connect() as db:
        callbacks = {r.source_actor: r for r in db.execute(agent_runs.select())}
    key = access.RESOURCE_USER_CONTEXT_METADATA_KEY
    local = callbacks['device:' + foreign['id']]
    assert local.session_id == origin.session_id and key not in json.loads(local.metadata_json)
    remote = callbacks.get('device:' + own_request['id'])
    if deny_callback:
        assert remote is None
    else:
        assert remote.session_id == editor.session_id
        saved = json.loads(remote.metadata_json)[key]
        assert saved == snapshot[key] and (saved['sub'], saved['vibe_instance_role']) == ('editor', 'editor')


@pytest.mark.parametrize('damage', [{'last_seen': 'unreadable'}, {'epoch': 'unreadable'}])
def test_corrupt_link_does_not_stall_other_phone(flow, damage):
    from core import scheduled_tasks
    from datetime import datetime, timedelta, timezone
    ctx, _, _, _ = flow
    engine = get_cached_sqlite_engine()
    with engine.begin() as db:
        row = db.execute(registry.links.select()).mappings().one()
        db.execute(registry.links.insert().values({**dict(row), 'device_id': 'second', 'epoch': 'b'*32,
                                                   'credential_hash': 'a'*64}))
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    ids = [devices.create_request(ctx, 'alarm.create', {'title': device, 'at': when}, device=device)['request']['id']
           for device in ('phone', 'second')]
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    with engine.begin() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id == 'phone').values(**damage))
    assert recovery.recover(scheduled_tasks.TaskExecutionStore())[1]
    with paired_store().transaction(read_only=True) as db:
        states = {r['id']: (r['state'], r['continuation']) for r in db.execute('SELECT * FROM channel_requests')}
    assert [states[rid] for rid in ids] == [('waiting_for_device', 'pending'), ('expired', 'sent')]
    with engine.connect() as db:
        assert db.execute(agent_runs.select().with_only_columns(agent_runs.c.source_actor)).scalars().all() == ['device:' + ids[1]]


def test_callback_and_existence_probes_use_outstanding_index(flow):
    ctx, _, _, _ = flow
    create(ctx)
    predicate = ("epoch=? AND ended IS NOT NULL AND operation IN ('alarm.create','alarm.cancel',"
                 "'reminder.create','reminder.cancel') AND continuation IN ('pending','claimed')")
    with paired_store().transaction(read_only=True) as db:
        for projection, suffix in [('id', 'ORDER BY ended,id LIMIT 100'), ('1','LIMIT 1')]:
            plan = ' '.join(r[3] for r in db.execute(f'EXPLAIN QUERY PLAN SELECT {projection} FROM channel_requests '
                            f'WHERE {predicate} {suffix}', ('epoch',)))
            assert 'chq_callback_ready' in plan and 'TEMP B-TREE' not in plan, plan


def test_retirement_search_skips_disposed_history_even_on_empty_pass(flow):
    ctx, _, _, _ = flow
    create(ctx)
    with paired_store().transaction() as db:
        retired = db.execute('SELECT * FROM channel_epochs').fetchone()
        for expected in (1, 0):
            traced = []
            db.set_trace_callback(traced.append)
            try:
                queue.retire(db, retired, time.time())
            finally:
                db.set_trace_callback(None)
            sql, = (stmt for stmt in traced if stmt.lstrip().upper().startswith('SELECT * FROM CHANNEL_REQUESTS')
                    and 'LIMIT 100' in stmt.upper())
            plan = ' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + sql))
            assert 'SEARCH channel_requests USING INDEX chq_retiring_mixed (epoch=?)' in plan, plan
            assert 'TEMP B-TREE' not in plan
            assert db.execute('SELECT count(*) FROM channel_requests WHERE ended IS NULL').fetchone()[0] == 0
            assert sum(stmt.startswith('UPDATE channel_requests SET state=') for stmt in set(traced)) == expected


@pytest.mark.no_sqlite_template
def test_claim_waits_for_registry_admission_and_sees_committed_archive(started_flow):
    ctx, _, provider, post = started_flow
    req = create(ctx)
    started = Event()
    provider.prepare_schedule_proof = lambda: started.set() or True
    with ThreadPoolExecutor(max_workers=1) as worker, get_cached_sqlite_engine().connect() as other:
        other.exec_driver_sql('BEGIN IMMEDIATE')
        other.execute(agent_sessions.update().where(agent_sessions.c.id=='source').values(status='archived'))
        result = worker.submit(post, routes.CLAIM_PATH, {**POLL, 'request_id':req['id']})
        try:
            assert started.wait(3)
        finally:
            other.commit()
        assert result.result(5).json() == {'device_channel': 1, 'requests':[]}
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests').fetchone()[0] is None


@pytest.mark.no_sqlite_template
def test_age_after_candidate_scan_rolls_back_first_lease(started_flow, monkeypatch):
    ctx, proof, _, post = started_flow
    create(ctx)
    claim = queue.claim
    def scan(*args, **kwargs):
        result = claim(*args, **kwargs)
        assert result['requests']
        proof.age_seconds = 180
        return result
    monkeypatch.setattr(queue, 'claim', scan)
    assert post(routes.CLAIM_PATH, POLL).json()['code'] == 'instance_eligibility_unavailable'
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests').fetchone()[0] is None


@pytest.mark.parametrize('case', ['absent', 'conflict', 'mismatch', 'stale_terminal'])
@pytest.mark.no_sqlite_template
def test_result_refusal_rechecks_proof_before_disclosure(started_flow, monkeypatch, case):
    ctx, proof, _, post = started_flow
    request = create(ctx)
    claim, = post(routes.CLAIM_PATH, POLL).json()['requests']
    payload = {k: claim[k] for k in ('id', 'item_id', 'generation', 'lease_token', 'operation')}
    payload['receipt'] = dict(contract=1, requestId=request['id'], operationId=claim['item_id'], kind='alarm',
        state='scheduled', systemIdentifier='fixture', fireAt=claim['args']['fire_at'], timeZone='UTC',
        authorization='authorized', error=None)
    if case in ('conflict', 'stale_terminal'):
        assert post(routes.RESULT_PATH, payload).json() == {'device_channel': 1, 'state':'done'}
        if case == 'conflict':
            payload['receipt']['systemIdentifier'] = 'different'
        else:
            payload['lease_token'] = 'X'*43
    elif case == 'absent':
        payload['id'] = payload['receipt']['requestId'] = 'invisible'
    else:
        payload['generation'] += 1
    pending = create(ctx)
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0 WHERE id=?', (pending['id'],))
    states = []
    original = service._result_evidence
    def observe(private, *args):
        states.append(private.execute('SELECT state FROM channel_requests WHERE id=?', (pending['id'],)).fetchone()[0])
        if len(states) == 2:
            proof.age_seconds = 180
        return original(private, *args)
    monkeypatch.setattr(service, '_result_evidence', observe)
    response = post(routes.RESULT_PATH, payload)
    assert states == ['waiting_for_device', 'waiting_for_device']
    assert (response.status_code, response.json()) == (503, {'device_channel': 1, 'ok':False,'code':'instance_eligibility_unavailable'})
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT state FROM channel_requests WHERE id=?', (pending['id'],)).fetchone()[0] == 'waiting_for_device'


@pytest.mark.parametrize('field,value', [('kind', []), ('state', {}), ('authorization', []), ('timeZone', '/UTC'),
                                         ('fireAt', '0001-01-01T00:00:00+01:00')])
def test_receipt_grammar_never_opens_admission(monkeypatch, field, value):
    monkeypatch.setattr(service, '_release', lambda **kw: pytest.fail('looked up an invalid envelope'))
    receipt = dict(contract=1, requestId='r', operationId='i', kind='alarm', state='scheduled',
                   authorization='authorized', systemIdentifier='s', timeZone='UTC', fireAt=None, error=None)
    receipt[field] = value
    with pytest.raises(MobileError, match='invalid_receipt'):
        service.result(None, dict(id='r', item_id='i', generation=1, operation='alarm.create',
                                  lease_token='A'*43, receipt=receipt))


@pytest.mark.parametrize('entry', ['progress', 'result'])
def test_lease_grammar_never_opens_admission(monkeypatch, entry):
    monkeypatch.setattr(service, '_release', lambda **kw: pytest.fail('looked up an invalid lease'))
    extra = {'phase':'waiting_for_user'} if entry == 'progress' else dict(item_id='i', generation=1,
                                                                         operation='alarm.create', receipt={})
    with pytest.raises(MobileError, match='invalid_payload'):
        getattr(service, entry)(None, dict(id='r', lease_token='é'*43, **extra))


@pytest.mark.no_sqlite_template
def test_manifest_fences_first_claim_not_sticky_or_removal(started_flow):
    ctx, _, _, post = started_flow
    first = create(ctx)
    retained, = post(routes.CLAIM_PATH, POLL).json()['requests']
    second = devices.create_request(ctx,'alarm.create',{'title':'Another', 'at':first['fire_at']})['request']
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(manifest=json.dumps({'timezone':'UTC','capabilities':{}})))
    assert not post(routes.CLAIM_PATH,{**POLL,'request_id':second['id']}).json()['requests']
    assert post(routes.CLAIM_PATH,{**POLL,'request_id':first['id']}).json()['requests'] == [retained]
    cleanup = devices.cancel_item(ctx,'alarm',first['id'])['request']
    removal, = post(routes.CLAIM_PATH, {**POLL,'allow_create':False,'request_id':cleanup['id']}).json()['requests']
    assert removal['item_id'] == first['id']


@pytest.mark.parametrize('exit_path', ['disconnect', 'cancel'])
def test_poll_detach_does_not_take_commit_guard_on_event_loop(monkeypatch, exit_path, serving_device_origin):
    from threading import get_ident
    on_loop = get_ident()
    started, disconnected, release = Event(), Event(), Event()
    callers = []
    original = service.PollAttachment.set
    def detach(self):
        callers.append(get_ident())
        disconnected.set()
        original(self)
    monkeypatch.setattr(service.PollAttachment, 'set', detach)
    class Request:
        async def receive(self):
            if exit_path == 'cancel':
                await asyncio.Future()
            await asyncio.to_thread(started.wait, 2)
            return {'type':'http.disconnect'}
    from storage.device_cutover import open_paired_source
    def work(_token, _data, *, detached, open_source, recheck):
        assert open_source is open_paired_source
        with detached.guard:
            started.set()
            assert release.wait(3)
    async def exercise():
        from vibe.ui_server import device_listener_ticket
        ticket = await device_listener_ticket()
        assert ticket and ticket[2] == serving_device_origin
        task = asyncio.create_task(routes._attached_claim(Request(), work, None, {}, open_source=open_paired_source, ticket=ticket))
        assert await asyncio.to_thread(started.wait, 2)
        if exit_path == 'cancel':
            task.cancel()
        try:
            assert await asyncio.to_thread(disconnected.wait, 2)
            assert all(t != on_loop for t in callers)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert all(t != on_loop for t in callers)
    asyncio.run(exercise())


@pytest.mark.no_sqlite_template
def test_disconnect_notifies_worker_before_it_can_lease(started_flow, monkeypatch):
    ctx, _, _, post = started_flow
    disconnected = Event()
    class Request:
        async def receive(self):
            while not disconnected.is_set():
                await asyncio.sleep(.001)
            return {'type':'http.disconnect'}
    # Capture the test fixture's native credential at its local serving boundary.
    original = service.claim_once
    seen = []
    def capture(token, data, **kw):
        seen.append(token)
        return original(token, data, **kw)
    monkeypatch.setattr(service,'claim_once',capture)
    assert post(routes.CLAIM_PATH,POLL).json() == {'device_channel': 1, 'requests':[]}
    real_wait = service.device_poll_wake.wait
    def sleeping(*args):
        create(ctx)
        disconnected.set()
        real_wait(*args)
    monkeypatch.setattr(service.device_poll_wake, 'wait', sleeping)
    async def run():
        from storage.device_cutover import open_paired_source
        from vibe.ui_server import device_listener_ticket
        ticket = await device_listener_ticket()
        assert ticket
        task = asyncio.create_task(routes._attached_claim(Request(),original,seen[0],{**POLL,'wait_seconds':5},
                                                          open_source=open_paired_source, ticket=ticket))
        while not disconnected.is_set():
            await asyncio.sleep(.001)
        with pytest.raises(MobileError, match='poll_detached'):
            from tests.fixtures.device_test_helpers import ASYNC_WAIT_TIMEOUT_SECONDS

            await asyncio.wait_for(task, ASYNC_WAIT_TIMEOUT_SECONDS)
    asyncio.run(run())
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests').fetchone()[0] is None


@pytest.mark.parametrize('legacy,code', [(False,'device_not_linked'),(True,'app_update_required')])
def test_explicit_proven_unlinked_or_legacy_target(flow, monkeypatch, legacy, code):
    from core.handlers import device_discovery
    _, _, provider, _ = flow
    ctx = service.Invocation('source',AuthorizationContext(instance_role='owner', subject='person', instance_id='instance', is_remote=True))
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(revoked_at=1))
        if legacy:
            db.execute(device_schedule_links.insert().values(operation_id='prior',registry_binding='binding',
                       registry_subject='person',registry_device='phone'))
    provider.prepare_schedule_proof = lambda: pytest.fail('unlinked target fetched proof')
    monkeypatch.setattr(service, 'MobileStore', lambda **kw: pytest.fail('unlinked target opened private storage'))
    signed = device_discovery._signed
    def projection(db, *args):
        assert db.connection.driver_connection.in_transaction
        with get_cached_sqlite_engine().begin() as other:
            other.execute(registry.sessions.update().values(expires_at=0))
        return signed(db, *args)
    monkeypatch.setattr(device_discovery, '_signed', projection)
    with pytest.raises(MobileError, match=code):
        devices.create_request(ctx,'alarm.create',{},device='phone')
    with pytest.raises(MobileError, match='device_unavailable'):
        devices.create_request(ctx,'alarm.create',{},device='phone')


def test_retire_delayed_epoch_after_relink_and_collect(flow, enrollment):
    ctx, _, _, _ = flow
    old = create(ctx)
    with paired_store().transaction() as private:
        private.execute('UPDATE channel_requests SET lease_token=? WHERE id=?', ('a' * 43, old['id']))
        private.execute("UPDATE channel_items SET state='set' WHERE id=?",(old['id'],))
    with get_cached_sqlite_engine().begin() as db:
        registry.revoke(db, registry.links.c.device_id=='phone', int(time.time()))
    token, challenge = candidate()
    admission = devices.issue_link(enrollment,'instance',{'challenge':challenge})
    devices.redeem_link({'code':admission['code'],'credential':token},None)
    devices.report_manifest(token, {'contract':1,'app_version':'1','os_version':'1','timezone':'UTC','capabilities':{'alarm':'authorized'}})
    new = create(ctx)
    recovery._maintain(time.time())
    with paired_store().transaction() as db:
        records = {r['id']:r for r in db.execute('SELECT * FROM channel_requests')}
        assert records[old['id']]['continuation'] == 'consumed' and records[old['id']]['state'] == 'canceled'
        assert records[old['id']]['epoch'] != records[new['id']]['epoch']
        assert records[new['id']]['state'] == 'waiting_for_device'
        assert not db.execute('SELECT 1 FROM channel_items WHERE epoch=?',(records[old['id']]['epoch'],)).fetchone()
        assert db.execute('SELECT args FROM channel_items WHERE id=?',(new['id'],)).fetchone()
        at = records[old['id']]['collect_at']
        assert at >= time.time()+604798
        queue.collect(db,at-1)
        assert db.execute('SELECT 1 FROM channel_requests WHERE id=?',(old['id'],)).fetchone()
        queue.collect(db,at)
        assert not db.execute('SELECT 1 FROM channel_requests WHERE id=?',(old['id'],)).fetchone()
        assert db.execute('SELECT 1 FROM channel_requests WHERE id=?',(new['id'],)).fetchone()


def test_retire_after_callback_selection_blocks_admission(flow, monkeypatch):
    from core import scheduled_tasks
    ctx, _, _, _ = flow
    create(ctx)
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    original = service._release
    @contextmanager
    def retired(**kw):
        if kw.get('callback'):
            with get_cached_sqlite_engine().begin() as other:
                registry.revoke(other, registry.links.c.device_id == 'phone', int(time.time()))
        with original(**kw) as serving:
            yield serving
    monkeypatch.setattr(service,'_release',retired)
    with pytest.raises(MobileError, match='device_unavailable'):
        recovery.recover(scheduled_tasks.TaskExecutionStore())
    with get_cached_sqlite_engine().connect() as db:
        assert not db.execute(agent_runs.select()).first()


def test_callback_admission_and_retry_after_committed_run(flow, monkeypatch):
    from core import scheduled_tasks
    ctx, _, _, _ = flow
    req = create(ctx)
    store = scheduled_tasks.TaskExecutionStore()
    with get_cached_sqlite_engine().begin() as db:
        db.execute(service.settings.insert().values(binding='binding',subject='person',device_id='phone',schedule_on=0))
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    original = service._release
    @contextmanager
    def interrupt(**kw):
        with original(**kw) as serving:
            yield serving
        with get_cached_sqlite_engine().connect() as db:
            if db.scalar(agent_runs.select().with_only_columns(agent_runs.c.id).where(agent_runs.c.source_actor=='device:'+req['id'])):
                raise InterruptedError
    monkeypatch.setattr(service,'_release',interrupt)
    with pytest.raises(InterruptedError):
        recovery.recover(store)
    with get_cached_sqlite_engine().begin() as db:
        row, = db.execute(agent_runs.select()).mappings()
        db.execute(agent_runs.update().where(agent_runs.c.id==row['id']).values(status='completed'))
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT continuation FROM channel_requests').fetchone()[0] == 'claimed'
    monkeypatch.setattr(service,'_release',original)
    recovery.recover(store)
    with get_cached_sqlite_engine().connect() as db:
        recovered, = db.execute(agent_runs.select()).mappings()
        assert (recovered['id'], recovered['status']) == (row['id'], 'completed')
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT continuation FROM channel_requests').fetchone()[0] == 'sent'


def test_receipt_stage_passes_only_reused_true_beside_request_facts():
    from core.handlers.device_schedule_admission import AcceptedReceipt

    row = {'id': 'dreq_1', 'capability': 'alarm', 'operation': 'alarm.cancel', 'device_id': 'phone', 'device': 'Phone',
           'state': 'waiting_for_device', 'notified': False, 'secret': 'dropped'}
    receipt = AcceptedReceipt()
    receipt.stage({'request': row, 'reused': True})
    assert receipt.pending == {'request': AcceptedReceipt.facts(row), 'reused': True}
    # Anything else still has to be a request: another key, a non-request value, or a reused that is not True.
    for bad in ({'request': row, 'other': True}, {'request': 'text'}, {'request': ['x']}, {'request': row, 'reused': False},
                {'request': row, 'reused': 1}, {'request': row, 'reused': {'a': 1}}):
        with pytest.raises((TypeError, KeyError)):
            AcceptedReceipt().stage(bad)
