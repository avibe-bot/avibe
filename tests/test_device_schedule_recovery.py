"""One phone, one callback, one admission. All registry/private stores are fixture-local."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import time
from types import SimpleNamespace

import pytest

from core import scheduled_tasks
from core.handlers import device_schedule as service, device_schedule_recovery as recovery, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import mobile_store_path
from storage.models import agent_runs, agent_sessions
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import create, flow as flow, paired_store
from tests.test_device_channel_service import enrollment as enrollment
from vibe.authorization import AuthorizationContext


@pytest.mark.asyncio
async def test_switched_scheduler_does_not_spend_a_released_callback(monkeypatch, tmp_path, tagged_device_seed):
    from storage import mobile_store, device_link_read_proof
    from unittest.mock import AsyncMock, Mock

    from tests.fixtures.registry_positions import prepare_uninspected_main
    from config.v2_config import V2Config
    from config import paths
    released = tagged_device_seed('cancelled-callback')
    home = tmp_path / 'scheduler-instance'
    shutil.copytree(released, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    request_id = json.loads((released.parent / 'cancelled-request.json').read_text())
    private = mobile_store_path()
    assert private.is_relative_to(home) and not private.samefile(released / 'state/mobile/mobile.sqlite3')
    assert paths.get_config_path().resolve().is_relative_to(home.resolve())
    cfg = V2Config.default()
    cfg.save()
    prepare_uninspected_main(cfg, paths.get_sqlite_state_path())
    before_runs = runs()
    def saved():
        # Observe the released file read-only, independently of either product opener.
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
            return tuple(db.execute('SELECT callback_run, callback_state FROM requests WHERE id=? AND callback_session=?',
                                    (request_id, 'waiting-session')).fetchone())
    before = saved()
    assert before[0] and before[1] == 'pending'
    monkeypatch.setattr(mobile_store, 'mobile_job_mode', lambda: pytest.fail('probed the released store'))
    monkeypatch.setattr(device_link_read_proof, 'has_witness', lambda: False)
    svc = scheduled_tasks.ScheduledTaskService.__new__(scheduled_tasks.ScheduledTaskService)
    svc.scheduler = Mock()
    svc.scheduler.get_job.return_value = None
    svc._run_runtime_sync = AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))
    svc._reconcile_device_channel = AsyncMock()
    svc._mobile_dirty = svc._mobile_deliver = True
    await svc._reconcile_mobile_jobs()
    svc._reconcile_device_channel.assert_awaited_once()
    # Already dequeued jobs can run after the scheduler removes their interval.
    await svc._mobile_maintenance(callbacks_only=True)
    await svc._mobile_maintenance(callbacks_only=False)
    assert saved() == before
    assert runs() == before_runs


def states():
    with paired_store().transaction(read_only=True) as db:
        return {r['id']: (r['state'], r['continuation'], r['callback_run']) for r in db.execute('SELECT * FROM channel_requests')}


def runs():
    with get_cached_sqlite_engine().connect() as db:
        return {r.id: (r.session_id, r.source_actor, json.loads(r.metadata_json), r.status) for r in db.execute(agent_runs.select())}


def fixture_store(ctx):
    with devices._preflight_read() as reg:
        return ctx.open_source(reg).mobile_store()


@pytest.fixture
def pair(flow):
    ctx = flow[0]
    with get_cached_sqlite_engine().begin() as db:
        row = db.execute(registry.links.select()).mappings().one()
        db.execute(registry.links.insert().values({**dict(row), 'device_id':'second', 'epoch':'b'*32,
                                                   'credential_hash':'b'*64}))
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    ids = [devices.create_request(ctx, 'alarm.create', {'title':device, 'at':when}, device=device)['request']['id']
           for device in ('phone', 'second')]
    with fixture_store(ctx).transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    return ids


@pytest.fixture
def parent_channel_store(flow):
    with devices._preflight_read() as reg:
        store = flow[0].open_source(reg).mobile_store(create=True)
    with store.transaction() as db:
        db.executescript((Path(__file__).parent / 'fixtures' / 'channel_queue_7eaaa5cb.sql').read_text())
    queue.install(store)
    return store


def test_parent_store_retirement_leaves_other_due_work_deliverable(parent_channel_store, pair):
    first, second = pair
    with get_cached_sqlite_engine().connect() as db:
        link = db.execute(registry.links.select().where(registry.links.c.device_id == 'phone')).mappings().one()
        target = service._target(link)
    with parent_channel_store.transaction() as db:
        health, _ = queue.create(db, target, 'health.connect', {'metrics':['steps'], 'confirmed_metrics':[]},
                                 'source', time.time())
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.epoch == target.epoch).values(revoked_at=1))
    assert recovery.recover(scheduled_tasks.TaskExecutionStore())[1]
    saved = states()
    for rid in (first, health['id']):
        assert saved[rid][:2] == ('canceled', 'consumed')
    assert saved[second][:2] == ('expired', 'sent') and set(runs()) == {saved[second][2]}
    with parent_channel_store.transaction(read_only=True) as db:
        assert queue.lookup(db, target.epoch, health['id'])['collect_at'] is not None
        plan = [r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + queue._RETIRE_BATCH, (target.epoch,))]
        assert any('USING INDEX chq_retiring_mixed (epoch=?)' in step for step in plan), plan
        callback_sql = ('SELECT id FROM channel_requests WHERE ' + recovery._OWED + recovery._FAMILY[True] +
                        ' ORDER BY ended,id')
        plan = [r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + callback_sql, (target.epoch,))]
        assert any('USING INDEX chq_callback_ready_mixed (epoch=?' in step for step in plan), plan
        assert not any('TEMP B-TREE' in step for step in plan), plan


@pytest.mark.parametrize('boundary', ['scan', 'final', 'dispatch', 'enqueue_final', 'common_proof', 'store'])
def test_two_phone_recovery_boundaries(flow, pair, monkeypatch, boundary):
    first, second = pair
    a_run, b_run = (states()[rid][2] for rid in pair)
    engine = get_cached_sqlite_engine()
    base = int(time.time())
    wall = [base]
    monkeypatch.setattr(service, 'time', SimpleNamespace(time=lambda:wall[0], monotonic=time.monotonic))
    with engine.begin() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id == 'phone').values(last_seen=base-registry.IDLE+2))
        epoch = db.scalar(registry.links.select().with_only_columns(registry.links.c.epoch).where(registry.links.c.device_id=='phone'))
    seen = []
    if boundary == 'scan':
        with engine.begin() as db:
            db.execute(registry.links.update().where(registry.links.c.device_id=='phone').values(last_seen='bad'))
    elif boundary in ('final', 'common_proof'):
        expire = queue.expire
        def cross_after_stage(db, target, *args, **kwargs):
            updated = expire(db, target, *args, **kwargs)
            if target.epoch == epoch:
                assert updated == 1
                seen.append('expiry')
                wall[0] += 3
                if boundary == 'common_proof':
                    flow[1].age_seconds = 180
            return updated
        monkeypatch.setattr(queue, 'expire', cross_after_stage)
    elif boundary == 'dispatch':
        dispatch = recovery._dispatch
        def invalidate_before_dispatch(store, caller, hint, rid, **selection):
            if rid == first:
                with engine.begin() as db:
                    db.execute(registry.links.update().where(registry.links.c.device_id=='phone').values(epoch='broken'))
                seen.append('dispatch')
            return dispatch(store, caller, hint, rid, **selection)
        monkeypatch.setattr(recovery, '_dispatch', invalidate_before_dispatch)
    elif boundary == 'enqueue_final':
        enqueue = scheduled_tasks.enqueue_session_callback
        def cross_after_insert(*args, **kwargs):
            result = enqueue(*args, **kwargs)
            if kwargs['run_id'] == a_run:
                assert kwargs['serving_conn'].scalar(agent_runs.select().with_only_columns(agent_runs.c.id)
                                                     .where(agent_runs.c.id == a_run)) == a_run
                seen.append('enqueue')
                wall[0] += 3
            return result
        monkeypatch.setattr(scheduled_tasks, 'enqueue_session_callback', cross_after_insert)
    else:
        with paired_store().transaction() as db:
            db.execute("UPDATE channel_requests SET callback_run='broken' WHERE id=?", (first,))
    store = scheduled_tasks.TaskExecutionStore()
    if boundary in ('common_proof', 'store'):
        with pytest.raises(MobileError) as exc:
            recovery.recover(store)
        assert exc.value.status == 503
        assert states()[second] == ('waiting_for_device', 'pending', b_run) and not runs()
        assert states()[first][:2] == ('waiting_for_device', 'pending')
        if boundary == 'common_proof':
            assert seen == ['expiry']
        return
    assert recovery.recover(store)[1]
    assert states()[first] == ('expired' if boundary in ('dispatch','enqueue_final') else 'waiting_for_device', 'pending', a_run)
    assert states()[second] == ('expired', 'sent', b_run)
    assert set(runs()) == {b_run} and runs()[b_run][1] == 'device:' + second
    assert seen == {'scan': [], 'final': ['expiry'], 'dispatch': ['dispatch'], 'enqueue_final': ['enqueue']}[boundary]


@pytest.mark.parametrize('denied', [False, True])
def test_unready_binding_then_ready_preserves_obligation(flow, monkeypatch, tmp_path, denied):
    from storage import remote_access_authorization_service as binding, resource_access_service as access
    from storage import project_access_service as acl, projects_service
    origin = flow[0]
    with get_cached_sqlite_engine().begin() as db:
        project = projects_service.create_project(db, str(tmp_path))['id']
        db.execute(agent_sessions.update().values(scope_id=acl.project_scope_id(project)))
    ctx = service.Invocation(origin.session_id, AuthorizationContext(instance_role='member', subject='person',
        email='person@example.invalid', instance_access_source='email', instance_id='instance', organization_id='org',
        instance_kind='organization', is_remote=True))
    remote = create(ctx)['id']
    local = create(origin)['id']
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    monkeypatch.setattr(access, '_configured_resource_instance', lambda: ('instance','organization'))
    generation = binding.begin_instance_binding_transition(instance_id='instance', instance_kind='organization')['generation']
    a, b = (states()[rid][2] for rid in (remote, local))
    store = scheduled_tasks.TaskExecutionStore()
    due, delivered = recovery.recover(store)
    assert delivered and due > time.time()
    assert states()[remote] == ('expired', 'pending', a) and states()[local] == ('expired', 'sent', b)
    assert set(runs()) == {b}
    if denied:
        with get_cached_sqlite_engine().begin() as db:
            db.execute(agent_sessions.update().where(agent_sessions.c.id == origin.session_id).values(status='archived'))
    assert binding.complete_instance_binding_transition(instance_id='instance', instance_kind='organization', generation=generation)
    assert recovery.recover(store)[1] is not denied
    if denied:
        assert states()[remote] == ('expired', 'consumed', a) and set(runs()) == {b}
    else:
        assert states()[remote] == ('expired', 'sent', a) and set(runs()) == {a,b}
        assert runs()[a][2][access.RESOURCE_USER_CONTEXT_METADATA_KEY]['sub'] == 'person'


@pytest.mark.parametrize('stage', ['pending', 'owed', 'detached_item'])
@pytest.mark.parametrize('flow', ['paired'], indirect=True)
def test_other_phones_epoch_cannot_prove_retirement(flow, pair, stage):
    ctx, _, _, post = flow
    rid = pair[0]
    store = fixture_store(ctx)
    with store.transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=? WHERE id=?', (time.time()+3600, rid))
        epoch, stable = db.execute('SELECT epoch,callback_run FROM channel_requests WHERE id=?', (rid,)).fetchone()
    if stage != 'pending':
        from tests.test_device_channel_schedule_flow import retained_result
        from vibe import ui_device_channel_routes as routes
        payload = retained_result(post)
        assert payload['id'] == rid and post(routes.RESULT_PATH,payload).json() == {'device_channel': 1, 'state':'done'}
    if stage == 'detached_item':
        with store.transaction() as db:
            db.execute("UPDATE channel_requests SET continuation='sent' WHERE id=?", (rid,))
            queue.collect(db, queue.collection_due(db))
            assert queue.find_request(db, rid) is None
    with store.transaction() as db:
        db.execute("UPDATE channel_epochs SET device='second' WHERE epoch=?", (epoch,))
    # B has a perfectly well-formed different epoch: positive replacement for B,
    # never for the requests, callback or managed item owned by A.
    with pytest.raises(MobileError, match='private_storage_unavailable') as exc:
        recovery._maintain(time.time(), open_source=ctx.open_source)
    assert exc.value.status == 503
    with store.transaction() as db:
        assert db.execute('SELECT device FROM channel_epochs WHERE epoch=?', (epoch,)).fetchone()[0] == 'second'
        db.execute("UPDATE channel_epochs SET device='phone' WHERE epoch=?", (epoch,))
    items = devices.list_items(ctx, 'alarm', device='phone')['items']
    assert [(i['id'], i['state']) for i in items] == [(rid, 'pending' if stage == 'pending' else 'set')]
    if stage == 'pending':
        from vibe import ui_device_channel_routes as routes
        claim, = post(routes.CLAIM_PATH, dict(request_id=rid, allow_create=True, wait_seconds=0, exclude=[])).json()['requests']
        assert claim['id'] == rid
    elif stage == 'owed':
        assert recovery.recover_paired(scheduled_tasks.TaskExecutionStore())[1]
        assert runs()[stable][1] == 'device:' + rid
    else:
        assert devices.cancel_item(ctx, 'alarm', rid)['request']['operation'] == 'alarm.cancel'


@pytest.mark.parametrize('already_committed', [False, True])
def test_archived_session_suppressed_unless_run_already_committed(flow, monkeypatch, already_committed):
    req = create(flow[0])['id']
    with paired_store().transaction() as db:
        db.execute('UPDATE channel_requests SET deadline=0')
    stable = states()[req][2]
    store = scheduled_tasks.TaskExecutionStore()
    if already_committed:
        release = service._release
        @contextmanager
        def interrupt(**kwargs):
            with release(**kwargs) as serving:
                yield serving
            if kwargs.get('callback'):
                raise InterruptedError
        with monkeypatch.context() as patch:
            patch.setattr(service, '_release', interrupt)
            with pytest.raises(InterruptedError):
                recovery.recover(store)
        assert states()[req] == ('expired','claimed',stable)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(agent_sessions.update().values(status='archived'))
        db.execute(agent_runs.update().values(status='completed'))
    monkeypatch.setattr(scheduled_tasks,'enqueue_session_callback',lambda *a,**kw: pytest.fail('must not enqueue'))
    assert recovery.recover(store)[1] is already_committed
    assert states()[req] == ('expired', 'sent' if already_committed else 'consumed', stable)
    assert set(runs()) == ({stable} if already_committed else set())
    if already_committed:
        assert runs()[stable][3] == 'completed'
