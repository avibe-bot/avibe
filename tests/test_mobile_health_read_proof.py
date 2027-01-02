"""Only the service sweep can open the bounded offline read window."""
import json
import os
from time import time
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core.handlers import devices, mobile_health
from core.mobile_health_contract import MobileError
from storage import device_health_owner_checks, device_health_registry, mobile_read_proof
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_storage.released_health_days import dated_upload
from tests.test_device_health_cleanup import install, pair_health_install, phone  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_mobile_health import clock, mobile_http  # noqa: F401
from storage.models import device_health_links
from vibe import cli, permissions, runtime
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_intent_path
from vibe.remote_access import device_binding


def sweep():
    mobile_health.maintenance_pass(None, check_eligibility=True, open_source=devices.invocation().open_source)


def read():
    day = os.environ['TEST_HEALTH_READ_DAY']
    return devices.health_read(devices.invocation(), ['steps'], start=day, end=day)


def readable():
    try:
        result = read()
    except MobileError as error:
        assert error.code in ('instance_eligibility_unavailable', 'instance_not_eligible')
        return False
    assert result['metrics']['steps']['items'][0]['value'] == {'count': 987654321}
    return True


@pytest.fixture
def store(prepare_moved_device):
    return prepare_moved_device('pair').mobile_store()


@pytest.fixture
def paired_service(store, tagged_device_seed, monkeypatch):
    from tests.test_device_channel_service import candidate

    released = json.loads((tagged_device_seed('pair').parent / 'phone.json').read_text())
    cfg = V2Config.load()
    pair_health_install(cfg, monkeypatch)
    _, viewer, target = phone(cfg, 'test-iphone')
    token, challenge = candidate()
    source = devices.invocation().open_source
    admission = devices.issue_paired_link(viewer, cfg.remote_access.vibe_cloud.instance_id, {'challenge': challenge})
    adopted = devices.redeem_link({'code': admission['code'], 'credential': token}, released['credential'], open_source=source)
    assert adopted['device_id'] == target
    manifest = dict(contract=1, app_version='1', os_version='1', timezone='UTC', capabilities={'health': 'available'})
    grant = devices.report_manifest(token, manifest, open_source=source)['grant_id']
    # Keep two distinct days and share the second with the cold reader below.
    day = released['days'][1]
    monkeypatch.setenv('TEST_HEALTH_READ_DAY', day)
    body = dict(dated_upload(seq=21, day=day, names=['steps']), grant_id=grant, stream='recent')
    assert devices.upload_health_days(token, body, open_source=source)['accepted_seq'] == 21
    projection = {'instance': {'id': 'inst_123'}, 'access': {'owner': {'email': 'owner@test.invalid', 'user_id': 'owner'}}}
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda *_: SimpleNamespace(source='live', projection=projection))
    ticks = [1000.0]
    monkeypatch.setattr(mobile_read_proof, 'suspend_elapsed', lambda: ticks[0])
    runtime.acquire_service_instance_lock()
    try:
        yield SimpleNamespace(ticks=ticks, projection=projection, mid=released['device_id'], target=target,
                              viewer=viewer, token=token, manifest=manifest, epoch=adopted['link_epoch'])
    finally:
        runtime.release_service_instance_lock()


def day_count(store):
    with store.transaction(read_only=True) as db:
        return db.execute('SELECT count(*) FROM health_days').fetchone()[0]


def offline(monkeypatch):
    calls = []

    def cached(cfg):
        calls.append(cfg)
        return SimpleNamespace(source='cache')

    monkeypatch.setattr(permissions, 'get_current_permissions', cached)
    return calls


def test_health_storage_entry_points_refuse_even_with_a_live_service_proof(store, paired_service, monkeypatch):
    from storage import mobile_health_reads
    from vibe.authorization import AuthorizationContext, invocation_authority

    sweep()
    calls = offline(monkeypatch)
    assert devices.health_status(devices.invocation())['connected'] and not calls
    from storage import remote_access_authorization_service as binding
    cloud = V2Config.load().remote_access.vibe_cloud
    assert binding.binding_is_ready_for_pairing(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)
    for role in ('owner', 'member', 'viewer'):
        account = AuthorizationContext(is_remote=True, instance_role=role, subject=role, instance_id=cloud.instance_id)
        with invocation_authority(account):
            if role == 'viewer':
                with pytest.raises(MobileError, match='health_read_forbidden'):
                    devices.health_status(devices.invocation())
            else:
                status = devices.health_status(devices.invocation())
                assert status['read_allowed'] and status['connected'] is (role == 'owner')
                assert ('device' in status) is (role == 'owner')
    assert not calls
    with store.transaction(read_only=True) as db:
        previous = list(db.execute('SELECT id FROM accesses'))
    other = AuthorizationContext(is_remote=True, instance_role='owner', subject='owner', instance_id='previous')
    with invocation_authority(other):
        for operation in (
            lambda: mobile_read_proof.local_result(lambda *_: pytest.fail('entered admitted cache')),
            store.status, store.calendar_today, store.revoke,
            lambda: store.read(['steps'], '2025-11-01', '2026-11-18', by='month', caller='test'),
            lambda: store.create_request('health.refresh', {}), lambda: store.show_request('absent'),
            lambda: store.arm_wait('absent', 'waiter', 1),
            lambda: mobile_health_reads.snapshot_metric(None, {}, 'steps', None, None, None),
            lambda: mobile_health_reads.read_metric(None, {}, 'steps', None, None, 'day', None, None, None),
        ):
            with pytest.raises(MobileError) as refused:
                operation()
            assert (refused.value.code, refused.value.status, refused.value.details) == ('health_sign_in_required', 403, None)
    with store.transaction(read_only=True) as db:
        assert list(db.execute('SELECT id FROM accesses')) == previous
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
    assert store.status()['connected'] and not calls


def test_cold_process_reads_service_proof_without_network(paired_service, monkeypatch, record_property):
    """A separate client has neither the service's process state nor pytest's in-process mocks."""
    import subprocess
    import sys
    from time import perf_counter
    from vibe.connection_settings import suspend_elapsed

    monkeypatch.setattr(mobile_read_proof, 'suspend_elapsed', suspend_elapsed)
    sweep()
    program = """import json, os, sys
from unittest.mock import patch
from core.handlers import devices
with patch('socket.socket.connect', side_effect=AssertionError('unexpected network connection')):
    ctx = devices.invocation()
    day = os.environ['TEST_HEALTH_READ_DAY']
    value = (devices.health_status(ctx) if sys.argv[1] == 'status' else
             devices.health_read(ctx, ['steps'], start=day, end=day))
    print(json.dumps(value))
"""
    for op in ('status', 'read'):
        start = perf_counter()
        result = subprocess.run([sys.executable, '-c', program, op], capture_output=True, check=True, text=True, timeout=10)
        record_property(f'cold_{op}_seconds', round(perf_counter() - start, 3))
        payload = json.loads(result.stdout)
        assert payload['read_allowed'] if op == 'status' else payload['metrics']['steps']['items'][0]['value'] == {'count': 987654321}


def test_only_service_sweep_admits_local_status_and_audited_read(store, paired_service, monkeypatch):
    ticks, mid = paired_service.ticks, paired_service.mid
    devices.health_status(devices.invocation())  # Ordinary checks never mint.
    with monkeypatch.context() as m:
        calls = offline(m)
        assert not readable() and len(calls) == 1
    sweep()
    calls = offline(monkeypatch)
    sweep()  # an outage neither revokes nor extends existing proof
    assert len(calls) == 1
    ticks[0] += 179.999
    assert devices.health_status(devices.invocation())['device']['id'] == paired_service.target
    result = read()
    assert result['metrics']['steps']['items'][0]['value'] is not None
    with store.transaction() as db:
        assert db.execute("SELECT device_id FROM accesses WHERE operation='health.read'").fetchall()[0][0] == mid
    assert len(calls) == 1
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        devices.create_request(devices.invocation(), 'health.refresh', {'metrics': ['steps']})
    assert len(calls) == 2
    ticks[0] = 1180
    assert not readable() and len(calls) == 3


@pytest.mark.parametrize('change', ['epoch', 'binding', 'reset', 'stopped', 'revoke', 'replace', 'full-intent',
                                    'owner-check', 'codes-only', 'unrelated', 'legacy-request', 'legacy-code'])
def test_fenced_snapshot_or_live_fallback(store, paired_service, monkeypatch, change):
    mid = paired_service.mid
    cfg = V2Config.load()
    sweep()
    with monkeypatch.context() as m:
        assert readable()
        calls = offline(m)
        assert readable() and not calls
    if change in ('epoch', 'binding'):
        setattr(cfg.remote_access.vibe_cloud, 'instance_secret' if change == 'epoch' else 'session_secret', 'changed')
        cfg.save()
    elif change == 'reset':
        reset_intent_path().write_text('{}')
    elif change == 'stopped':
        runtime.release_service_instance_lock()
    elif change in ('revoke', 'replace'):
        devices.disconnect_health(devices.invocation(), device=paired_service.target)
        if change == 'replace':
            from tests.test_device_health_service import signed_phones, connect
            replacement, _ = signed_phones(cfg).add('replacement-phone')
            connect(replacement, devices.invocation(), ['steps'])
    elif change.startswith('legacy-'):
        # Old setup debt is not a producing grant. It can neither veto the
        # separately endorsed source nor authorize reading if its proof is gone.
        with store.transaction() as db:
            if change == 'legacy-request':
                assert db.execute("UPDATE requests SET owner_subject=NULL,device_id=NULL,consent_device_id=NULL,state='queued'").rowcount
            else:
                db.execute("INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at) "
                           "VALUES('unproven','none','inst_123','legacy','2099')")
    else:
        with get_cached_sqlite_engine().begin() as reg:
            binding = device_binding(cfg)
            if change == 'owner-check':
                device_health_owner_checks.queue(reg, binding=binding, epoch=pairing_epoch(cfg), subject='owner',
                                                 device=paired_service.target, email='', now=int(time()))
            else:
                targets = device_health_registry.queue_disconnect(
                    reg, binding, 'owner', 'other' if change == 'unrelated' else paired_service.target,
                    sids=[], remove_pairing=True, codes_only=change == 'codes-only')
                assert targets == ([] if change == 'unrelated' else [mid])
        sweep()  # cannot mint over a pending intent
    with monkeypatch.context() as outage:
        calls = offline(outage)
        allowed = change in ('unrelated', 'legacy-request', 'legacy-code')
        assert readable() is allowed
        assert len(calls) == (0 if allowed or change == 'reset' else 1)
        if change.startswith('legacy-'):
            mobile_read_proof.observe(None)  # Real issuer-side veto; the retired debt is still present.
            assert not readable() and len(calls) == 1
    if change == 'codes-only':
        # Codes-only work pauses endorsement, but does not revoke the phone.
        assert not device_health_registry.finish_pending(get_cached_sqlite_engine(), [mid])
        assert store.active_device()['id'] == mid and day_count(store) == 2
        sweep()
        calls = offline(monkeypatch)
        assert readable() and not calls


@pytest.mark.parametrize('success', [True, False])
def test_service_shares_one_schedule_refresh_and_rechecks_age_under_transaction(store, paired_service, monkeypatch, success):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event
    from config.v2_config import config_file_lock
    from storage import device_link_read_proof as links

    started, joined = Event(), Event()
    calls = []
    result = Future.result

    def waiting(future, *args, **kwargs):
        active = links._active_flight
        if active is not None and future is active.outcome:
            joined.set()
        return result(future, *args, **kwargs)

    def lookup(_):
        calls.append(True)
        started.set()
        assert joined.wait(5)
        return SimpleNamespace(source='live' if success else 'cache', projection=paired_service.projection)

    monkeypatch.setattr(Future, 'result', waiting)
    monkeypatch.setattr(permissions, 'get_current_permissions', lookup)
    from tests.fixtures.device_test_helpers import ASYNC_WAIT_TIMEOUT_SECONDS

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(mobile_read_proof.prepare_schedule_proof)
        assert started.wait(ASYNC_WAIT_TIMEOUT_SECONDS)
        second = pool.submit(mobile_read_proof.prepare_schedule_proof)
        assert first.result(ASYNC_WAIT_TIMEOUT_SECONDS) is success and second.result(ASYNC_WAIT_TIMEOUT_SECONDS) is success
    assert len(calls) == 1
    if success:
        with config_file_lock(), get_cached_sqlite_engine().begin() as reg:
            reg.exec_driver_sql('BEGIN IMMEDIATE')
            cfg = V2Config.load()
            validate = mobile_read_proof.validate_schedule_proof_locked
            paired_service.ticks[0] += 179
            proof = validate(cfg, reg)  # The signed link, not Health, witnesses Schedule.
            assert (proof.instance_id, proof.owner_subject, proof.age_seconds) == ('inst_123', 'owner', 179)
            assert (proof.pairing_epoch, proof.binding) == (pairing_epoch(cfg), device_binding(cfg))
            with store.transaction(read_only=True) as db:
                assert validate(cfg, reg, health_conn=db) == proof
                paired_service.ticks[0] += 1
                assert validate(cfg, reg, health_conn=db) is None
    assert len(calls) == 1


@pytest.mark.parametrize('failure', ['writer_busy', 'replacement_failed', 'process_died'])
def test_failed_veto_cannot_change_live_answer_or_extend_original_window(store, paired_service, monkeypatch, failure):
    import os
    import subprocess
    import sys
    from contextlib import nullcontext

    ticks, projection = paired_service.ticks, paired_service.projection
    sweep()
    projection['access']['owner']['user_id'] = 'transferred'
    if failure == 'process_died':
        # Model a verifier that dies at the atomic publication boundary (only
        # the hermetic child exits, before replacing the existing artifact).
        program = """import os
from types import SimpleNamespace
from config import atomic_io
from vibe import permissions
p = {'instance': {'id': 'inst_123'}, 'access': {'owner': {'user_id': 'transferred'}}}
permissions._get_current_permissions = lambda cfg: SimpleNamespace(source='live', projection=p)
atomic_io.replace_snapshot = lambda *a: os._exit(73)
permissions.get_current_permissions()
"""
        assert subprocess.run([sys.executable, '-c', program], env=dict(os.environ), timeout=10).returncode == 73
    else:
        with (get_cached_sqlite_engine().begin() if failure == 'writer_busy' else nullcontext()) as reg:
            if reg is not None:
                reg.exec_driver_sql('BEGIN IMMEDIATE')
            with monkeypatch.context() as m:
                if failure == 'replacement_failed':
                    def unavailable(*a):
                        raise OSError('fixture storage unavailable')
                    m.setattr(mobile_read_proof, 'write_atomic', unavailable)
                assert mobile_health.live_owner()['owner_subject'] == 'transferred'
    calls = offline(monkeypatch)
    ticks[0] += 179
    assert readable() and not calls  # Explicitly bounded residual risk.
    ticks[0] += 1
    assert not readable() and len(calls) == 1


@pytest.mark.parametrize('action', ['expired_check', 'full_disconnect', 'retire_binding'])
def test_completed_local_fence_blocks_old_proof_and_delayed_sweep(store, paired_service, monkeypatch, action):
    from storage import device_registry

    projection, mid = paired_service.projection, paired_service.mid
    cfg = V2Config.load()
    sweep()
    def delayed(_):
        def no_sidecar(*args):
            pytest.fail('authoritative transition wrote the optional proof file')
        with monkeypatch.context() as m:
            m.setattr(mobile_read_proof, 'write_atomic', no_sidecar)
            if action == 'retire_binding':
                device_registry.retire_binding(device_binding(cfg), now=int(time()))
                assert store.active_device()['id'] == mid and day_count(store) == 2
            else:
                engine = get_cached_sqlite_engine()
                with engine.begin() as reg:
                    if action == 'full_disconnect':
                        targets = device_health_registry.queue_disconnect(reg, device_binding(cfg), 'owner',
                                      paired_service.target, sids=[], remove_pairing=True)
                        assert targets == [mid]
                    else:
                        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg),
                            subject='owner', device=paired_service.target, email='', now=int(time()) - 601)
                if action == 'expired_check':
                    assert device_health_owner_checks.run_once(lambda: cfg)
                    assert store.active_device()['id'] == mid
                else:
                    assert device_health_registry.finish_pending(engine, targets) is False
                    assert store.active_device() is None and day_count(store) == 2
            with m.context() as missing:
                calls = offline(missing)
                assert not readable() and len(calls) == int(action != 'retire_binding')
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert not readable() and len(calls) == int(action != 'retire_binding')


@pytest.mark.parametrize('record_veto', [True, False])
def test_real_seal_then_refusal_does_not_extend_delayed_sweep(paired_service, monkeypatch, record_veto):
    from vibe import binding_reset as reset, binding_unbind as unbind, remote_access as remote

    ticks, projection = paired_service.ticks, paired_service.projection
    monkeypatch.setattr(remote, 'stop', lambda cfg: {'ok': True})
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda cfg: None)
    monkeypatch.setattr(remote, '_release_direct_lifecycle_after_refused_change', lambda *args: None)
    monkeypatch.setattr(unbind, 'send_original', lambda *args, **kwargs: 'invalid_credential')
    sweep()
    def delayed(cfg):
        def fail_write(*args):
            assert reset_intent_path().exists()  # Journal was published before the optional veto.
            raise OSError('synthetic sidecar failure')
        with monkeypatch.context() as m:
            if not record_veto:
                m.setattr(mobile_read_proof, 'write_atomic', fail_write)
            op = reset.seal_unbind(reset.unbind_snapshot())
            assert not readable()
            assert reset.resume() == {'state': 'not_unbound', 'reason_code': 'invalid_credential', 'operation': op}
            assert not reset_intent_path().exists()
            offline(m)
            assert readable() is not record_veto
        ticks[0] += 179
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert readable() is not record_veto
    ticks[0] += 1
    assert not readable() and len(calls) == 1 + int(record_veto)


def test_preloaded_config_cannot_validate_across_pairing_rotation(store, paired_service):
    from config.v2_config import config_file_lock
    sweep()
    before = V2Config.load()
    changed = V2Config.load()
    changed.remote_access.vibe_cloud.instance_secret = 'new-synthetic-secret'
    changed.save()
    with config_file_lock(), get_cached_sqlite_engine().begin() as reg:
        reg.exec_driver_sql('BEGIN IMMEDIATE')
        with store.transaction() as db:
            assert mobile_read_proof.validate_schedule_proof_locked(before, reg, health_conn=db) is None


@pytest.mark.parametrize('invalid', ['missing_subject', 'missing_attempt', 'unknown_field', 'expired'])
def test_rejected_proof_stays_non_authorizing_across_offline_sweep(store, paired_service, monkeypatch, invalid):
    import json
    ticks = paired_service.ticks
    sweep()
    path = mobile_read_proof._path()
    evidence = json.loads(path.read_text())
    if invalid.startswith('missing_'):
        del evidence[invalid.removeprefix('missing_')]
    elif invalid == 'unknown_field':
        evidence['unknown'] = True
    else:
        ticks[0] += 180
    path.write_text(json.dumps(evidence))
    with monkeypatch.context() as unavailable:
        calls = offline(unavailable)
        def denied_without_private_open():
            with monkeypatch.context() as no_private:
                from storage.device_health_selection import Selection
                no_private.setattr(Selection, 'read', lambda *a, **kw: pytest.fail('read private values'))
                assert not readable()
        denied_without_private_open()
        sweep()
        assert 'verified' not in mobile_read_proof._slot()
        denied_without_private_open()
        assert len(calls) == 3
    sweep()  # A fresh live observation, not the rejected record, can authorize again.
    calls = offline(monkeypatch)
    assert readable() and not calls


@pytest.mark.parametrize('side', ['before', 'after'])
def test_release_orders_a_real_retirement_at_final_registry_select(store, paired_service, monkeypatch, side):
    from storage import device_registry

    mid = paired_service.mid
    sweep()
    calls = offline(monkeypatch)
    from storage import device_link_read_proof as links
    original = links.base_admits
    pins = []
    def retire_at_pin(reg, record):
        binding = record['scope'][2]
        pins.append(True)
        if len(pins) == 2 and side == 'before':
            device_registry.retire_binding(binding, now=int(time()))
        retired = original(reg, record)  # First SELECT pins the actual SQLite read snapshot.
        if len(pins) == 2 and side == 'after':
            device_registry.retire_binding(binding, now=int(time()))
        return retired
    monkeypatch.setattr(links, 'base_admits', retire_at_pin)
    assert readable() is (side == 'after')
    # A retired binding refuses the live fallback locally, before the issuer.
    assert len(pins) == 2 and not calls
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read'").fetchone()[0] == int(
            side == 'after')
    assert store.active_device()['id'] == mid and day_count(store) == 2
    assert not readable()  # Even an admitted overlapping read cannot renew the proof.


@pytest.mark.parametrize('side', ['before', 'after'])
def test_status_orders_a_real_retirement_at_its_registry_snapshot(store, paired_service, monkeypatch, side):
    from storage import device_registry, device_health_retirement

    sweep()
    calls = offline(monkeypatch)
    original = device_health_retirement.observed_owner
    pins = []

    def retire_at_pin(reg, scope):
        pins.append(True)
        if side == 'before':
            device_registry.retire_binding(scope[1], now=int(time()))
        owner = original(reg, scope)
        if side == 'after':
            device_registry.retire_binding(scope[1], now=int(time()))
        return owner

    with monkeypatch.context() as interleave:
        interleave.setattr(device_health_retirement, 'observed_owner', retire_at_pin)
        status = devices.health_status(devices.invocation())
        assert status['read_allowed'] is (side == 'after')
    assert pins == [True] and not calls
    assert not devices.health_status(devices.invocation())['read_allowed']
    with store.transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()
    assert store.active_device()['id'] == paired_service.mid and day_count(store) == 2


def test_status_refuses_promoted_association_without_disclosing_old_device(store, paired_service, monkeypatch):
    from storage import device_functions

    sweep()
    calls = offline(monkeypatch)
    assert devices.health_status(devices.invocation())['device']['id'] == paired_service.target
    with get_cached_sqlite_engine().begin() as reg:
        sid = reg.exec_driver_sql('SELECT issuer_sid FROM device_health_links WHERE mobile_id=?', (paired_service.mid,)).scalar_one()
        device_functions.promote(reg, device_binding(V2Config.load()), 'owner', paired_service.target, 'new-phone', sid)
    result = devices.health_status(devices.invocation())
    assert not result['read_allowed'] and 'device' not in result and not calls
    with store.transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


@pytest.mark.parametrize('change', ['promote', 'grant', 'expired'])
def test_final_fences_discard_staged_device_result(store, paired_service, monkeypatch, change):
    from storage import device_functions

    ticks = paired_service.ticks
    if change == 'grant':
        from tests.test_device_health_consent import Phone
        from vibe.authorization import AuthorizationContext
        ctx = AuthorizationContext(is_remote=True, subject='owner', instance_role='owner', instance_id='inst_123', instance_kind='personal')
        producer = Phone(paired_service.viewer, paired_service.target, ctx, token=paired_service.token, epoch=paired_service.epoch, paired=True)
        claim = producer.claim(producer.enqueue())
        approval = producer.approve(claim, ['sleep'])
    elif change == 'promote':
        with get_cached_sqlite_engine().connect() as reg:
            issuer_sid, = reg.exec_driver_sql('SELECT issuer_sid FROM device_health_links WHERE mobile_id=?', (paired_service.mid,)).one()
    live_permissions = permissions.get_current_permissions
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof.ReadAdmission.check_external
    checks, published = [], []
    def between_snapshots(proof):
        checks.append(True)
        if len(checks) == 2 and change == 'promote':
            with get_cached_sqlite_engine().begin() as reg:
                device_functions.promote(reg, device_binding(V2Config.load()), 'owner', paired_service.target, 'new-phone', issuer_sid)
                assert reg.exec_driver_sql('SELECT device_id FROM device_health_links WHERE mobile_id=?', (paired_service.mid,)).scalar_one() == 'new-phone'
        original(proof)
        if len(checks) == 2:
            if change == 'expired':
                ticks[0] += 180
            elif change == 'grant':
                with monkeypatch.context() as writer:
                    # Only the separate consent operation reaches its live issuer.
                    writer.setattr(permissions, 'get_current_permissions', live_permissions)
                    published.append(producer.consume(claim, ['sleep'], approval))
    monkeypatch.setattr(mobile_read_proof.ReadAdmission, 'check_external', between_snapshots)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        read()
    # Publishing a new grant also commits private work. After the pinned final
    # check the reducer detects that write; its retry must reject the old grant.
    assert len(checks) == (3 if change == 'grant' else 2) and len(calls) == 1
    if change == 'grant':
        assert len(published) == 1 and published[0]
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


@pytest.mark.parametrize('writes', [1, 2, 3])
def test_status_uses_one_private_snapshot_across_benign_commits(store, paired_service, monkeypatch, writes):
    import sqlite3
    sweep()
    calls = offline(monkeypatch)
    # A competing polling write may commit (WAL) or have to retry once the
    # snapshot closes. Neither case makes status combine old and new state.
    original = type(store)._status_snapshot
    attempts, blocked = [], []

    def heartbeat(n):
        with store.transaction(timeout=0) as writer:
            writer.execute('UPDATE devices SET polling_until=? WHERE id=?', (f'2099-01-0{n+1}', paired_service.mid))

    def concurrent(db, row):
        for n in range(writes):
            attempts.append(n)
            try:
                heartbeat(n)
            except sqlite3.OperationalError as error:
                assert 'locked' in str(error)
                blocked.append(n)
        return original(db, row)
    with monkeypatch.context() as change:
        change.setattr(type(store), '_status_snapshot', staticmethod(concurrent))
        status = devices.health_status(devices.invocation())
        assert status['read_allowed'] and not status['live']
    assert attempts == list(range(writes)) and not calls
    for n in blocked:
        heartbeat(n)
    assert devices.health_status(devices.invocation())['live'] and not calls
    with store.transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


@pytest.mark.parametrize('writes', [1, 2, 3])
def test_benign_commits_restage_under_same_proof_with_bounded_retries(store, paired_service, monkeypatch, writes):
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof.ReadAdmission.check_external
    attempts = []
    def between_snapshots(proof):
        original(proof)
        attempts.append(proof)
        if len(attempts) % 2 == 0 and len(attempts) // 2 <= writes:
            with store.transaction() as db:
                db.execute('UPDATE devices SET polling_until=?', (f'2099-01-0{len(attempts)}',))
    monkeypatch.setattr(mobile_read_proof.ReadAdmission, 'check_external', between_snapshots)
    assert readable() is (writes < 3)
    assert len(set(attempts)) == 1 and len(attempts) == 2 * min(writes + 1, 3)
    assert len(calls) == int(writes == 3)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read'").fetchone()[0] == int(
            writes < 3)


def test_retry_recomputes_the_relative_calendar_before_audit(store, paired_service, monkeypatch):
    from storage import mobile_store

    devices.report_manifest(paired_service.token, {**paired_service.manifest, 'timezone': 'Pacific/Honolulu'},
                            open_source=devices.invocation().open_source)
    sweep()
    now = ['2026-11-18T09:59:59+00:00']  # 23:59:59 on the phone.
    monkeypatch.setattr(mobile_store, '_now', lambda: now[0])
    calls = offline(monkeypatch)
    original = mobile_read_proof.ReadAdmission.check_external
    checks = []
    def change_calendar(proof):
        original(proof)
        checks.append(True)
        if len(checks) == 2:
            with store.transaction() as db:
                db.execute('UPDATE devices SET polling_until=?', ('2099',))
            now[0] = '2026-11-18T10:00:00+00:00'  # The retry crosses local midnight.
    monkeypatch.setattr(mobile_read_proof.ReadAdmission, 'check_external', change_calendar)
    assert devices.health_read(devices.invocation(), ['steps'], period='today')['metrics'] and len(checks) == 4 and not calls
    with store.transaction() as db:
        days = [r[0] for r in db.execute("SELECT to_day FROM accesses WHERE operation='health.read'")]
        assert days == ['2026-11-18']


@pytest.mark.parametrize('command', ['status', 'read'])
def test_wrong_manifest_shape_never_escapes_staging(phones, monkeypatch, command):
    from core.handlers import devices
    from tests.test_device_health_service import connect

    store, add = phones
    phone = add('owner', 'proof-phone').enroll()
    ctx = devices.invocation()
    connect(phone, ctx, ['steps'])
    runtime.acquire_service_instance_lock()
    try:
        assert mobile_read_proof.refresh_service_proof(store) and mobile_read_proof._slot()['health']
        with store.transaction() as db:
            assert db.execute('UPDATE devices SET manifest=?', ('[]',)).rowcount == 1
        calls = offline(monkeypatch)
        if command == 'status':
            result = devices.health_status(ctx)
            assert not result['read_allowed'] and 'device' not in result
            assert not calls  # Status is a local observation, not an issuer-backed data read.
        else:
            with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
                devices.health_read(ctx, ['steps'], period='today')
            assert len(calls) == 1
        with store.transaction() as db:
            assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('stage', ['_read_selected', 'snapshot', 'window', 'read_metric'])
def test_private_work_never_holds_config_or_shared_registry_writer(store, paired_service, monkeypatch, stage):
    from contextlib import closing, contextmanager
    import sqlite3
    from config import paths, v2_config
    from storage import mobile_health_reads

    sweep()
    from storage.device_health_selection import Selection
    target = {'snapshot': Selection, 'read_metric': mobile_health_reads}.get(stage, type(store))
    method = '_read_selected' if stage == 'window' else stage
    original = getattr(target, method)
    entered = []
    depth = []

    def check():
        assert not depth
        with closing(sqlite3.connect(paths.get_sqlite_state_path(), timeout=0)) as reg:
            reg.execute('BEGIN IMMEDIATE')
        entered.append(True)

    def checked(*args, **kwargs):
        if stage == 'window':
            window = kwargs['window']
            def release_window(today):
                check()
                return window(today)
            kwargs['window'] = release_window
        else:
            check()
        return original(*args, **kwargs)

    monkeypatch.setattr(target, method, checked)
    # Both config_file_lock and try_config_file_lock take this same file lock.
    original_lock = v2_config._config_file_lock
    @contextmanager
    def fenced(*args, **kwargs):
        with original_lock(*args, **kwargs):
            depth.append(True)
            try:
                yield
            finally:
                depth.pop()
    monkeypatch.setattr(v2_config, '_config_file_lock', fenced)
    calls = offline(monkeypatch)
    assert read()['metrics'] and entered and not calls


@pytest.mark.parametrize('damaged', ['pending-pairing.json', 'remote-binding-rejection.json', 'reset'])
def test_uncertain_marker_pauses_without_purge_then_new_sweep_works(store, paired_service, monkeypatch, damaged):
    from config import paths
    sweep()
    path = reset_intent_path() if damaged == 'reset' else paths.get_state_dir() / damaged
    path.write_text('{')
    with monkeypatch.context() as m:
        offline(m)
        assert not readable()
    if damaged == 'reset':
        with pytest.raises(MobileError, match='instance_not_eligible'):
            sweep()
    else:
        sweep()
    assert day_count(store) == 2
    path.unlink()
    sweep()
    calls = offline(monkeypatch)
    assert readable() and not calls


@pytest.mark.parametrize('bound', [False, True])
def test_deferred_null_email_no_subject_preserves_worker_disposition(prepare_moved_device, monkeypatch, bound):
    from sqlalchemy import select
    from storage.models import device_health_links as links

    store = prepare_moved_device('pair' if bound else 'clear-enrollment').mobile_store()
    current = store.active_device()
    mid = current['id']
    assert bool(current['owner_subject']) is bound
    cfg = V2Config.load()
    projection = {'instance': {'id': cfg.remote_access.vibe_cloud.instance_id}, 'access': {'owner': {'email': None}}}
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda *_: SimpleNamespace(source='live', projection=projection))
    with get_cached_sqlite_engine().begin() as reg:
        subject, device = reg.execute(select(links.c.subject, links.c.device_id).where(links.c.mobile_id == mid)).one()
        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg), subject=subject,
                                         device=device, email='', now=int(time()))
    assert not device_health_owner_checks.run_once(lambda: cfg)
    with get_cached_sqlite_engine().begin() as reg:
        held = reg.exec_driver_sql('SELECT next_at FROM device_health_owner_checks WHERE mobile_id=?', (mid,)).one()
        assert held[0] > int(time())
    assert store.active_device()['id'] == mid


def test_fresh_sweep_needed_on_replacement_service(paired_service, monkeypatch):
    sweep()
    old = mobile_read_proof._generation
    monkeypatch.setattr(mobile_read_proof, '_generation', lambda pid: 'new-process:' + old(pid) if old(pid) else None)
    with monkeypatch.context() as m:
        calls = offline(m)
        assert not readable() and len(calls) == 1
    sweep()
    calls = offline(monkeypatch)
    assert readable() and not calls


def test_slot_veto_across_external_pin_discards_prior_attempt(store, paired_service, monkeypatch):
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof._retired
    pins = []
    def observe_at_select(reg, binding):
        retired = original(reg, binding)
        pins.append(True)
        if len(pins) == 2:
            mobile_read_proof.observe('different')
        return retired
    monkeypatch.setattr(mobile_read_proof, '_retired', observe_at_select)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        read()
    assert len(calls) == 1 and not mobile_read_proof._slot()
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


def test_discarded_device_derived_calendar_error_is_not_a_diagnostic(store, paired_service, monkeypatch):
    sweep()
    from storage import device_channel_registry as registry
    import json
    with get_cached_sqlite_engine().begin() as reg:
        reg.execute(registry.links.update().where(registry.links.c.device_id == paired_service.target).values(
            manifest=json.dumps({**paired_service.manifest, 'timezone': 'invalid/private-fixture'})))
    calls = offline(monkeypatch)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable') as raised:
        devices.health_read(devices.invocation(), ['steps'], period='today')
    assert len(calls) == 1 and 'private-fixture' not in str(raised.value.details)
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


def test_request_time_counts_even_for_a_slow_successful_sweep(paired_service, monkeypatch):
    ticks, projection = paired_service.ticks, paired_service.projection
    def slow(_):
        ticks[0] += 180
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, 'get_current_permissions', slow)
    sweep()
    calls = offline(monkeypatch)
    assert not readable() and len(calls) == 1


def test_deferred_verifier_on_another_link_can_invalidate_current_proof(store, paired_service, monkeypatch):
    projection, mid = paired_service.projection, paired_service.mid
    sweep()
    cfg = V2Config.load()
    with get_cached_sqlite_engine().begin() as reg:
        reg.execute(device_health_links.insert().values(mobile_id='ended', binding=device_binding(cfg),
                    subject='former', device_id='synthetic-phone', linked_at='2026-11-18T00:00:00+00:00'))
        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg), subject='former',
                                         device='synthetic-phone', email='', now=int(time()))
    with monkeypatch.context() as m:
        calls = offline(m)
        assert readable() and not calls  # Queue targets the ended link, not this phone.
    projection['access']['owner']['user_id'] = 'different'
    assert device_health_owner_checks.run_once(lambda: cfg)
    calls = offline(monkeypatch)
    assert not readable() and len(calls) == 1
    assert store.active_device()['id'] == mid and day_count(store) == 2


@pytest.mark.parametrize('bad', ['transfer', '401', '403', 'malformed', 'missing-subject'])
def test_negative_observation_vetoes_even_a_late_success(store, paired_service, monkeypatch, bad):
    projection, mid = paired_service.projection, paired_service.mid
    sweep()
    live = SimpleNamespace(source='live', projection=projection)
    def delayed(cfg):
        # A second process's Health observation while the old sweep waits for its GET.
        def negative(_):
            if bad in ('401', '403'):
                raise permissions.PermissionsBackendError(int(bad))
            if bad == 'malformed':
                raise permissions.PermissionsInvalidResponseError('invalid')
            owner = {'user_id': 'other'} if bad == 'transfer' else {'email': 'old@test.invalid'}
            return SimpleNamespace(source='live', projection={**projection, 'access': {'owner': owner}})
        with monkeypatch.context() as m:
            m.setattr(permissions, '_get_current_permissions', negative)
            if bad == 'transfer':
                mobile_health.live_owner(cfg)  # The separate verifier observes a different signed subject.
            elif bad == 'missing-subject':
                mobile_health.live_owner()  # standalone status preflight
            else:
                with pytest.raises(MobileError):
                    mobile_health.live_owner()
        return live
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert not readable() and len(calls) == 1
    assert store.active_device()['id'] == mid and day_count(store) == 2
