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
from vibe import cli, permissions, runtime
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_intent_path
from vibe.remote_access import device_binding


def sweep():
    mobile_health.maintenance_pass(None, check_eligibility=True)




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




