"""The link issuer proves owner scope, not bearer possession or Health consent."""
import base64
import hashlib
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Semaphore
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
from core.handlers import device_schedule, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_link_read_proof as links, mobile_read_proof as proof
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import mobile_store_path
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_mobile_health_read_proof import clock, mobile_http  # noqa: F401
from tests.test_mobile_health_owner_subject import SUBJECT, new_pair, subject_identity
from vibe import permissions, runtime
from vibe.account_session_revoke import pairing_epoch
from vibe.remote_access import device_binding


@pytest.fixture
def channel(tmp_path, monkeypatch, request):
    from tests.test_mobile_health import _save_config
    if getattr(request, 'param', None) in {'started', 'paired', 'serving'} or 'store' in request.fixturenames:
        request.getfixturevalue('fresh_paired_home')
    elif getattr(request, 'param', None) == 'released':
        request.getfixturevalue('released_device_data')(kind='alarm')
    cfg = _save_config(tmp_path)
    cloud = cfg.remote_access.vibe_cloud
    cloud.instance_kind, cloud.instance_secret = 'personal', 'fixture-secret'
    cfg.save()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    ensure_sqlite_state()
    now = int(time.time())
    from tests.device_channel_fixture import accept_instance_account
    accept_instance_account(cloud.instance_id, SUBJECT, 'owner')
    viewer = (device_binding(cfg), SUBJECT, True, 'synthetic-sid')
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.sessions.insert().values(binding=viewer[0], subject=SUBJECT, session_id=viewer[3],
                   email='owner@example.invalid', login_role='owner', device_id='phone', kind='iphone_app',
                   identity_source='installation', signed_in_at=now, last_active_at=now, cookie_exp=now+900, expires_at=now+900))
    calls = []
    def owner(_):
        calls.append(True)
        return SimpleNamespace(source='live', projection={'instance': {'id': cloud.instance_id},
                               'access': {'owner': {'user_id': SUBJECT, 'email': 'owner@example.invalid'}}})
    monkeypatch.setattr(permissions, '_get_current_permissions', owner)
    if getattr(request, 'param', None) == 'serving':
        from tests.fixtures.device_serving_origin import paired_http_client
        with paired_http_client(monkeypatch, cfg) as client:
            yield cfg, viewer, calls, client
        return
    runtime.acquire_service_instance_lock()
    try:
        yield cfg, viewer, calls
    finally:
        runtime.release_service_instance_lock()


@pytest.fixture
def store(channel, clock):
    from storage.device_cutover import open_paired_source
    with devices._preflight_read() as reg:
        return open_paired_source(reg).mobile_store(create=True)


def enroll(channel, old=None):
    cfg, viewer, _ = channel
    raw = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()).decode().rstrip('=')
    code = devices.issue_link(viewer, cfg.remote_access.vibe_cloud.instance_id,
                              {'challenge': challenge, **({'mode': 'rotate'} if old else {})})['code']
    reply = devices.redeem_link({'code': code, 'credential': raw}, old)
    return raw, reply['link_epoch']


def validated(cfg):
    with config_file_lock(), get_cached_sqlite_engine(read_only=True).connect() as reg:
        reg.exec_driver_sql('BEGIN')
        return proof.validate_schedule_proof_locked(cfg, reg)


def _busy_registry(*, writer, timeout):
    if writer or timeout != 0:
        pytest.fail('expected a nonblocking read')
    raise sqlite3.OperationalError('database is locked')


@pytest.mark.parametrize('channel', ['paired'], indirect=True)
@pytest.mark.parametrize('busy', ['config', 'registry'])
def test_claim_with_fresh_proof_survives_busy_precheck(channel, monkeypatch, busy):
    cfg, _, calls = channel
    token, _ = enroll(channel)
    assert proof.prepare_schedule_proof() and validated(cfg)
    calls.clear()
    witness = Mock(wraps=links.has_witness)
    monkeypatch.setattr(links, 'has_witness', witness)
    if busy == 'config':
        # Overlap the manifest writer's normal config lock with just the claim hint.
        prepare = proof.prepare_schedule_proof

        def contended():
            with ThreadPoolExecutor(max_workers=1) as pool, devices._scope_write(devices._scope(cfg)) as db:
                registry.known_device(db, token, int(time.time()))
                return pool.submit(prepare).result(timeout=5)
        monkeypatch.setattr(proof, 'prepare_schedule_proof', contended)
    else:
        monkeypatch.setattr(proof, '_registry', _busy_registry)
    assert device_schedule.claim_once(token, {'wait_seconds': 0, 'allow_create': True, 'exclude': []}) == {'requests': []}
    witness.assert_not_called()  # Even if contention clears, a failed ready probe must not start a refresh.
    assert not calls


def test_busy_witness_probe_without_link_never_refreshes(channel, monkeypatch):
    _, _, calls = channel
    monkeypatch.setattr(proof, '_registry', _busy_registry)
    monkeypatch.setattr(proof, 'refresh_service_proof', lambda: pytest.fail('busy check requested refresh'))
    assert proof.prepare_schedule_proof() is True
    assert not calls


@pytest.mark.parametrize('stage', ['precheck_no_witness', 'precheck_refresh_failed', 'locked_proof_unavailable'])
def test_claim_proof_refusal_stage(channel, monkeypatch, caplog, stage):
    from vibe import health_refusal_log, ui_device_channel_routes as routes
    cfg, _, calls = channel
    token, _ = enroll(channel)
    if stage == 'locked_proof_unavailable':
        assert proof.prepare_schedule_proof() and validated(cfg)
        # Not + 180: (verified + 180) - verified can round below 180 when the sum crosses a power of two.
        stale = proof._slot()['verified'] + 181
        monkeypatch.setattr(proof, 'suspend_elapsed', lambda: stale)
        monkeypatch.setattr(proof, '_registry', _busy_registry)
    elif stage == 'precheck_no_witness':
        # A known bearer, but not a witness for this pairing.
        with get_cached_sqlite_engine().begin() as db:
            db.execute(registry.links.update().values(pairing_epoch='0' * 64))
    else:
        def outage(_):
            calls.append(True)
            return SimpleNamespace(source='cache')
        monkeypatch.setattr(permissions, '_get_current_permissions', outage)
    calls.clear()
    validate = Mock(wraps=proof.validate_schedule_proof_locked)
    monkeypatch.setattr(proof, 'validate_schedule_proof_locked', validate)
    with pytest.raises(MobileError) as denied:
        device_schedule.claim_once(token, {'wait_seconds': 0, 'allow_create': True, 'exclude': []})
    assert (denied.value.status, denied.value.code) == (503, 'instance_eligibility_unavailable')
    assert validate.called == (stage == 'locked_proof_unavailable')
    assert len(calls) == int(stage == 'precheck_refresh_failed')
    health_refusal_log.log_device_503(routes.CLAIM_PATH, denied.value, time.monotonic(), None)
    assert f' stage={stage} ' in caplog.messages[-1]


def test_decision_shares_provider_wall_sample(channel):
    from core.handlers.device_schedule_admission import Admission
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof()
    p = validated(cfg)
    cutoff = p.witness_idle_until
    decision = Admission()
    decision.bearer_until = decision.idle_until = decision.first_deadline = cutoff
    decision.push_deadline = cutoff + 5
    samples = iter([cutoff - .25, cutoff])
    decide = lambda: decision.decide(wall=lambda:next(samples), monotonic=lambda:p.verified+1, proof=p, started=p.verified)
    assert decide() == cutoff - .25 and decision.ttl == 5
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        decide()


@pytest.mark.parametrize('dependency', ['witness', 'bearer', 'second-target'])
def test_final_wall_before_activity_is_unavailable(channel, dependency):
    from core.handlers.device_schedule_admission import Admission
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof()
    p = validated(cfg)
    start = registry.idle_window_start(p.witness_idle_until)
    decision = Admission()
    if dependency == 'bearer':
        decision.bearer_until = p.witness_idle_until + 10
    if dependency == 'second-target':
        decision.target(p.witness_idle_until)
        decision.target(p.witness_idle_until + 10)
    floor = start if dependency == 'witness' else start + 10
    def decide(now):
        return decision.decide(wall=lambda: now, monotonic=lambda: p.verified + 1, proof=p, started=p.verified)
    assert decide(floor) == floor
    with pytest.raises(MobileError, match='instance_eligibility_unavailable') as denied:
        decide(floor - .25)
    assert denied.value.status == 503


@pytest.mark.parametrize('bad_seen', ['not-a-timestamp', -1, 2**60])
def test_unusable_witness_time_is_no_proof(channel, bad_seen):
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof() and validated(cfg)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(last_seen=bad_seen))
    assert validated(cfg) is None


def test_refresh_selects_usable_witness_without_substituting_on_validation(channel):
    cfg, viewer, calls = channel
    enroll(channel)
    assert proof.prepare_schedule_proof() and validated(cfg).witness_device == 'phone'
    with get_cached_sqlite_engine().begin() as db:
        sid = db.execute(registry.sessions.select().where(registry.sessions.c.session_id==viewer[3])).mappings().one()
        db.execute(registry.sessions.insert().values({**dict(sid), 'session_id':'signed-second', 'device_id':'second'}))
    enroll((cfg, (*viewer[:3], 'signed-second'), calls))
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id=='phone').values(last_seen=2**60))
    assert validated(cfg) is None
    assert proof.prepare_schedule_proof() and validated(cfg).witness_device == 'second'


@pytest.mark.usefixtures('precut_registry')
@pytest.mark.parametrize('channel', ['released'], indirect=True)
def test_link_only_refresh_and_rotation_never_open_health(channel, monkeypatch):
    cfg, _, calls = channel
    assert not mobile_store_path().exists()
    monkeypatch.setattr(proof, 'MobileStore', lambda *a, **kw: pytest.fail('opened private Health SQLite'))
    assert not proof.prepare_schedule_proof() and not calls
    first, epoch = enroll(channel)
    calls.clear()
    assert proof.prepare_schedule_proof() and validated(cfg).owner_subject == SUBJECT
    assert proof.prepare_schedule_proof() and len(calls) == 1
    assert proof.local_result(lambda *a: pytest.fail('link without consent read Health')) is None
    second, rotated = enroll(channel, old=first)
    assert rotated == epoch and validated(cfg)
    with get_cached_sqlite_engine().begin() as db:
        with pytest.raises(MobileError, match='link_revoked'):
            registry.known_device(db, first, int(time.time()))
        registry.close_admission(db, second, int(time.time()))
    calls.clear()
    assert validated(cfg) is None and not proof.prepare_schedule_proof() and not calls
    _, replacement = enroll(channel)
    assert replacement != epoch and validated(cfg) is None
    assert not mobile_store_path().exists()


@pytest.mark.parametrize('change', ['revoke', 'pairing_epoch', 'idle', 'veto', 'deadline'])
def test_changed_witness_cannot_publish_delayed_get(channel, monkeypatch, change):
    cfg, _, calls = channel
    raw, _ = enroll(channel)
    calls.clear()
    ticks = [1000.0]
    monkeypatch.setattr(proof, 'suspend_elapsed', lambda: ticks[0])
    original = permissions._get_current_permissions
    def delayed(current):
        if change == 'revoke':
            with get_cached_sqlite_engine().begin() as db:
                registry.close_admission(db, raw, int(time.time()))
        elif change == 'pairing_epoch':
            updated = V2Config.load()
            updated.remote_access.vibe_cloud.instance_secret = 'rotated-fixture-secret'
            updated.save()
        elif change == 'idle':
            with get_cached_sqlite_engine().begin() as db:
                db.execute(registry.links.update().values(last_seen=int(time.time())-registry.IDLE))
        elif change == 'veto':
            permissions._observe_health_owner('other')
        else:
            ticks[0] += 180
        return original(current)
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    assert not proof.prepare_schedule_proof() and len(calls) == 1 and validated(cfg) is None


def test_unpublished_grant_fields_cannot_endorse_legacy_enrollment(channel, store):
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof()
    paired, _ = new_pair(store, subject_identity())
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(health_device_id=paired['device_id'], grant_revision=1,
                                                  grant_id=secrets.token_hex(16)))
    assert proof.refresh_service_proof(store) and validated(cfg)
    assert proof._slot()['health'] is None
    assert proof.local_result(lambda *_: pytest.fail('link columns without published consent')) is None


@pytest.mark.usefixtures('precut_registry')
@pytest.mark.parametrize('channel', ['released'], indirect=True)
def test_issued_proof_is_ignored_by_an_off_build(channel, monkeypatch):
    cfg, _, calls = channel
    enroll(channel)
    assert proof.prepare_schedule_proof() and validated(cfg)
    calls.clear()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    monkeypatch.setattr(links, 'base_admits', lambda *args: pytest.fail('off build consulted a link'))
    monkeypatch.setattr(links, 'has_witness', lambda: pytest.fail('off build inspected registry'))
    assert validated(cfg) is None and not proof.prepare_schedule_proof()
    assert not calls and not mobile_store_path().exists()


def test_failed_refresh_preserves_only_original_deadline(channel, monkeypatch):
    cfg, _, calls = channel
    ticks = [1000.0]
    monkeypatch.setattr(proof, 'suspend_elapsed', lambda: ticks[0])
    enroll(channel)
    assert proof.refresh_service_proof(periodic=True)
    def outage(_):
        calls.append(True)
        return SimpleNamespace(source='cache')
    monkeypatch.setattr(permissions, '_get_current_permissions', outage)
    calls.clear()
    ticks[0] += 179
    assert not proof.refresh_service_proof(periodic=True) and validated(cfg).age_seconds == 179
    ticks[0] += 1
    assert validated(cfg) is None and len(calls) == 1


async def test_busy_witness_probe_preserves_owner_sweep(monkeypatch):
    from core.scheduled_tasks import ScheduledTaskService, _LINK_OWNER_JOB

    ensure_sqlite_state()
    service = ScheduledTaskService(controller=SimpleNamespace())

    async def reconcile(answer):
        probe = Mock(return_value=answer)
        monkeypatch.setattr(links, 'has_witness', probe)
        service._mobile_dirty = True
        await service._reconcile_mobile_jobs()
        probe.assert_called_once_with()
        return service.scheduler.get_job(_LINK_OWNER_JOB)

    assert await reconcile(None) is None
    job = await reconcile(True)
    assert job is not None
    assert await reconcile(None) is job  # Replacing the job would restart its interval.
    assert await reconcile(False) is None


@pytest.mark.parametrize('channel', ['started'], indirect=True)
def test_link_only_sweep_installed_only_while_needed(channel, tmp_path, monkeypatch):
    import asyncio
    from core import inbox_events
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore
    from tests.test_scheduled_tasks import _StubScheduler
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    cfg, _, calls = channel
    service = ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}),
                                   store=ScheduledTaskStore(tmp_path / 'tasks.json'))
    service.scheduler = _StubScheduler()
    def assert_witnessed_empty():
        # On a started empty home the released basename is a directory, not a database.
        sentinel = mobile_store_path()
        assert sentinel.is_dir()
        marker, = sentinel.iterdir()
        assert marker.read_bytes() == b''
        assert not list(sentinel.parent.glob('device-v1.sqlite3*'))

    async def exercise():
        assert_witnessed_empty()
        service.start()
        try:
            await service._mobile_probe
            assert_witnessed_empty()
            assert service.scheduler.get_job('device-link-owner-check') is None and not calls
            raw, _ = await asyncio.to_thread(enroll, channel)
            assert_witnessed_empty()
            service._request_mobile_probe()
            await service._mobile_probe
            job = service.scheduler.get_job('device-link-owner-check')
            assert job is not None and job.options['seconds'] == 60
            service.reconcile_jobs()
            assert service.scheduler.get_job('device-link-owner-check') is job
            calls.clear()
            await job.func(*job.args)
            assert validated(cfg) and len(calls) == 1
            with get_cached_sqlite_engine().begin() as db:
                registry.close_admission(db, raw, int(time.time()))
            await job.func(*job.args)  # An already scheduled tick after unlink does no GET.
            service._request_mobile_probe()
            await service._mobile_probe
            assert service.scheduler.get_job('device-link-owner-check') is None and len(calls) == 1
            assert_witnessed_empty()
        finally:
            await service.stop()
    asyncio.run(exercise())


@pytest.mark.usefixtures('precut_registry')
@pytest.mark.parametrize('channel', ['released'], indirect=True)
def test_index_rollback_preserves_live_links(channel):
    from alembic import command
    from config import paths
    from storage.migrations import alembic_config
    from storage.db import dispose_cached_sqlite_engines
    raw, epoch = enroll(channel)
    dispose_cached_sqlite_engines()
    cfg = alembic_config(paths.get_sqlite_state_path())
    import sqlite3
    from contextlib import closing
    for revision, present in [('20261129_0102', False), ('20261130_0103', True)]:
        (command.upgrade if present else command.downgrade)(cfg, revision)
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
            assert bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ix_dcl_proof_witness'").fetchone()) is present
            assert db.execute('SELECT epoch FROM device_channel_links WHERE credential_hash=?',
                              (registry.digest(raw),)).fetchone() == (epoch,)


@pytest.mark.parametrize('when', ['before_select', 'after_select', 'after_admission'])
def test_recorded_veto_brackets_schedule_admission(channel, monkeypatch, when):
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof()
    select = links.witness_idle_cutoff
    samples = []
    def around_select(reg, record):
        samples.append(tuple(record['witness']))
        if when == 'before_select':
            proof.observe('other')
        admitted = select(reg, record)
        if when == 'after_select':
            proof.observe('other')
        return admitted
    monkeypatch.setattr(links, 'witness_idle_cutoff', around_select)
    assert bool(validated(cfg)) is (when == 'after_admission')
    assert len(samples) == 1
    if when == 'after_admission':
        proof.observe('other')
    assert validated(cfg) is None


def test_schedule_requires_physical_transaction_and_absorbs_lookup_failure(channel):
    import sqlite3
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof()
    with config_file_lock(), get_cached_sqlite_engine(read_only=True).connect() as db:
        with db.begin():
            assert db.in_transaction() and proof.validate_schedule_proof_locked(cfg, db) is None
            db.exec_driver_sql('BEGIN')
            # This fault belongs to one physical connection, never the pool.
            # Detach so close discards it; 3.10 cannot clear an authorizer with None.
            raw = db.connection.driver_connection
            denied = []

            def deny_link_read(op, table, *_):
                if op == sqlite3.SQLITE_READ and table == 'device_channel_links':
                    denied.append(table)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            raw.set_authorizer(deny_link_read)
            try:
                assert proof.validate_schedule_proof_locked(cfg, db) is None and raw.in_transaction
                assert denied
            finally:
                db.detach()


@pytest.fixture
def flight_registered(monkeypatch):
    """Count completed coordinator lock sections, so joiners really register before GET returns."""
    lock = links._lock
    completed = Semaphore(0)

    class ObservedLock:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_):
            lock.release()
            completed.release()

    monkeypatch.setattr(links, '_lock', ObservedLock())
    return lambda: completed.acquire(timeout=5)


# The pre-cut additive refresh's transfer and refused-writer assertions run on
# their original master in test_device_health_release_compat. The paired
# nondisclosure contract is test_recorded_transfer_hides_retained_health_on_every_read.


def test_proof_observation_never_checks_out_from_full_application_pool(channel, monkeypatch):
    from sqlalchemy.pool import QueuePool
    from storage import db as storage_db
    cfg, _, _ = channel
    enroll(channel)
    engine = get_cached_sqlite_engine()
    # A single borrowed connection exhausts this test-owned application pool.
    pool = QueuePool(engine.pool._creator, pool_size=1, max_overflow=0, timeout=0.01)
    monkeypatch.setattr(engine, 'pool', pool)
    assert storage_db.get_cached_sqlite_engine() is engine
    try:
        with engine.connect():
            assert proof.prepare_schedule_proof()
    finally:
        pool.dispose()
    assert validated(cfg)


def test_health_first_shares_this_observation(channel, store, monkeypatch, flight_registered):
    cfg, _, _ = channel
    enroll(channel)
    assert proof.prepare_schedule_proof() and flight_registered() and flight_registered()
    new_pair(store, subject_identity())
    get = permissions._get_current_permissions
    entered, release = Event(), Event()
    calls = []

    def contrary(cfg):
        calls.append(True)
        entered.set()
        assert release.wait(5)
        result = get(cfg)
        result.projection['access']['owner']['user_id'] = 'other-owner'
        return result

    monkeypatch.setattr(permissions, '_get_current_permissions', contrary)
    monkeypatch.setattr(permissions, '_observe_health_owner', lambda *_: None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(proof.refresh_service_proof, store)
        assert entered.wait(5) and flight_registered()
        waiter = pool.submit(proof.refresh_service_proof)
        try:
            assert flight_registered()
        finally:
            release.set()
        assert leader.result(5) is False and waiter.result(5) is False
    assert len(calls) == 1 and not store.active_device()
    assert validated(cfg) is None  # The ordered observation fenced the old pool even without the optional veto.
    # Independently prove that a fresh owner observation sees no connected phone.
    from core.handlers.mobile_health import current_identity
    assert current_identity(store)['owner_subject'] == 'other-owner'
    assert len(calls) > 1 and not store.status()['connected']


@pytest.mark.parametrize('link_ok', [False, True])
def test_link_first_elects_only_one_health_followup(channel, store, monkeypatch, flight_registered, link_ok):
    enroll(channel)
    new_pair(store, subject_identity())
    get = permissions._get_current_permissions
    entered = [Event(), Event()]
    release = [Event(), Event()]
    calls = []

    def sequence(cfg):
        index = len(calls)
        calls.append(index)
        entered[index].set()
        assert release[index].wait(5)
        return get(cfg) if (link_ok, not link_ok)[index] else SimpleNamespace(source='cache')

    monkeypatch.setattr(permissions, '_get_current_permissions', sequence)
    with ThreadPoolExecutor(max_workers=4) as pool:
        leader = pool.submit(proof.refresh_service_proof, periodic=True)
        try:
            assert entered[0].wait(5) and flight_registered()
            health = [pool.submit(proof.refresh_service_proof, store) for _ in range(2)]
            assert flight_registered() and flight_registered() and calls == [0]
            release[0].set()
            assert leader.result(5) is link_ok and entered[1].wait(5) and flight_registered()
            joined = pool.submit(proof.refresh_service_proof, periodic=True)
            assert flight_registered()
        finally:
            for event in release:
                event.set()
        assert [f.result(5) for f in [*health, joined]] == [not link_ok] * 3
    assert calls == [0, 1] and links._active_flight is None


def test_witness_selection_is_scoped_index_range(channel):
    cfg, _, _ = channel
    with get_cached_sqlite_engine(read_only=True).connect() as db:
        seen = []
        raw = db.connection.driver_connection
        raw.set_trace_callback(seen.append)
        try:
            links._select(db, (cfg.remote_access.vibe_cloud.instance_id, pairing_epoch(cfg), device_binding(cfg)))
        finally:
            raw.set_trace_callback(None)
        stmt, = [sql for sql in seen if 'FROM device_channel_links' in sql]
        details = ' '.join(r[-1] for r in db.exec_driver_sql('EXPLAIN QUERY PLAN ' + stmt))
    assert ('SEARCH device_channel_links USING INDEX ix_dcl_proof_witness '
            '(binding=? AND instance_id=? AND pairing_epoch=? AND revoked_at=? AND last_seen>?') in details
    assert 'TEMP B-TREE' not in details
