"""Only the service sweep can open the bounded offline read window."""
from time import time
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core.handlers import mobile_health
from core.mobile_health_contract import MobileError
from storage import device_health_owner_checks, device_health_registry, mobile_read_proof
from storage.db import get_cached_sqlite_engine
from tests.test_mobile_health import clock, mobile_http, store, upload_payload  # noqa: F401
from tests.test_mobile_health_owner_subject import SUBJECT, counts, link_device, new_pair, subject_identity
from tests.fixtures import retired_mobile_cli as cli_mobile
from vibe import cli, permissions, runtime
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_intent_path
from vibe.remote_access import device_binding


def sweep():
    mobile_health.maintenance_pass(None, check_eligibility=True)


def run(*args):
    return cli_mobile.execute(cli_mobile.parse(['mobile', 'health', *args]))


@pytest.fixture
def paired_service(store, mobile_http, monkeypatch):
    _, projection = mobile_http
    projection['access']['owner']['user_id'] = SUBJECT
    paired, _ = new_pair(store, subject_identity())
    store.upload(store.authenticate(paired['credential'], subject_identity()), upload_payload())
    link_device(paired['device_id'])
    ticks = [1000.0]
    monkeypatch.setattr(mobile_read_proof, 'suspend_elapsed', lambda: ticks[0])
    runtime.acquire_service_instance_lock()  # autouse fixture supplies an isolated instance home
    try:
        yield ticks, projection, paired['device_id']
    finally:
        runtime.release_service_instance_lock()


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
    assert run('status')['connected'] and not calls
    from storage import remote_access_authorization_service as binding
    cloud = V2Config.load().remote_access.vibe_cloud
    transition = binding.begin_instance_binding_transition(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)
    assert binding.complete_instance_binding_transition(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind,
                                                       generation=transition['generation'])
    answers = []
    for role in ('owner', 'member', 'viewer'):
        account = AuthorizationContext(is_remote=True, instance_role=role, subject=role, instance_id=cloud.instance_id)
        with invocation_authority(account):
            answers.append(run('status'))
    assert answers[0]['connected'] and answers[1:] == answers[:1] * 2 and not calls
    with store.transaction(read_only=True) as db:
        previous = list(db.execute('SELECT id FROM accesses'))
    other = AuthorizationContext(is_remote=True, instance_role='owner', subject=SUBJECT, instance_id='previous')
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


def test_cold_cli_reads_service_proof_without_network(store, paired_service, monkeypatch, record_property):
    """The CLI has neither the service's process state nor pytest's in-process mocks."""
    import json
    import subprocess
    import sys
    from time import perf_counter
    from vibe.connection_settings import suspend_elapsed

    monkeypatch.setattr(mobile_read_proof, 'suspend_elapsed', suspend_elapsed)
    sweep()
    # A cold process driving the shared provider through the retired adapter (tests/fixtures/retired_mobile_cli.py).
    program = """import sys
from storage import mobile_store
from unittest.mock import patch
from tests.fixtures.retired_mobile_cli import cmd_mobile, parse
with (patch.object(mobile_store, '_now', return_value='2026-11-18T01:00:00+00:00'),
      patch('socket.socket.connect', side_effect=AssertionError('unexpected network connection'))):
    sys.exit(cmd_mobile(parse(sys.argv[1:])))
"""
    for op in ('status', 'read'):
        start = perf_counter()
        result = subprocess.run([sys.executable, '-c', program, 'mobile', 'health', op],
                                capture_output=True, check=True, text=True, timeout=10)
        record_property(f'cold_{op}_seconds', round(perf_counter() - start, 3))
        payload = json.loads(result.stdout)
        assert payload['ok'] and (payload['read_allowed'] if op == 'status' else payload['metrics'])


def test_only_service_sweep_admits_local_status_and_audited_read(store, paired_service, monkeypatch):
    ticks, _, mid = paired_service
    run('status')  # ordinary live checks never mint
    with monkeypatch.context() as m:
        calls = offline(m)
        assert not run('status')['read_allowed'] and len(calls) == 1
    sweep()
    calls = offline(monkeypatch)
    sweep()  # an outage neither revokes nor extends existing proof
    assert len(calls) == 1
    ticks[0] += 179.999
    assert run('status')['device']['id'] == mid
    result = run('read', '--metric', 'steps', '--from', '2026-11-18', '--to', '2026-11-18')
    assert result['metrics']['steps']['items'][0]['value'] is not None
    with store.transaction() as db:
        assert db.execute("SELECT device_id FROM accesses WHERE operation='health.read'").fetchall()[0][0] == mid
    assert len(calls) == 1
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        run('read', '--refresh', '--no-callback')
    assert len(calls) == 2
    ticks[0] = 1180
    assert not run('status')['read_allowed'] and len(calls) == 3


@pytest.mark.parametrize('change', ['epoch', 'binding', 'reset', 'stopped', 'revoke', 'replace', 'full-intent',
                                    'owner-check', 'codes-only', 'unrelated', 'legacy-request', 'legacy-code'])
def test_fenced_snapshot_or_live_fallback(store, paired_service, monkeypatch, change):
    _, _, mid = paired_service
    cfg = V2Config.load()
    sweep()
    with monkeypatch.context() as m:
        assert run('status')['read_allowed']
        calls = offline(m)
        assert run('status')['read_allowed'] and not calls
    if change in ('epoch', 'binding'):
        setattr(cfg.remote_access.vibe_cloud, 'instance_secret' if change == 'epoch' else 'session_secret', 'changed')
        cfg.save()
    elif change == 'reset':
        reset_intent_path().write_text('{}')
    elif change == 'stopped':
        runtime.release_service_instance_lock()
    elif change in ('revoke', 'replace'):
        store.revoke(device_id=mid)
        if change == 'replace':
            new_pair(store, subject_identity())
    elif change.startswith('legacy'):
        with store.transaction() as db:
            if change == 'legacy-request':
                db.execute("UPDATE requests SET owner_subject=NULL,device_id=NULL,consent_device_id=NULL,state='queued'")
            else:
                db.execute("INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at) "
                           "VALUES('unproven','none','inst_123','legacy','2099')")
    else:
        with get_cached_sqlite_engine().begin() as reg:
            binding = device_binding(cfg)
            if change == 'owner-check':
                device_health_owner_checks.queue(reg, binding=binding, epoch=pairing_epoch(cfg), subject=SUBJECT,
                                                 device='synthetic-phone', email='', now=int(time()))
            else:
                targets = device_health_registry.queue_disconnect(
                    reg, binding, SUBJECT, 'other' if change == 'unrelated' else 'synthetic-phone',
                    sids=[], remove_pairing=True, codes_only=change == 'codes-only')
                assert targets == ([] if change == 'unrelated' else [mid])
        sweep()  # cannot mint over a pending intent
    calls = offline(monkeypatch)
    allowed = change in ('unrelated', 'codes-only')
    assert run('status')['read_allowed'] is allowed
    # The reset marker refuses before network; every other ineligible case tries live.
    assert len(calls) == (0 if allowed or change == 'reset' else 1)


@pytest.mark.parametrize('success', [True, False])
def test_service_shares_one_schedule_refresh_and_rechecks_age_under_transaction(store, paired_service, monkeypatch, success):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event
    from config.v2_config import config_file_lock

    ticks, projection, _ = paired_service
    started, joined = Event(), Event()
    calls = []
    class ObservedFlight(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)
    monkeypatch.setattr(mobile_read_proof, 'Future', ObservedFlight)
    def lookup(_):
        calls.append(True)
        started.set()
        assert joined.wait(5)
        return SimpleNamespace(source='live' if success else 'cache', projection=projection)
    monkeypatch.setattr(permissions, 'get_current_permissions', lookup)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(mobile_read_proof.prepare_schedule_proof)
        assert started.wait(5)
        second = pool.submit(mobile_read_proof.prepare_schedule_proof)
        assert first.result(5) is success and second.result(5) is success
    assert len(calls) == 1
    if success:
        with config_file_lock(), get_cached_sqlite_engine().begin() as reg:
            reg.exec_driver_sql('BEGIN IMMEDIATE')
            with store.transaction() as db:
                cfg = V2Config.load()
                validate = mobile_read_proof.validate_schedule_proof_locked
                assert validate(cfg, reg) is None  # A Health witness also needs the private fence.
                ticks[0] += 179
                proof = validate(cfg, reg, health_conn=db)
                assert (proof.instance_id, proof.owner_subject, proof.age_seconds) == ('inst_123', SUBJECT, 179)
                assert (proof.pairing_epoch, proof.binding) == (pairing_epoch(cfg), device_binding(cfg))
                ticks[0] += 1
                assert validate(cfg, reg, health_conn=db) is None
    assert len(calls) == 1


@pytest.mark.parametrize('failure', ['writer_busy', 'replacement_failed', 'process_died'])
def test_failed_veto_cannot_change_live_answer_or_extend_original_window(store, paired_service, monkeypatch, failure):
    import os
    import subprocess
    import sys
    from contextlib import nullcontext

    ticks, projection, _ = paired_service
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
    assert run('status')['read_allowed'] and not calls  # Explicitly bounded residual risk.
    ticks[0] += 1
    assert not run('status')['read_allowed'] and len(calls) == 1


@pytest.mark.parametrize('action', ['expired_check', 'full_disconnect', 'retire_binding'])
def test_completed_local_fence_blocks_old_proof_and_delayed_sweep(store, paired_service, monkeypatch, action):
    from storage import device_registry

    _, projection, mid = paired_service
    cfg = V2Config.load()
    sweep()
    def delayed(_):
        def no_sidecar(*args):
            pytest.fail('authoritative transition wrote the optional proof file')
        with monkeypatch.context() as m:
            m.setattr(mobile_read_proof, 'write_atomic', no_sidecar)
            if action == 'retire_binding':
                device_registry.retire_binding(device_binding(cfg), now=int(time()))
                assert store.active_device()['id'] == mid and counts(store)[0] == 2
            else:
                engine = get_cached_sqlite_engine()
                with engine.begin() as reg:
                    if action == 'full_disconnect':
                        targets = device_health_registry.queue_disconnect(reg, device_binding(cfg), SUBJECT,
                                      'synthetic-phone', sids=[], remove_pairing=True)
                        assert targets == [mid]
                    else:
                        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg),
                            subject=SUBJECT, device='synthetic-phone', email='', now=int(time()) - 601)
                if action == 'expired_check':
                    assert device_health_owner_checks.run_once(lambda: cfg)
                    assert store.active_device()['id'] == mid
                else:
                    assert device_health_registry.finish_pending(engine, targets) is False
                    assert store.active_device() is None and counts(store)[0] == 2
            with m.context() as missing:
                calls = offline(missing)
                assert not run('status')['read_allowed'] and len(calls) == 1
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert not run('status')['read_allowed'] and len(calls) == 1


@pytest.mark.parametrize('record_veto', [True, False])
def test_real_seal_then_refusal_does_not_extend_delayed_sweep(paired_service, monkeypatch, record_veto):
    from vibe import binding_reset as reset, binding_unbind as unbind, remote_access as remote

    ticks, projection, _ = paired_service
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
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
            assert not run('status')['read_allowed']
            assert reset.resume() == {'state': 'not_unbound', 'reason_code': 'invalid_credential', 'operation': op}
            assert not reset_intent_path().exists()
            offline(m)
            assert run('status')['read_allowed'] is not record_veto
        ticks[0] += 179
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert run('status')['read_allowed'] is not record_veto
    ticks[0] += 1
    assert not run('status')['read_allowed'] and len(calls) == 1 + int(record_veto)


def test_host_devices_first_owner_lookup_vetoes_before_offline_health_projection(store, paired_service, monkeypatch):
    from vibe import ui_server
    _, projection, _ = paired_service
    sweep()
    projection['access']['owner']['user_id'] = 'transferred'
    cfg = V2Config.load()
    monkeypatch.setattr(ui_server, '_load_remote_access_config', lambda: cfg)
    monkeypatch.setattr(ui_server, '_request_authorization_context', lambda: None)
    viewer = (device_binding(cfg), SUBJECT, True, None)
    assert ui_server._device_owner_scope(viewer) == ('inst_123', projection['access']['owner']['email'])
    calls = offline(monkeypatch)
    assert not ui_server._device_health_identity(viewer) and len(calls) == 1
    assert not run('status')['read_allowed'] and len(calls) == 2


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
    ticks, _, _ = paired_service
    sweep()
    # Isolated in-memory slot. Exercise both consumers of old evidence (CLI
    # and reservation), not just the schema validator in isolation.
    slot = [mobile_read_proof._slot().copy()]
    if invalid.startswith('missing_'):
        del slot[0][invalid.removeprefix('missing_')]
    elif invalid == 'unknown_field':
        slot[0]['unknown'] = True
    else:
        ticks[0] += 180
    monkeypatch.setattr(mobile_read_proof, '_slot', lambda: slot[0].copy())
    monkeypatch.setattr(mobile_read_proof, 'write_atomic', lambda _, data: slot.__setitem__(0, json.loads(data)))
    with monkeypatch.context() as unavailable:
        calls = offline(unavailable)
        def denied_without_private_open():
            with monkeypatch.context() as no_private:
                no_private.setattr(mobile_read_proof, 'MobileStore', lambda *a, **kw: pytest.fail('opened private SQLite'))
                assert not run('status')['read_allowed']
        denied_without_private_open()
        sweep()
        assert 'verified' not in slot[0]
        denied_without_private_open()
        assert len(calls) == 3
    sweep()  # A fresh live observation, not the rejected record, can authorize again.
    calls = offline(monkeypatch)
    assert run('status')['read_allowed'] and not calls


@pytest.mark.parametrize('command', ['status', 'read'])
@pytest.mark.parametrize('side', ['before', 'after'])
def test_release_orders_a_real_retirement_at_final_registry_select(store, paired_service, monkeypatch, command, side):
    from storage import device_registry

    _, _, mid = paired_service
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof._retired
    pins = []
    def retire_at_pin(reg, binding):
        pins.append(True)
        if len(pins) == 2 and side == 'before':
            device_registry.retire_binding(binding, now=int(time()))
        retired = original(reg, binding)  # First SELECT pins the actual SQLite read snapshot.
        if len(pins) == 2 and side == 'after':
            device_registry.retire_binding(binding, now=int(time()))
        return retired
    monkeypatch.setattr(mobile_read_proof, '_retired', retire_at_pin)
    if side == 'before' and command == 'read':
        with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
            run(command)
    else:
        result = run(command)
        assert (result.get('read_allowed') if command == 'status' else bool(result['metrics'])) is (side == 'after')
    assert len(pins) == 2 and len(calls) == int(side == 'before')
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read'").fetchone()[0] == int(
            command == 'read' and side == 'after')
    assert store.active_device()['id'] == mid and counts(store)[0] == 2
    assert not run('status')['read_allowed']  # Even an admitted overlapping read cannot renew the proof.


@pytest.mark.parametrize('command', ['status', 'read'])
@pytest.mark.parametrize('change', ['promote', 'grant', 'expired'])
def test_final_fences_discard_staged_device_result(store, paired_service, monkeypatch, command, change):
    from storage import device_functions

    ticks, _, mid = paired_service
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof.ReadAdmission.check_external
    checks = []
    def between_snapshots(proof):
        checks.append(True)
        if len(checks) == 2 and change == 'promote':
            with get_cached_sqlite_engine().begin() as reg:
                device_functions.promote(reg, device_binding(V2Config.load()), SUBJECT, 'synthetic-phone', 'new-phone', 'sid')
        original(proof)
        if len(checks) == 2:
            if change == 'expired':
                ticks[0] += 180
            elif change == 'grant':
                from core.mobile_health_contract import METRICS
                from tests.test_mobile_health import heart_manifest
                identity = subject_identity()
                with store.transaction() as db:
                    setup = db.execute("SELECT id FROM requests WHERE operation='health.connect'").fetchone()[0]
                store.cancel_request(setup)
                expansion, _ = store.create_request('health.connect', identity, names=['hrv'])
                code = store.issue_pairing(expansion['id'], identity)
                store.manifest(store.active_device(), heart_manifest(list(METRICS), pairing_code=code['pairing_code'],
                                                                      request_id=expansion['id']))
    monkeypatch.setattr(mobile_read_proof.ReadAdmission, 'check_external', between_snapshots)
    if command == 'status':
        assert not run(command)['read_allowed']
    else:
        with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
            run(command)
    assert len(checks) == 2 and len(calls) == 1
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


@pytest.mark.parametrize('command', ['status', 'read'])
@pytest.mark.parametrize('writes', [1, 2, 3])
def test_benign_commits_restage_under_same_proof_with_bounded_retries(store, paired_service, monkeypatch, command, writes):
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
    if writes == 3 and command == 'read':
        with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
            run(command)
    else:
        result = run(command)
        if command == 'status':
            assert result['read_allowed'] is (writes < 3)
            if writes < 3:
                assert result['live']  # Restaged after the polling update.
        else:
            assert result['metrics']
    assert len(set(attempts)) == 1 and len(attempts) == 2 * min(writes + 1, 3)
    assert len(calls) == int(writes == 3)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM accesses WHERE operation='health.read'").fetchone()[0] == int(
            command == 'read' and writes < 3)


def test_retry_recomputes_the_relative_calendar_before_audit(store, paired_service, monkeypatch):
    sweep()
    calls = offline(monkeypatch)
    original = mobile_read_proof.ReadAdmission.check_external
    checks = []
    def change_calendar(proof):
        original(proof)
        checks.append(True)
        if len(checks) == 2:
            with store.transaction() as db:
                db.execute('UPDATE devices SET manifest=?', ('{"timezone":"Pacific/Honolulu"}',))
    monkeypatch.setattr(mobile_read_proof.ReadAdmission, 'check_external', change_calendar)
    assert run('read')['metrics'] and len(checks) == 4 and not calls
    with store.transaction() as db:
        days = [r[0] for r in db.execute("SELECT to_day FROM accesses WHERE operation='health.read'")]
        assert days == [store._calendar_today(db).isoformat()]


@pytest.mark.parametrize('command', ['status', 'read'])
def test_wrong_manifest_shape_never_escapes_staging(store, paired_service, monkeypatch, command):
    sweep()
    with store.transaction() as db:
        db.execute('UPDATE devices SET manifest=?', ('[]',))
    calls = offline(monkeypatch)
    if command == 'status':
        result = run(command)
        assert not result['read_allowed'] and 'device' not in result
    else:
        with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
            run(command)
    assert len(calls) == 1
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


@pytest.mark.parametrize('stage', ['__init__', 'cleanup', '_calendar_today', 'read_metric'])
def test_private_work_never_holds_config_or_shared_registry_writer(store, paired_service, monkeypatch, stage):
    from contextlib import closing, contextmanager
    import sqlite3
    from config import paths, v2_config
    from storage import mobile_health_reads

    sweep()
    target = mobile_health_reads if stage == 'read_metric' else type(store)
    original = getattr(target, stage)
    entered = []
    depth = []
    def checked(*args, **kwargs):
        assert not depth
        entered.append(True)
        with closing(sqlite3.connect(paths.get_sqlite_state_path(), timeout=0)) as reg:
            reg.execute('BEGIN IMMEDIATE')
        return original(*args, **kwargs)
    monkeypatch.setattr(target, stage, checked)
    @contextmanager
    def fenced():
        with v2_config.config_file_lock():
            depth.append(True)
            try:
                yield
            finally:
                depth.pop()
    monkeypatch.setattr(mobile_read_proof, 'config_file_lock', fenced)
    calls = offline(monkeypatch)
    assert run('read')['metrics'] and entered and not calls


@pytest.mark.parametrize('damaged', ['pending-pairing.json', 'remote-binding-rejection.json', 'reset'])
def test_uncertain_marker_pauses_without_purge_then_new_sweep_works(store, paired_service, monkeypatch, damaged):
    from config import paths
    sweep()
    path = reset_intent_path() if damaged == 'reset' else paths.get_state_dir() / damaged
    path.write_text('{')
    with monkeypatch.context() as m:
        offline(m)
        assert not run('status')['read_allowed']
    sweep()
    assert counts(store)[0] == 2
    path.unlink()
    sweep()
    calls = offline(monkeypatch)
    assert run('status')['read_allowed'] and not calls


@pytest.mark.parametrize('bound', [False, True])
def test_deferred_null_email_no_subject_preserves_worker_disposition(store, mobile_http, bound):
    _, projection = mobile_http
    identity = subject_identity() if bound else {**subject_identity(), 'owner_subject': None}
    paired, _ = new_pair(store, identity)
    mid = paired['device_id']
    link_device(mid)
    projection['access']['owner'] = {'email': None}
    cfg = V2Config.load()
    with get_cached_sqlite_engine().begin() as reg:
        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg), subject=SUBJECT,
                                         device='synthetic-phone', email='', now=int(time()))
    assert device_health_owner_checks.run_once(lambda: cfg) is not bound
    with get_cached_sqlite_engine().begin() as reg:
        held = reg.exec_driver_sql('SELECT next_at FROM device_health_owner_checks WHERE mobile_id=?', (mid,)).first()
        assert bool(held) is bound
        if held:
            assert held[0] > int(time())
    assert store.active_device()['id'] == mid


def test_fresh_sweep_needed_on_replacement_service(paired_service, monkeypatch):
    sweep()
    old = mobile_read_proof._generation
    monkeypatch.setattr(mobile_read_proof, '_generation', lambda pid: 'new-process:' + old(pid) if old(pid) else None)
    with monkeypatch.context() as m:
        calls = offline(m)
        assert not run('status')['read_allowed'] and len(calls) == 1
    sweep()
    calls = offline(monkeypatch)
    assert run('status')['read_allowed'] and not calls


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
        run('read')
    assert len(calls) == 1 and not mobile_read_proof._slot()
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


def test_discarded_device_derived_calendar_error_is_not_a_diagnostic(store, paired_service, monkeypatch):
    sweep()
    with store.transaction() as db:
        db.execute('UPDATE devices SET manifest=?', ('{"timezone":"invalid/private-fixture"}',))
    calls = offline(monkeypatch)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable') as raised:
        run('read')
    assert len(calls) == 1 and 'private-fixture' not in str(raised.value.details)
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()



def test_request_time_counts_even_for_a_slow_successful_sweep(paired_service, monkeypatch):
    ticks, projection, _ = paired_service
    def slow(_):
        ticks[0] += 180
        return SimpleNamespace(source='live', projection=projection)
    monkeypatch.setattr(permissions, 'get_current_permissions', slow)
    sweep()
    calls = offline(monkeypatch)
    assert not run('status')['read_allowed'] and len(calls) == 1


def test_deferred_verifier_on_another_link_can_invalidate_current_proof(store, paired_service, monkeypatch):
    _, projection, mid = paired_service
    sweep()
    link_device('ended', subject='former')
    cfg = V2Config.load()
    with get_cached_sqlite_engine().begin() as reg:
        device_health_owner_checks.queue(reg, binding=device_binding(cfg), epoch=pairing_epoch(cfg), subject='former',
                                         device='synthetic-phone', email='', now=int(time()))
    with monkeypatch.context() as m:
        calls = offline(m)
        assert run('status')['read_allowed'] and not calls  # Queue targets the ended link, not this phone.
    projection['access']['owner']['user_id'] = 'different'
    assert device_health_owner_checks.run_once(lambda: cfg)
    calls = offline(monkeypatch)
    assert not run('status')['read_allowed'] and len(calls) == 1
    assert store.active_device()['id'] == mid and counts(store)[0] == 2


@pytest.mark.parametrize('bad', ['transfer', '401', '403', 'malformed', 'missing-subject'])
def test_negative_observation_vetoes_even_a_late_success(store, paired_service, monkeypatch, bad):
    _, projection, mid = paired_service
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
                mobile_health.current_identity(store, retire=False)
            elif bad == 'missing-subject':
                mobile_health.live_owner()  # standalone status preflight
            else:
                with pytest.raises(MobileError):
                    mobile_health.live_owner()
        return live
    monkeypatch.setattr(permissions, '_get_current_permissions', delayed)
    sweep()
    calls = offline(monkeypatch)
    assert not run('status')['read_allowed'] and len(calls) == 1
    assert store.active_device()['id'] == mid and counts(store)[0] == 2
