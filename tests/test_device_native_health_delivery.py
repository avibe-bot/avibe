"""Exercise the receiving boundary, not a second Agent producer or dispatcher."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import secrets
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from core import device_channel_release, device_poll_wake, inbox_events, scheduled_tasks
from core.handlers import device_schedule as schedule, device_schedule_recovery as recovery, devices
from core.handlers.device_health_transaction import live_writer
from core.mobile_health_contract import METRICS, MobileError
from storage import device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore
from storage.models import agent_runs, agent_sessions
from tests.device_channel_fixture import accept_instance_account, enable_channel
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_publication import index, legacy_phone
from tests.test_instance_device_registry import ORIGIN, client, csrf_headers, login, mock_device_access
from tests.test_mobile_health import upload_payload
from vibe import permissions, ui_device_channel_routes as routes, ui_server

POLL = {'wait_seconds': 0, 'allow_create': True, 'exclude': []}
MANIFEST = dict(contract=1, app_version='1', os_version='1', timezone='UTC', capabilities={'health': 'available'})


@pytest.fixture
def delivery_pair(phones, install, monkeypatch):
    from tests.fixtures.device_serving_origin import serving_paired_origin
    enable_channel(monkeypatch)
    with serving_paired_origin(monkeypatch, install) as (origin, controller):
        with httpx.Client(base_url=origin, trust_env=False, timeout=40) as native:
            yield native, controller


@pytest.fixture
def delivery(phones, monkeypatch, tmp_path, delivery_pair):
    store, add = phones
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)  # never publish to a real service
    phone = add('member', 'target').enroll()
    accept_instance_account(phone.ctx.instance_id, 'member', 'viewer')
    with phone.writer() as w:
        owner = w.owner
    # B's already established, independently eligible scheduling proof. No service IPC.
    proof = SimpleNamespace(instance_id=owner.instance, owner_subject=owner.subject, binding=owner.binding,
                            pairing_epoch=owner.pairing_epoch, age_seconds=1,
                            decision_wall=lambda *, wall, elapsed: wall())
    monkeypatch.setattr(schedule, 'mobile_read_proof', SimpleNamespace(prepare_schedule_proof=lambda: True,
                        validate_schedule_proof_locked=lambda *_: proof))
    with get_cached_sqlite_engine().begin() as db:
        stamp = datetime.now(timezone.utc).isoformat()
        from storage import project_access_service, projects_service
        project = projects_service.create_project(db, str(tmp_path))['id']
        db.execute(agent_sessions.insert().values(id='origin', agent_backend='fixture', agent_variant='default',
                   scope_id=project_access_service.project_scope_id(project), session_anchor='origin', native_session_id='origin', status='active', metadata_json='{}',
                   created_at=stamp, updated_at=stamp))
    return store, phone, delivery_pair[0]


def bearer(phone):
    return {'Authorization': 'Bearer '+phone.token}


def result(claim, receipt):
    return {**{k: claim[k] for k in ('id', 'operation', 'lease_token', 'generation', 'item_id')}, 'receipt': receipt}


def schedule_caller(phone, session=None):
    # The fixture projects viewer read access on the phone. The request's
    # invocation has the scheduling floor, for that same signed subject.
    return schedule.Invocation(session, replace(phone.ctx, instance_role='member',
                                                instance_access_source='email', email='member@example.invalid'))


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_signed_partial_consent_first_manifest_and_exact_legacy_receipt(delivery, install, monkeypatch, delivery_pair):
    store, p, native = delivery
    # Model the switch preserving a released ID, not its provenance or a synthetic grant.
    new = queue._enqueue
    preserved = 'mreq_' + secrets.token_hex(16)
    with monkeypatch.context() as patch:
        patch.setattr(queue, '_enqueue', lambda *a, **kw: new(*a, **{**kw, 'request_id': preserved}))
        assert p.enqueue(session='origin') == preserved
    with store.transaction(read_only=True) as db:
        stable = queue.lookup(db, p.epoch, preserved)['callback_run']
    auth = bearer(p)
    post = lambda path, data: native.post(path, headers=auth, json=data)
    claim, = post(routes.CLAIM_PATH, {**POLL, 'request_id': preserved}).json()['requests']
    assert set(claim) == {'id','operation','item_id','instance_id','device_id','link_epoch','session_id','generation',
                          'lease_token','deadline_at','lease_expires_at','args','display_id'}
    assert claim['args'] == {'metrics': list(METRICS), 'confirmed_metrics': [], 'notice': 2}
    assert claim['id'] == preserved and claim['item_id'] is None
    rights = {'member': ('viewer', 'email')}
    mock_device_access(monkeypatch, rights)
    signed = client(login(install, 'member', 'viewer', installation='target'))
    approval = {**{k: claim[k] for k in ('id','display_id')}, 'metrics': ['steps']}
    path = routes.SIGNED_APPROVAL_PATH
    viewer = signed.post(path, base_url=ORIGIN, headers=csrf_headers(signed, ORIGIN), json=approval)
    assert viewer.status_code == 403 and viewer.json()['code'] == 'health_connect_members_only'
    rights['member'] = ('member', 'email')
    signed = client(login(install, 'member', 'member', installation='target'))
    assert signed.post(path, base_url=ORIGIN, json=approval).status_code == 403
    headers = csrf_headers(signed, ORIGIN)
    issue = signed.post(path, base_url=ORIGIN, headers=headers, json=approval)
    assert issue.status_code == 200, issue.text
    accept_instance_account(p.ctx.instance_id, 'member', 'viewer')  # the Session checks below are a viewer's
    scope = {'id': preserved, 'lease_token': claim['lease_token']}
    consent = {**scope, 'metrics':['steps'], 'approval':issue.json()['approval']}
    committed = post(routes.CONSENT_PATH, consent)
    assert committed.status_code == 200, committed.text
    gid = committed.json()['grant_id']
    manifest = native.put(routes.MANIFEST_PATH, headers=auth, json={**MANIFEST, 'capabilities': {}}).json()
    assert manifest['grant_id'] == gid and manifest['history'] == {'version':1, 'from':None, 'complete':False, 'accepted_seq':0}
    with store.transaction(read_only=True) as private:
        assert private.execute('SELECT applied FROM channel_health_proposals WHERE id=?', (gid,)).fetchone()[0] == 1
    receipt = result(claim, {'outcome':'succeeded', 'result':{'metrics':{'steps':'empty'}}})
    assert post(routes.RESULT_PATH, receipt).json()['code'] == 'incomplete_window'
    today = datetime.now(timezone.utc).date().isoformat()
    data = {**upload_payload(seq=4, day=today, names=['steps'], empty=True), 'stream':'recent', 'grant_id':gid}
    ack = native.put(routes.DAYS_PATH, headers=auth, json=data).json()
    assert (ack['grant_id'], ack['accepted_seq']) == (gid, 4)
    hist = native.put(routes.DAYS_PATH, headers=auth, json=dict(grant_id=gid, stream='history', device_seq=1,
                                                               metrics=['steps'], complete=True)).json()
    assert hist['grant_id'] == gid and hist['history']['complete']
    assert native.put(routes.DAYS_PATH, headers=auth, json={**data, 'grant_id':'0'*32}).json()['code'] == 'grant_retired'
    # A local Session ACL loss blocks fresh disclosure but not status-only progress or receipt replay.
    from tests.test_projects_service import _restrict_project_to
    with get_cached_sqlite_engine().begin() as db:
        scope_id = db.scalar(agent_sessions.select().with_only_columns(agent_sessions.c.scope_id)
                             .where(agent_sessions.c.id == 'origin'))
        _restrict_project_to(db, scope_id.rsplit('::', 1)[-1], 'elsewhere@example.invalid')
    assert native.put(routes.MANIFEST_PATH, headers=auth, json=MANIFEST).json()['grant_id'] == gid
    assert post(routes.CLAIM_PATH, {**POLL,'request_id':preserved}).json() == {'requests':[], 'device_channel':1}
    assert post(routes.PROGRESS_PATH, {**scope, 'phase':'waiting_for_user'}).json() == {'state':'waiting_for_user', 'device_channel':1}
    assert post(routes.RESULT_PATH, receipt).json() == {'state':'done', 'device_channel':1}
    assert post(routes.RESULT_PATH, receipt).json() == {'state':'done', 'device_channel':1}
    out_of_scope = result(claim, {'outcome':'succeeded', 'result':{'metrics':{'sleep':'empty'}}})
    assert post(routes.RESULT_PATH, out_of_scope).json()['code'] == 'invalid_payload'
    conflict = result(claim, {'outcome':'failed', 'error':{'code':'internal'}})
    assert post(routes.RESULT_PATH, conflict).json()['code'] == 'receipt_conflict'
    import asyncio
    scheduler = scheduled_tasks.ScheduledTaskService(delivery_pair[1], request_store=scheduled_tasks.TaskExecutionStore())
    # The callback is owed. Point ingress at a bound but non-listening socket: neither a
    # stale wake nor periodic reconciliation may turn the obligation into a Run here.
    import socket
    with socket.socket() as unavailable, monkeypatch.context() as moved:
        unavailable.bind(('127.0.0.1', 0))
        moved.setenv('VIBE_UI_PORT', str(unavailable.getsockname()[1]))
        moved.setattr(scheduler, '_request_mobile_probe', lambda **_: pytest.fail('unproved wake queued delivery'))
        asyncio.run(scheduler._device_channel_wake())
        asyncio.run(scheduler._reconcile_device_channel())
        with get_cached_sqlite_engine().connect() as db:
            assert db.execute(agent_runs.select().where(agent_runs.c.source_actor=='device:'+preserved)).first() is None
        with store.transaction(read_only=True) as db:
            pending = queue.lookup(db, p.epoch, preserved)
            assert pending['callback_run'] == stable and pending['continuation'] not in {'sent', 'consumed'}
    for _ in range(2):
        asyncio.run(scheduler._reconcile_device_channel())
        with get_cached_sqlite_engine().connect() as db:
            run = db.execute(agent_runs.select().where(agent_runs.c.source_actor=='device:'+preserved)).mappings().one()
            assert (run['id'], run['source_kind'], run['session_id']) == (stable, 'callback', 'origin')
        with store.transaction(read_only=True) as db:
            req = queue.lookup(db, p.epoch, preserved)
            assert (req['continuation'], req['callback_run']) == ('sent', stable)


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_conflicting_success_after_failure_checks_only_this_connects_approval(delivery):
    _, phone, native = delivery
    claim, _, _ = phone.setup(['steps'])
    def submit(receipt):
        return native.post(routes.RESULT_PATH, headers=bearer(phone), json=result(claim, receipt))
    failure = {'outcome':'failed', 'error':{'code':'internal'}}
    assert submit(failure).json() == {'state':'failed', 'device_channel':1}
    phone.setup(['sleep'])  # sleep is now confirmed, but was never approved for the first attempt
    assert submit(failure).json() == {'state':'failed', 'device_channel':1}
    for metric, expected in [('sleep', 'invalid_payload'), ('steps', 'receipt_conflict')]:
        reply = submit({'outcome':'succeeded','result':{'metrics':{metric:'empty'}}})
        assert reply.json()['code'] == expected


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_old_health_offer_cannot_settle_or_disclose_the_replacement(delivery, phones):
    _, phone, native = delivery
    winner = phone.claim(phone.enqueue())
    old = phone.claim(phone.enqueue(session='origin'))
    phone.consume(winner, ['steps'], phone.approve(winner, ['steps']))
    fresh = phone.claim(old['id'])
    assert fresh['lease_token'] != old['lease_token']
    failure = {'outcome': 'failed', 'error': {'code': 'internal'}}
    def submit(claim, caller=phone):
        reply = native.post(routes.RESULT_PATH, headers=bearer(caller), json=result(claim, failure))
        return reply.status_code, reply.json()

    assert submit(old) == (409, {'ok': False, 'code': 'claim_mismatch', 'device_channel': 1})
    assert submit(fresh) == (200, {'state': 'failed', 'device_channel': 1})
    assert submit(old) == (410, {'ok': False, 'code': 'request_terminal', 'device_channel': 1})
    assert submit({**old, 'generation': 2}) == (409, {'ok': False, 'code': 'claim_mismatch', 'device_channel': 1})
    assert submit(fresh) == (200, {'state': 'failed', 'device_channel': 1})
    _, add = phones
    other = add('owner', 'other').enroll()
    assert submit(old, other) == (404, {'ok': False, 'code': 'request_not_found', 'device_channel': 1})


def test_adoption_uses_indexed_prior_and_returns_existing_history(phones, monkeypatch, delivery_pair):
    store, add = phones
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    p = add('owner', 'legacy')
    old, identity = legacy_phone(store,p)
    store.upload(store.authenticate(old['credential'],identity), dict(upload_payload(names=['steps'],seq=5), stream='recent'))
    index(store)
    raw, code = p.admission()
    native, _ = delivery_pair
    reply = native.post(routes.REDEEM_PATH, headers={'Authorization':'Bearer '+old['credential']},
                        json={'code':code,'credential':raw})
    assert reply.status_code == 200
    assert reply.json()['device_id'] == p.device
    reported = native.put(routes.MANIFEST_PATH, headers={'Authorization':'Bearer '+raw}, json=MANIFEST)
    assert reported.status_code == 200
    manifest = reported.json()
    assert manifest['link_epoch'] == reply.json()['link_epoch']
    assert manifest['history']['from'] and manifest['grant_id']


@pytest.mark.parametrize('proved', [False, True])
def test_ingress_rejects_locally_before_cloud_or_private_open(install, monkeypatch, proved, request):
    from storage.importer import ensure_sqlite_state
    ensure_sqlite_state()
    assert device_channel_release.SHIPS_V1 is True
    if proved:
        c, _ = request.getfixturevalue('delivery_pair')
    else:
        c = ui_server.app.test_client()
    def forbidden(*a, **kw):
        pytest.fail('unadmitted request opened private storage or contacted Cloud')
    monkeypatch.setattr(devices,'live_owner',forbidden)
    monkeypatch.setattr(MobileStore,'__init__',forbidden)
    monkeypatch.setattr(queue,'snapshot',forbidden)
    auth = {'Authorization': 'Bearer '+secrets.token_urlsafe(32)}
    lease = secrets.token_urlsafe(32)
    for method, path, data in [('PUT',routes.MANIFEST_PATH,MANIFEST), ('PUT',routes.DAYS_PATH,{}),
            ('POST',routes.CONSENT_PATH,dict(id='r',lease_token=lease,metrics=['steps'],approval=lease)),
            ('POST',routes.REDEEM_PATH,dict(code=lease,credential=lease)), ('POST',routes.CLAIM_PATH,POLL),
            ('POST',routes.PROGRESS_PATH,dict(id='r',lease_token=lease,phase='waiting_for_user')),
            ('POST',routes.RESULT_PATH,dict(id='r',lease_token=lease,item_id=None,operation='health.connect',
                                          generation=1,receipt={'outcome':'failed','error':{'code':'internal'}}))]:
        response = c.request(method, path, headers=auth, json=data)
        assert response.headers['cache-control'] == 'no-store'
        if proved:
            assert response.status_code == 401 and response.json()['device_channel'] == 1
        else:
            assert response.status_code == 503 and response.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0,
            }
    if proved:
        response = c.put(routes.DAYS_PATH, headers={**auth,'Content-Type':'application/json'}, content=b' '* (256*1024+1))
        assert response.status_code == 413


def test_mixed_poll_reselects_cancellation_after_failed_live_get(delivery, monkeypatch):
    store, p, _ = delivery
    health = p.enqueue()
    ctx = schedule_caller(p)
    devices.report_manifest(p.token, {**MANIFEST, 'capabilities':{'alarm':'authorized','health':'available'}})
    from tests.test_device_instance_pool import args
    item = devices.create_request(ctx, 'alarm.create', args('Existing'))['request']['id']
    held, = schedule.claim_once(p.token, {**POLL,'request_id':item})['requests']
    fresh = devices.create_request(ctx, 'alarm.create', args('New'))['request']['id']
    def unavailable(_):
        raise permissions.PermissionsUnavailableError('fixture outage')
    monkeypatch.setattr(permissions, '_get_current_permissions', unavailable)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        schedule.claim_once(p.token, {**POLL, 'request_id':health})
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,fresh)['lease_token'] is None
    seen = []
    def outage(_):
        # The GET holds no writer. New cancellation outranks the existing create.
        seen.append(devices.cancel_item(ctx, 'alarm', item)['request']['id'])
        raise permissions.PermissionsUnavailableError('fixture outage')
    monkeypatch.setattr(permissions, '_get_current_permissions', outage)
    claim, = schedule.claim_once(p.token, {**POLL,'exclude':[held['lease_token']]})['requests']
    assert seen == [claim['id']] and claim['operation'] == 'alarm.cancel'
    with store.transaction(read_only=True) as db:
        req = queue.lookup(db,p.epoch,health)
        assert req['lease_token'] is None and req['state'] == 'waiting_for_device'


@pytest.mark.parametrize('denial', [permissions.PermissionsBackendError(403, {}),
                                    permissions.PermissionsInvalidResponseError('invalid projection')])
def test_contrary_live_answer_never_uses_surviving_schedule_proof(delivery, monkeypatch, denial):
    from tests.test_device_instance_pool import args
    store, p, _ = delivery
    devices.report_manifest(p.token, {**MANIFEST, 'capabilities':{'alarm':'authorized','health':'available'}})
    p.enqueue()
    ctx = schedule_caller(p)
    alarm = devices.create_request(ctx, 'alarm.create', args('Waiting'))['request']['id']
    def refused(_):
        raise denial
    monkeypatch.setattr(permissions, '_get_current_permissions', refused)
    monkeypatch.setattr(permissions, '_observe_health_owner', lambda _: None)  # optional invalidation missed
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        schedule.claim_once(p.token, POLL)
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,alarm)['lease_token'] is None


def test_only_the_owning_family_expires_work_and_ready_health_is_not_skipped(delivery):
    from tests.test_device_instance_pool import args
    store, p, _ = delivery
    devices.report_manifest(p.token, {**MANIFEST, 'capabilities':{'alarm':'authorized','health':'available'}})
    ctx = schedule_caller(p)
    old = devices.create_request(ctx, 'alarm.create', args('Earlier'))['request']['id']
    rid = p.enqueue()
    tail = devices.create_request(ctx, 'alarm.create', args('Later'))['request']['id']
    with store.transaction() as db:
        queue.update_request(db,queue.lookup(db,p.epoch,old),'deadline=?',(time.time()-1,))
    # Enqueue and exact Health claim both leave the due alarm unchanged.
    second = p.enqueue()
    claim, = schedule.claim_once(p.token, {**POLL,'request_id':second})['requests']
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,old)['state'] == 'waiting_for_device'
    options = {**POLL, 'exclude':[claim['lease_token']]}
    assert schedule.claim_once(p.token, options)['requests'][0]['id'] == rid
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,old)['state'] == 'waiting_for_device'
        assert queue.lookup(db,p.epoch,tail)['lease_token'] is None
    assert schedule.claim_once(p.token, {**POLL,'request_id':tail})['requests'][0]['id'] == tail
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,old)['state'] == 'expired'


def test_parked_http_claim_rechecks_origin_before_leasing(delivery, monkeypatch):
    import asyncio
    import socket
    _, phone, native = delivery
    loops = []
    ticket = ui_server.device_listener_ticket

    async def observe_ticket():
        loops.append(asyncio.get_running_loop())
        return await ticket()

    monkeypatch.setattr(ui_server, 'device_listener_ticket', observe_ticket)
    parked = threading.Event()
    original = device_poll_wake.wait

    def wait(*args):
        parked.set()
        return original(*args)

    monkeypatch.setattr(device_poll_wake, 'wait', wait)
    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(native.post, routes.CLAIM_PATH, headers=bearer(phone), json={**POLL, 'wait_seconds': 15})
        assert parked.wait(5)
        with socket.socket() as absent, monkeypatch.context() as moved:
            absent.bind(('127.0.0.1', 0))
            moved.setenv('VIBE_UI_PORT', str(absent.getsockname()[1]))
            rid = phone.enqueue()
            refusal = held.result(5)
            assert refusal.status_code == 503 and refusal.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
            assert int(refusal.headers['Retry-After']) > 0
            assert len(loops) >= 2 and all(loop is loops[0] for loop in loops)
    claim, = native.post(routes.CLAIM_PATH, headers=bearer(phone), json={**POLL, 'request_id': rid}).json()['requests']
    assert claim['id'] == rid


def test_parked_poll_observes_only_committed_enqueue(delivery, monkeypatch):
    _, p, _ = delivery
    condition = device_poll_wake._condition
    parked = threading.Event()
    wait = condition.wait
    def sleep(timeout):
        parked.set()
        assert wait(timeout), 'timed out instead of receiving the commit notification'
        return True
    monkeypatch.setattr(condition, 'wait', sleep)
    rearmed = []
    monkeypatch.setattr(recovery,'changed',lambda: rearmed.append(True))
    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(schedule.claim_once, p.token, {**POLL,'wait_seconds':15})
        assert parked.wait(5)
        with pytest.raises(RuntimeError), live_writer() as w:
            w.enqueue(p.ctx.subject,p.device,p.epoch,'health.connect',None,None)
            raise RuntimeError('rollback')
        assert not rearmed and not held.done()
        rid = p.enqueue()
        assert held.result(5)['requests'][0]['id'] == rid and rearmed == [True]


@pytest.mark.parametrize('archived', [False, True])
@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_restart_reconciles_covered_sibling_before_its_deadline(delivery, archived):
    store, p, native = delivery
    first = p.enqueue()
    sibling = p.enqueue(session='origin')
    winner, = native.post(routes.CLAIM_PATH, headers=bearer(p), json={**POLL, 'request_id':first}).json()['requests']
    names = list(METRICS)
    p.consume(winner, names, p.approve(winner,names))
    # No consent replay, manifest, upload or intervening claim materializes the publication.
    with store.transaction(read_only=True) as db:
        before = queue.lookup(db,p.epoch,sibling)
        assert before['deadline'] > time.time() and before['state'] == 'waiting_for_device'
    stale = {**result(winner, {'outcome': 'failed', 'error': {'code': 'internal'}}), 'id': sibling}
    pending = native.post(routes.RESULT_PATH, headers=bearer(p), json=stale)
    assert (pending.status_code, pending.json()) == (409, {'ok': False, 'code': 'claim_mismatch', 'device_channel': 1})
    # Only the recovery writer may commit the sibling's cancellation here.
    if archived:
        with get_cached_sqlite_engine().begin() as db:
            db.execute(agent_sessions.update().where(agent_sessions.c.id == 'origin').values(status='archived'))
    tasks = scheduled_tasks.TaskExecutionStore()
    assert recovery.recover_paired(tasks)[1] is not archived and not recovery.recover_paired(tasks)[1]
    closed = native.post(routes.RESULT_PATH, headers=bearer(p), json=stale)
    assert (closed.status_code, closed.json()) == (410, {'ok': False, 'code': 'request_terminal', 'device_channel': 1})
    with store.transaction(read_only=True) as db:
        after = queue.lookup(db,p.epoch,sibling)
        assert (after['operation'], after['state'], after['reason'], after['receipt'], after['callback_run'], after['continuation']) == (
            'health.connect', 'canceled', 'already_connected', None, before['callback_run'], 'consumed' if archived else 'sent')


@pytest.mark.parametrize('suspended', [False, True])
@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_granted_manifest_uses_final_proof_and_activity_sample(delivery, monkeypatch, suspended):
    from storage import device_channel_registry as registry, mobile_health_history as history
    from core.handlers import device_health_transaction as tx
    store, p, native = delivery
    _, _, gid = p.setup(['steps'])
    wall = int(time.time()) + 1
    clock = [wall, 100]
    progress = history.progress
    def stall_after_activation(*args):
        answer = progress(*args)
        clock[:] = [wall + 1, 280 if suspended else 101]
        return answer
    monkeypatch.setattr(devices,'suspend_elapsed',lambda:clock[1])
    monkeypatch.setattr(tx,'suspend_elapsed',lambda:clock[1])
    monkeypatch.setattr(tx,'time', SimpleNamespace(time=lambda:clock[0]))
    monkeypatch.setattr(history,'progress',stall_after_activation)
    reply = native.put(routes.MANIFEST_PATH, headers=bearer(p), json=MANIFEST)
    if suspended:
        assert reply.status_code == 503 and 'grant_id' not in reply.json()
        with store.transaction(read_only=True) as db:
            assert db.execute('SELECT applied FROM channel_health_proposals WHERE id=?',(gid,)).fetchone()[0] == 0
    else:
        assert reply.status_code == 200 and reply.json()['grant_id'] == gid
        with get_cached_sqlite_engine().connect() as db:
            assert registry.known_device(db,p.token,wall+2)['last_seen'] == wall+1


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_ungranted_connect_requires_readable_grant_revision(delivery):
    from storage import device_channel_registry as registry
    _, p, native = delivery
    rid = p.enqueue()
    claim, = native.post(routes.CLAIM_PATH, headers=bearer(p), json=POLL).json()['requests']
    progress = dict(id=rid, lease_token=claim['lease_token'], phase='waiting_for_user')
    assert native.post(routes.PROGRESS_PATH, headers=bearer(p), json=progress).json() == {'state':'waiting_for_user', 'device_channel':1}
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.epoch == p.epoch).values(grant_revision='invalid'))
    for path, data in [(routes.PROGRESS_PATH, progress),
                       (routes.RESULT_PATH, result(claim, {'outcome':'failed','error':{'code':'internal'}}))]:
        reply = native.post(path, headers=bearer(p), json=data)
        assert (reply.status_code, reply.json()['code']) == (503, 'registry_unavailable')


def test_failed_live_dispatch_defers_remaining_health_callbacks(delivery, monkeypatch):
    from tests.test_device_instance_pool import args
    store, p, _ = delivery
    devices.report_manifest(p.token, {**MANIFEST, 'capabilities':{'alarm':'authorized','health':'available'}})
    ctx = schedule_caller(p, 'origin')
    alarm = devices.create_request(ctx, 'alarm.create', args('Due'))['request']['id']
    first, _, gid = p.setup(['steps'])
    rid = p.enqueue('health.refresh',['steps'],session='origin')
    other = p.enqueue(session='origin')
    with store.transaction() as db:
        for req in (alarm, rid, other):
            queue.update_request(db,queue.lookup(db,p.epoch,req),'deadline=?',(time.time()-1,))
    calls = []
    get = permissions._get_current_permissions
    def offline_after_scan(config):
        calls.append(None)
        if len(calls) > 1:
            raise permissions.PermissionsUnavailableError('fixture outage')
        return get(config)
    monkeypatch.setattr(permissions,'_get_current_permissions',offline_after_scan)
    tasks = scheduled_tasks.TaskExecutionStore()
    assert recovery.recover(tasks)[1] and len(calls) == 2
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,alarm)['continuation'] == 'sent'
        assert all(queue.lookup(db,p.epoch,r)['continuation'] == 'pending' for r in (rid,other))


def test_first_manifest_fails_closed_if_committed_proposal_cannot_be_recovered(delivery):
    store, p, native = delivery
    _, _, gid = p.setup(['steps'])
    with store.transaction() as db:
        db.execute('DELETE FROM channel_health_proposals WHERE id=?', (gid,))
    reply = native.put(routes.MANIFEST_PATH, headers=bearer(p), json=MANIFEST)
    assert reply.status_code == 503 and reply.json() == {'ok':False, 'code':'private_storage_unavailable', 'device_channel':1}


def test_live_scan_reselects_after_concurrent_cancellation(delivery, monkeypatch):
    from tests.test_device_instance_pool import args
    store, p, _ = delivery
    rid = p.enqueue()
    ctx = schedule_caller(p)
    devices.report_manifest(p.token, {**MANIFEST, 'capabilities':{'alarm':'authorized','health':'available'}})
    item = devices.create_request(ctx, 'alarm.create', args('Original'))['request']['id']
    held, = schedule.claim_once(p.token, {**POLL,'request_id':item})['requests']
    get = devices.live_owner
    def cancel_while_unlocked(config):
        devices.cancel_item(ctx, 'alarm', item)
        return get(config)
    monkeypatch.setattr(devices, 'live_owner', cancel_while_unlocked)
    assert schedule.claim_once(p.token, {**POLL,'exclude':[held['lease_token']]}) == {'requests':[]}
    with store.transaction(read_only=True) as db:
        assert queue.lookup(db,p.epoch,rid)['lease_token'] is None


@pytest.mark.parametrize('leased', [False, True])
def test_restart_expires_health_only_epoch_without_a_phone(delivery, leased):
    store, p, _ = delivery
    rid = p.enqueue(session='origin')
    if leased:
        assert schedule.claim_once(p.token, POLL)['requests'][0]['id'] == rid
    with store.transaction(read_only=True) as db:
        req = queue.lookup(db,p.epoch,rid)
    assert recovery.next_wake(time.time()) == req['deadline']
    with store.transaction() as db:
        queue.update_request(db,req,'deadline=?',(time.time()-1,))
    tasks = scheduled_tasks.TaskExecutionStore()
    assert recovery.recover(tasks)[1] and not recovery.recover(tasks)[1]
    with store.transaction(read_only=True) as db:
        after = queue.lookup(db,p.epoch,rid)
        assert (after['state'], after['reason'], after['callback_run'], after['continuation']) == (
            'expired', 'deadline_elapsed', req['callback_run'], 'sent')


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_self_health_connect_creates_and_reuses_one_open_request_for_this_iphone(delivery, install, monkeypatch):
    store, p, native = delivery
    rights = {'member': ('viewer', 'email')}
    mock_device_access(monkeypatch, rights)
    path = routes.SIGNED_HEALTH_CONNECT_PATH
    # A viewer cannot, and the App learns why from the code.
    viewer = client(login(install, 'member', 'viewer', installation='target'))
    refused = viewer.post(path, base_url=ORIGIN, headers=csrf_headers(viewer, ORIGIN), json={})
    assert refused.status_code == 403 and refused.json()['code'] == 'health_connect_members_only'
    rights['member'] = ('owner', 'email')
    # An owner session that is not an iphone_app installation (web browser) is refused.
    browser = client(login(install, 'member', 'owner'))
    assert browser.post(path, base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={}).status_code == 403
    # An unlinked iPhone of the owner cannot target another device's link.
    unlinked = client(login(install, 'member', 'owner', installation='other-phone'))
    assert unlinked.post(path, base_url=ORIGIN, headers=csrf_headers(unlinked, ORIGIN), json={}).status_code == 409
    # A member on this very iPhone creates one health.connect request for its own link.
    rights['member'] = ('member', 'email')
    signed = client(login(install, 'member', 'member', installation='target'))
    headers = csrf_headers(signed, ORIGIN)
    # Missing CSRF is refused.
    assert signed.post(path, base_url=ORIGIN, json={}).status_code == 403
    # Passing another device or unknown field is refused.
    assert signed.post(path, base_url=ORIGIN, headers=headers, json={'device_id': 'other'}).status_code == 422
    first = signed.post(path, base_url=ORIGIN, headers=headers, json={})
    assert first.status_code == 200, first.text
    req = first.json()['request']
    assert req['operation'] == 'health.connect'
    assert req['device_id'] == p.device
    # A second press while that request is still open reuses the same open request (one at a time).
    second = signed.post(path, base_url=ORIGIN, headers=headers, json={})
    assert second.status_code == 200, second.text
    assert second.json()['request']['id'] == req['id']
    with store.transaction(read_only=True) as db:
        rows = db.execute("SELECT id FROM channel_requests WHERE operation='health.connect'").fetchall()
        assert [row[0] for row in rows] == [req['id']]
    # And the phone can claim it through the existing flow.
    claimed = native.post(routes.CLAIM_PATH, headers=bearer(p), json={**POLL, 'request_id': req['id']}).json()['requests']
    assert [c['id'] for c in claimed] == [req['id']]


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
@pytest.mark.parametrize('now, status, code', [('viewer', 403, 'health_connect_members_only'), ('removed', 403, 'instance_not_eligible'),
                                               ('unreachable', 503, 'instance_eligibility_unavailable')])
def test_a_session_that_still_says_member_does_not_connect_him(delivery, install, monkeypatch, now, status, code):
    """His role is avibe.bot's at this moment, at the press and at the approval; the session remembers an older one."""
    from vibe import remote_access
    store, p, native = delivery
    rights = {'member': ('member', 'email')}
    mock_device_access(monkeypatch, rights)
    signed = client(login(install, 'member', 'member', installation='target'))
    claim, = native.post(routes.CLAIM_PATH, headers=bearer(p), json={**POLL, 'request_id': p.enqueue()}).json()['requests']
    if now == 'viewer':
        rights['member'] = ('viewer', 'email')
    elif now == 'removed':
        del rights['member']
    else:
        def unreachable(*args, **kwargs):
            raise remote_access.BackendRequestError(503, {'error': 'unavailable'})
        monkeypatch.setattr(remote_access, '_device_json_request', unreachable)
    approval = {'id': claim['id'], 'display_id': claim['display_id'], 'metrics': ['steps']}
    for path, data in ((routes.SIGNED_APPROVAL_PATH, approval), (routes.SIGNED_HEALTH_CONNECT_PATH, {})):
        refused = signed.post(path, base_url=ORIGIN, headers=csrf_headers(signed, ORIGIN), json=data)
        if now == 'removed' and refused.status_code == 403 and refused.json().get('code') is None:
            continue  # from the second request on the session itself is refused
        assert (refused.status_code, refused.json()['code']) == (status, code)
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM channel_health_proposals').fetchone()
        assert len(db.execute("SELECT 1 FROM channel_requests WHERE operation='health.connect'").fetchall()) == 1


@pytest.mark.parametrize('phones', ['paired'], indirect=True)
def test_self_health_connect_does_not_reuse_subset_pending_refresh(delivery, install, monkeypatch):
    store, p, _ = delivery
    mock_device_access(monkeypatch, {'member': ('owner', 'email')})
    # Grant all metrics without completing initial sync so health.connect converts into a full health.refresh.
    claim = p.claim(p.enqueue())
    p.consume(claim, list(METRICS), p.approve(claim, list(METRICS)))
    # Enqueue a narrower pending refresh for only one metric.
    subset_rid = p.enqueue('health.refresh', ['steps'], session='origin')
    signed = client(login(install, 'member', 'owner', installation='target'))
    headers = csrf_headers(signed, ORIGIN)
    reply = signed.post(routes.SIGNED_HEALTH_CONNECT_PATH, base_url=ORIGIN, headers=headers, json={})
    assert reply.status_code == 200, reply.text
    req = reply.json()['request']
    assert req['operation'] == 'health.refresh'
    assert req['id'] != subset_rid
    with store.transaction(read_only=True) as db:
        row = queue.lookup(db, p.epoch, req['id'])
        assert set(json.loads(row['args'])['metrics']) == set(METRICS)
    # Repeating the full-coverage call now reuses the full-coverage refresh.
    again = signed.post(routes.SIGNED_HEALTH_CONNECT_PATH, base_url=ORIGIN, headers=headers, json={})
    assert again.status_code == 200 and again.json()['request']['id'] == req['id']

