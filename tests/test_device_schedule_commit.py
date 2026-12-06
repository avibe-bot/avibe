"""Ordering at final schedule admission, and what the caller learns after a commit."""
from contextlib import contextmanager
import json
import sqlite3
import sys
from threading import Event
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from core.handlers import devices, device_schedule as service, device_schedule_recovery as recovery
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import create, flow as flow, paired_store, retained_result, started_flow as started_flow
from tests.test_device_channel_service import enrollment as enrollment
from tests.test_device_schedule_admission import POLL
from vibe import ui_device_channel_routes as routes


@pytest.mark.parametrize('entry', ['inline', 'standalone'])
@pytest.mark.parametrize('boundary,exit_code,wrote,owed', [
    ('prewrite', 70, False, True), ('postwrite', 71, True, True),
    ('precommit', 72, True, True), ('postcommit', 73, True, False), ('return', 0, True, False),
])
@pytest.mark.no_sqlite_template
def test_wait_output_or_recovered_run_after_process_death(started_flow, tmp_path, entry, boundary, exit_code, wrote, owed):
    from pathlib import Path
    import subprocess
    from core.scheduled_tasks import TaskExecutionStore
    from storage.models import agent_runs
    ctx, _, _, _ = started_flow
    rid = create(ctx)['id'] if entry == 'standalone' else ''
    main_path = Path(get_cached_sqlite_engine().url.database).resolve()
    private_path = main_path.parent / 'mobile' / 'device-v1.sqlite3'
    assert private_path.is_relative_to(tmp_path.resolve()) and main_path.is_relative_to(tmp_path.resolve())
    worker = subprocess.run([sys.executable, '-m', 'tests.device_schedule_output_worker', str(private_path),
                             str(main_path), entry, boundary, rid], capture_output=True, text=True, timeout=25)
    assert worker.returncode == exit_code, worker.stderr
    with paired_store().transaction(read_only=True) as db:
        row, = db.execute('SELECT id,state,continuation,callback_run FROM channel_requests')
        assert row['state'] == 'expired' and row['continuation'] == ('pending' if owed else 'consumed')
        if rid:
            assert rid == row['id']
        rid = row['id']
    written = [json.loads(line)['request'] for line in worker.stdout.splitlines()]
    assert [(r['id'], r['state']) for r in written] == ([(rid, 'expired')] if wrote else [])
    store = TaskExecutionStore()
    recovery.recover_paired(store)
    recovery.recover_paired(store)
    with get_cached_sqlite_engine().connect() as db:
        runs = db.execute(agent_runs.select().where(agent_runs.c.source_actor == 'device:'+rid)).mappings().all()
        assert [(r['id'], r['session_id']) for r in runs] == ([(row['callback_run'], 'source')] if owed else [])
    assert devices.show_request(ctx, rid)['request']['state'] == 'expired'


@pytest.mark.parametrize('entry', ['inline', 'standalone'])
@pytest.mark.parametrize('prior', ['pending','claimed','other_waiter'])
@pytest.mark.parametrize('budget', ['available','elapsed'])
@pytest.mark.no_sqlite_template
def test_settlement_before_wait_reservation(started_flow, monkeypatch, entry, prior, budget):
    from core.scheduled_tasks import TaskExecutionStore
    from storage.models import agent_runs
    ctx, _, _, post = started_flow
    req = create(ctx)
    payload = retained_result(post)
    assert post(routes.RESULT_PATH, payload).json() == {'device_channel': 1, 'state':'done'}
    def ownership():
        with paired_store().transaction(read_only=True) as db:
            return tuple(db.execute('SELECT continuation,waiter FROM channel_requests WHERE id=?',
                                    (req['id'],)).fetchone())
    if prior != 'pending':
        with paired_store().transaction() as db:
            db.execute('UPDATE channel_requests SET continuation=?,waiter=? WHERE id=?',
                       ('claimed' if prior == 'claimed' else 'pending',
                        'a' * 32 if prior == 'other_waiter' else None, req['id']))
    if budget == 'elapsed':
        original = service._reserve_wait
        def after_contention(stack, db, row, request, caller, until):
            assert until is not None
            return original(stack, db, row, request, caller, time.monotonic()-1)
        monkeypatch.setattr(service, '_reserve_wait', after_contention)
    before = ownership()
    written = []
    def write(response):
        current = ownership()
        if prior == 'pending':
            assert current[0] == 'pending' and current[1]
        else:
            assert current == before
        written.append(response['request'])
    if entry == 'inline':
        devices.run_with_output(write, devices.create_request, ctx, 'alarm.create',
                                {'title':req['title'], 'at':req['fire_at']}, wait=10)
    else:
        devices.run_with_output(write, devices.wait_request, ctx, req['id'], 10)
    assert [(r['id'],r['state']) for r in written] == [(req['id'],'done')]
    assert ownership() == (('consumed',None) if prior == 'pending' else before)
    if prior == 'pending':
        recovery.recover_paired(TaskExecutionStore())
        with get_cached_sqlite_engine().connect() as db:
            assert not db.execute(agent_runs.select().where(agent_runs.c.source_actor=='device:'+req['id'])).first()


@pytest.mark.no_sqlite_template
def test_exclusive_private_admission_cannot_outlive_clock(started_flow, monkeypatch):
    ctx, proof, _, post = started_flow
    create(ctx)
    clock = [100.0]
    monkeypatch.setattr(service,'suspend_elapsed',lambda:clock[0])
    proof.age_seconds = 179.9
    reached = Event()
    real = MobileStore.transaction
    @contextmanager
    def transaction(self, **kw):
        if kw.get('exclusive'):
            reached.set()
        with real(self,**kw) as db:
            yield db
    monkeypatch.setattr(MobileStore,'transaction',transaction)
    # Acquire the rollback-journal read lock after MobileStore's schema opener,
    # exactly when the first-lease transaction is about to acquire its commit lock.
    store = paired_store()
    reader = sqlite3.connect(store.path.as_uri() + '?mode=ro', uri=True, factory=store.connection_factory)
    @contextmanager
    def blocked(self, **kw):
        if kw.get('exclusive'):
            entered.set()
            assert proceed.wait(3)
        with transaction(self,**kw) as db:
            yield db
    entered,proceed = Event(),Event()
    monkeypatch.setattr(MobileStore,'transaction',blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        outcome = pool.submit(post,routes.CLAIM_PATH,POLL)
        try:
            assert entered.wait(3)
            reader.execute('BEGIN')
            reader.execute('SELECT id FROM channel_requests').fetchall()
            proceed.set()
            assert reached.wait(3)
            clock[0] += .2
        finally:
            proceed.set()
            reader.close()
        denied = outcome.result(5)
        assert (denied.status_code, denied.json()['code']) == (503, 'instance_eligibility_unavailable')
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests').fetchone()[0] is None


@pytest.mark.no_sqlite_template
def test_detach_after_selection_aborts_lease(started_flow, monkeypatch):
    ctx, _, _, post = started_flow
    rid = create(ctx)['id']
    def lease():
        with paired_store().transaction(read_only=True) as db:
            return tuple(db.execute('SELECT generation,lease_token,state FROM channel_requests WHERE id=?', (rid,)).fetchone())
    before = lease()
    assert before[1] is None
    original_worker, original_claim = service.claim_once, queue.claim
    current, selected_ids = [], []
    def worker(token, data, *, detached, open_source, recheck):
        assert open_source is ctx.open_source and callable(recheck)
        current.append(detached)
        return original_worker(token, data, detached=detached, open_source=open_source, recheck=recheck)
    def selected(*a,**kw):
        response = original_claim(*a,**kw)
        selected_ids.extend(r['id'] for r in response['requests'])
        current[0].set()
        return response
    monkeypatch.setattr(service,'claim_once',worker)
    monkeypatch.setattr(queue,'claim',selected)
    response = post(routes.CLAIM_PATH,POLL)
    assert selected_ids == [rid]
    assert (response.status_code, response.json()['code']) == (409, 'poll_detached')
    assert lease() == before


@pytest.mark.parametrize('boundary', ['work', 'deadline', 'interrupt'])
@pytest.mark.no_sqlite_template
def test_immediate_held_return_supersedes_sleeping_poll(started_flow,monkeypatch,boundary):
    ctx, _, _, post = started_flow
    next_id, tokens = [], []
    worker = service.claim_once
    def capture(token,data,**kw):
        tokens.append(token)
        return worker(token,data,**kw)
    monkeypatch.setattr(service,'claim_once',capture)
    def sleeping(previous, attachment, timeout):
        first = create(ctx)
        # The outer request owns the test client's ASGI portal; the second
        # worker is independent, as it would be on another native connection.
        # Observe B in a separate committed snapshot, before its candidate
        # transaction. No holding/sleeping request is presenting at this point.
        release = service._release
        @contextmanager
        def after_replacement(**kwargs):
            if kwargs.get('attachment') and kwargs.get('admission'):
                with get_cached_sqlite_engine().connect() as reader:
                    record = reader.execute(registry.links.select()).mappings().one()
                    assert record['poll_id'] and record['poll_until'] is None
                    assert not service.present(record, 'alarm.create', time.time())
                if boundary == 'interrupt':
                    raise InterruptedError('worker interrupted before candidate scan')
            with release(**kwargs) as context:
                yield context
        with monkeypatch.context() as child:
            child.setattr(service, '_release', after_replacement)
            if boundary == 'deadline':
                stamp = time.time()
                with paired_store().transaction() as db:
                    db.execute('UPDATE channel_requests SET deadline=? WHERE id=?', (stamp+1,first['id']))
                wall = [stamp]
                # Keep the advanced wall through the predecessor's final scan: this
                # case exercises lease expiry, not a backward server-clock step.
                monkeypatch.setattr(service,'time',SimpleNamespace(time=lambda:wall[0],monotonic=time.monotonic))
                original = queue.claim
                def cross(*args, **kw):
                    selected = original(*args, **kw)
                    assert selected['requests']
                    wall[0] += 2
                    return selected
                child.setattr(queue,'claim',cross)
            if boundary == 'interrupt':
                with pytest.raises(InterruptedError):
                    worker(tokens[0],{**POLL,'wait_seconds':3},open_source=ctx.open_source)
            else:
                immediate = worker(tokens[0],{**POLL,'wait_seconds':3},open_source=ctx.open_source)
                assert [r['id'] for r in immediate['requests']] == ([first['id']] if boundary == 'work' else [])
        next_id.append(devices.create_request(ctx,'alarm.create',{'title':'Other','at':first['fire_at']})['request']['id'])
    real_wait = service.device_poll_wake.wait
    def replace_before_wait(previous, attachment, timeout):
        sleeping(previous, attachment, timeout)
        assert service.device_poll_wake.generation() != previous
        real_wait(previous, attachment, timeout)
    monkeypatch.setattr(service.device_poll_wake, 'wait', replace_before_wait)
    assert post(routes.CLAIM_PATH,{**POLL,'wait_seconds':4}).json() == {'device_channel': 1, 'requests':[]}
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?',next_id).fetchone()[0] is None


@pytest.mark.parametrize('rotate',[False,True])
def test_real_push_wrapper_uses_only_admitted_encryption_keys(flow,monkeypatch,rotate):
    from core import web_push
    from storage import device_push_registry as pushes, web_push_service
    ctx, _, _, _ = flow
    endpoint = 'https://avibe.bot/api/push/apns/'+'a'*43
    def subscription(db,key):
        return web_push_service.upsert_subscription(db,user_key='remote:person',device_id='registration',payload={
            'endpoint':endpoint,'keys':{'auth':'auth-'+key,'p256dh':'key-'+key}})
    with get_cached_sqlite_engine().begin() as db:
        selected = subscription(db,'initial')
        pushes.attest(db,selected,'signed','binding','person','phone','fixture@example.invalid','owner')
    def signer(_):
        if rotate:
            with get_cached_sqlite_engine().begin() as db:
                new = subscription(db,'new')
                assert new['id']==selected['id']
        return object()
    sent = []
    monkeypatch.setattr(web_push,'load_or_create_vapid_keys',lambda:SimpleNamespace(private_key_pem='fixture'))
    monkeypatch.setitem(sys.modules,'py_vapid',SimpleNamespace(Vapid=SimpleNamespace(from_pem=signer)))
    monkeypatch.setitem(sys.modules,'pywebpush',SimpleNamespace(webpush=lambda **kw:sent.append(kw)))
    request = create(ctx)
    assert request['notified'] == (not rotate)
    if rotate:
        assert not sent
    else:
        delivery, = sent
        assert delivery['subscription_info']['keys'] == {'auth':'auth-initial','p256dh':'key-initial'}
        assert json.loads(delivery['data'])['intent']['title'] == 'Wake up'


@pytest.mark.parametrize('sticky', [False, True])
@pytest.mark.no_sqlite_template
def test_request_deadline_at_final_admission(started_flow, monkeypatch, sticky):
    ctx, _, _, post = started_flow
    req = create(ctx)
    first = post(routes.CLAIM_PATH, POLL).json()['requests'][0] if sticky else None
    base = int(time.time())
    clock = [base + .1]
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=? WHERE id=?', (base + .2,req['id']))
    monkeypatch.setattr(service,'time',SimpleNamespace(time=lambda:clock[0],monotonic=time.monotonic))
    original = queue.claim
    def scanned(*args, **kw):
        chosen = original(*args, **kw)
        assert chosen['requests']
        clock[0] = base + .3
        return chosen
    monkeypatch.setattr(queue,'claim',scanned)
    released = post(routes.CLAIM_PATH, POLL).json()['requests']
    if sticky:
        assert [r['lease_token'] for r in released] == [first['lease_token']]
    else:
        assert released == []
        with paired_store().transaction(read_only=True) as db:
            assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?',(req['id'],)).fetchone()[0] is None


@pytest.mark.parametrize('after', [False, True])
def test_command_acceptance_begins_only_at_confirmed_private_commit(flow, monkeypatch, after):
    ctx, _, _, _ = flow
    original = MobileStore.transaction
    @contextmanager
    def fault(self, **kw):
        with original(self, **kw) as db:
            yield db
            if kw.get('after_commit') and not after:
                raise OSError('before commit')
        if kw.get('after_commit'):
            raise OSError('after commit during teardown')
    monkeypatch.setattr(MobileStore,'transaction',fault)
    if after:
        accepted = create(ctx)
        assert set(accepted) == {'id','operation','capability','state','device_id','device','notified'}
    else:
        with pytest.raises(OSError, match='before commit'):
            create(ctx)
    with paired_store().transaction(read_only=True) as db:
        ids = [r[0] for r in db.execute('SELECT id FROM channel_requests')]
    assert ids == ([accepted['id']] if after else [])


@pytest.mark.parametrize('cleanup', ['ok','rollback','close'])
@pytest.mark.parametrize('landed', [False, True])
def test_unconfirmed_driver_commit_reports_no_id(flow, monkeypatch, landed, cleanup):
    ctx, _, _, _ = flow
    create(ctx)  # Initialize schema before installing the private-driver fault.
    orig_connect = sqlite3.connect
    class Fault(sqlite3.Connection):
        def commit(self):
            if self.total_changes and self.execute('SELECT 1 FROM channel_requests WHERE args LIKE ?',
                                                   ('%Unconfirmed%',)).fetchone():
                if landed:
                    super().commit()
                self.unconfirmed = True
                raise sqlite3.OperationalError('commit reply unavailable')
            return super().commit()

        def rollback(self):
            if getattr(self, 'unconfirmed', False) and cleanup == 'rollback':
                raise sqlite3.OperationalError('rollback unavailable')
            return super().rollback()

        def close(self):
            super().close()
            if getattr(self, 'unconfirmed', False) and cleanup == 'close':
                raise sqlite3.OperationalError('close unavailable')
    private_rw = paired_store().path.absolute().as_uri() + '?mode=rw'
    def connect(database, *args, **kwargs):
        if str(database) == private_rw:
            kwargs['factory'] = Fault
        return orig_connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3,'connect',connect)
    from datetime import datetime, timedelta, timezone
    args = {'title':'Unconfirmed', 'at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    with pytest.raises(MobileError) as error:
        devices.create_request(ctx, 'alarm.create', args)
    assert (error.value.code, error.value.status, error.value.details) == ('execution_unknown', 503, None)
    with paired_store().transaction(read_only=True) as db:
        assert bool(db.execute('SELECT 1 FROM channel_requests WHERE args LIKE ?', ('%Unconfirmed%',)).fetchone()) is landed


@pytest.mark.parametrize('boundary', ['age', 'ttl'])
def test_deferred_push_checks_time_after_private_writer_acquisition(flow, monkeypatch, boundary):
    from core import web_push
    from storage import device_push_registry as pushes, web_push_service
    ctx, proof, _, _ = flow
    with get_cached_sqlite_engine().begin() as db:
        sub = web_push_service.upsert_subscription(db,user_key='remote:person',device_id='registration',payload={
            'endpoint':'https://avibe.bot/api/push/apns/'+'a'*43,'keys':{'auth':'auth','p256dh':'key'}})
        pushes.attest(db,sub,'signed','binding','person','phone','fixture@example.invalid','owner')
    original = MobileStore.transaction
    entering_handoff = False
    attempts, sent = [], []
    elapsed, wall = [100.0], [time.time()]
    monkeypatch.setattr(service,'suspend_elapsed',lambda:elapsed[0])
    monkeypatch.setattr(service,'time',SimpleNamespace(time=lambda:wall[0],monotonic=time.monotonic))
    @contextmanager
    def blocked(self, **kw):
        if entering_handoff and kw.get('exclusive'):
            # A real rollback-journal reader excludes this writer. Advance the
            # test clock while the conflicting lock is owned, then admit entry.
            reader = sqlite3.connect(self.path)
            try:
                reader.execute('BEGIN')
                reader.execute('SELECT id FROM channel_requests').fetchall()
                contender = sqlite3.connect(self.path, timeout=0)
                try:
                    with pytest.raises(sqlite3.OperationalError, match='locked'):
                        contender.execute('BEGIN EXCLUSIVE')
                finally:
                    contender.close()
                attempts.append(True)
                if boundary == 'age':
                    elapsed[0] += .2
                else:
                    wall[0] += 3700
            finally:
                reader.close()
        with original(self, **kw) as db:
            yield db
    monkeypatch.setattr(MobileStore,'transaction',blocked)
    def relay(**kw):
        nonlocal entering_handoff
        entering_handoff = True
        proof.age_seconds = 179.9
        try:
            sent.append(kw['admit_payload']())
        finally:
            entering_handoff = False
    monkeypatch.setattr(web_push,'send_web_push',relay)
    req = create(ctx)
    assert attempts == [True] and not sent and not req['notified']


@pytest.mark.no_sqlite_template
def test_cleanup_accepted_then_proof_lost_redacts_both_receipts(started_flow, monkeypatch):
    from core import web_push
    from storage import device_push_registry as pushes, web_push_service
    ctx, _, provider, post = started_flow
    req = create(ctx)
    claim, = post(routes.CLAIM_PATH, POLL).json()['requests']
    with get_cached_sqlite_engine().begin() as db:
        sub = web_push_service.upsert_subscription(db,user_key='remote:person',device_id='registration',payload={
            'endpoint':'https://avibe.bot/api/push/apns/'+'a'*43,'keys':{'auth':'auth','p256dh':'key'}})
        pushes.attest(db,sub,'signed','binding','person','phone','fixture@example.invalid','owner')
    accepted = []
    def relay(**kw):
        data, ttl = kw['admit_payload']()
        payload = json.loads(data)
        assert ttl > 0 and 'intent' not in payload
        accepted.append(payload['request_id'])
        provider.prepare_schedule_proof = lambda: False
    monkeypatch.setattr(web_push,'send_web_push',relay)
    receipt = devices.cancel_request(ctx, claim['id'])
    assert receipt['request']['id'] == req['id'] and receipt['request']['state'] == 'canceled'
    assert [receipt['cleanup_request']['id']] == accepted and receipt['cleanup_request']['notified']
    for row in receipt.values():
        assert set(row) == {'id','capability','operation','state','device_id','device','notified'}


def test_recovery_checks_main_witness_first(flow,monkeypatch):
    from pathlib import Path
    from urllib.parse import unquote, urlsplit
    ctx, _, _, _ = flow
    private_dir = mobile_store_path().parent.resolve()
    connect = sqlite3.connect
    def no_private_open(database, *args, **kwargs):
        name = str(database)
        target = Path(unquote(urlsplit(name).path) if name.startswith('file:') else name).resolve()
        assert private_dir not in target.parents and target != private_dir, 'touched private store before first channel use'
        return connect(database, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(recovery,'mobile_store_path',lambda:pytest.fail('touched private path before first channel use'))
        m.setattr(sqlite3, 'connect', no_private_open)
        assert recovery.next_wake(time.time()) is None
    create(ctx)
    path = paired_store().path
    assert path.is_file()
    path.rename(path.with_suffix('.test-saved'))
    with pytest.raises(MobileError,match='private_storage_unavailable'):
        recovery.next_wake(time.time())
    assert not path.exists()


def test_cancel_item_withdraws_unleased_create_without_returning_intent(flow):
    ctx, _, _, _ = flow
    request = create(ctx)
    withdrawn = devices.cancel_item(ctx, 'alarm', request['id'], device='phone')['request']
    assert withdrawn == {**{k:request[k] for k in ('id','operation','capability','device_id','device','notified')},
                         'state':'canceled'}
    with paired_store().transaction(read_only=True) as db:
        row = queue.lookup(db, db.execute('SELECT epoch FROM channel_epochs').fetchone()[0], request['id'])
        assert (row['lease_token'], row['continuation']) == (None, 'consumed')


@pytest.mark.no_sqlite_template
def test_committed_withdrawal_returns_id_and_keeps_prior_item_state(started_flow,monkeypatch):
    ctx, _, _, post = started_flow
    request = create(ctx)
    assert post(routes.RESULT_PATH, retained_result(post)).json() == {'device_channel': 1, 'state': 'done'}
    removal = devices.cancel_item(ctx,'alarm',request['id'])['request']
    monkeypatch.setattr(service,'_schedule_changed',lambda:(_ for _ in ()).throw(OSError('unavailable')))
    answer = devices.cancel_request(ctx,removal['id'])['request']
    assert answer['id'] == removal['id'] and answer['state'] == 'canceled' and 'title' not in answer
    assert devices.list_items(ctx,'alarm')['items'][0]['state'] == 'set'


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('refused', [False, True], ids=['confirmed', 'refused-at-final-check'])
def test_empty_poll_refreshes_activity_only_on_success(started_flow, monkeypatch, refused):
    from pathlib import Path
    from urllib.parse import unquote, urlsplit

    _, proof, _, post = started_flow
    private_dir = mobile_store_path().parent
    before_files = set(private_dir.glob('*.sqlite3*'))
    assert before_files == {mobile_store_path()} and mobile_store_path().is_dir()  # absence witness, not a database
    prior = int(time.time()) - registry.IDLE + 3600
    with get_cached_sqlite_engine().begin() as db:
        assert db.execute(registry.links.update().values(last_seen=prior)).rowcount == 1
    connect = sqlite3.connect
    def main_only(database, *args, **kwargs):
        name = str(database)
        path = Path(unquote(urlsplit(name).path) if name.startswith('file:') else name)
        assert path.parent != private_dir, 'empty poll attempted a private open'
        return connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', main_only)
    if refused:
        scan_reply = service._scan_reply
        def lose_proof(*args):
            reply = scan_reply(*args)
            assert reply == ({'requests': []}, None)
            proof.age_seconds = 181
            return reply
        monkeypatch.setattr(service, '_scan_reply', lose_proof)
    response = post(routes.CLAIM_PATH, POLL)
    with get_cached_sqlite_engine().connect() as db:
        seen = db.execute(registry.links.select().with_only_columns(registry.links.c.last_seen)).scalar_one()
        assert service._incarnation(db) is None
    if refused:
        assert (response.status_code, response.json()['code']) == (503, 'instance_eligibility_unavailable')
        assert seen == prior
    else:
        assert (response.status_code, response.json()) == (200, {'requests': [], 'device_channel': 1})
        assert seen > prior
    assert set(private_dir.glob('*.sqlite3*')) == before_files


def test_only_successful_native_traffic_advances_activity(started_flow):
    ctx, _, _, post = started_flow
    req = create(ctx)
    def age():
        prior = int(time.time()) - registry.IDLE + 20
        with get_cached_sqlite_engine().begin() as db:
            db.execute(registry.links.update().values(last_seen=prior))
        return prior
    def seen():
        with get_cached_sqlite_engine().connect() as db:
            return db.scalar(registry.links.select().with_only_columns(registry.links.c.last_seen))
    prior = age()
    devices.show_request(ctx,req['id'])
    assert seen() == prior
    claim, = post(routes.CLAIM_PATH,POLL).json()['requests']
    assert seen() > prior
    prior = age()
    wrong_token = ('A' if claim['lease_token'][0] != 'A' else 'B') + claim['lease_token'][1:]
    payload = {'id':req['id'],'phase':'waiting_for_user','lease_token':wrong_token}
    assert post(routes.PROGRESS_PATH,payload).status_code == 409 and seen() == prior
    assert post(routes.PROGRESS_PATH,{**payload,'lease_token':claim['lease_token']}).status_code == 200 and seen()>prior
    prior = age()
    result = {k:claim[k] for k in ('id','item_id','generation','lease_token','operation')}
    result['receipt'] = dict(contract=1,requestId=req['id'],operationId=req['id'],kind='alarm',state='scheduled',
        systemIdentifier='test-os-id',fireAt=claim['args']['fire_at'],timeZone='UTC',authorization='authorized',error=None)
    assert post(routes.RESULT_PATH,result).status_code == 200 and seen()>prior
