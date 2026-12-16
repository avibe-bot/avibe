"""Command storage answers are optional disclosures, never admission grants."""
from contextlib import contextmanager
from dataclasses import replace

import pytest

from core.handlers import devices, device_schedule as schedule
from core.mobile_health_contract import MobileError
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_health_cleanup import install, pair_health_install  # noqa: F401
from vibe import internal_client, permissions
from vibe.authorization import AuthorizationContext
from vibe.device_storage_state import RESTAGE_KEY


def forbidden(*args, **kwargs):
    pytest.fail('unexpected private, account or controller access')


@pytest.fixture
def bound(fresh_paired_home, install, monkeypatch):
    pair_health_install(install, monkeypatch)
    monkeypatch.setattr(permissions, 'get_current_permissions', forbidden)
    monkeypatch.setattr(devices, 'live_owner', forbidden)
    return replace(devices.invocation(), open_source=forbidden)


@pytest.mark.parametrize('command', ['health', 'alarm', 'reminder', 'request'])
def test_storage_answer_is_read_only_and_controller_is_outside_locks(bound, monkeypatch, command):
    from core.handlers import device_health_service as health
    from sqlalchemy import event
    engine = get_cached_sqlite_engine()
    held, probes = [], []

    def traced(original, name):
        @contextmanager
        def enter(*a, **kw):
            with original(*a, **kw) as result:
                held.append(name)
                try:
                    yield result
                finally:
                    assert held.pop() == name
        return enter

    for mod, attr in ((devices, 'config_file_lock'), (health, 'config_file_lock'), (devices, '_preflight_read')):
        monkeypatch.setattr(mod, attr, traced(getattr(mod, attr), attr))
    def read_only(conn, cursor, statement, *unused):
        assert statement.lstrip().split()[0].upper() in {'SELECT', 'BEGIN', 'PRAGMA'}
    for sample, expected, details in [
            ({'device_storage': 'waiting'}, 'device_storage_waiting', None),
            ({'device_storage': 'waiting', 'device_quiet_home': True}, 'device_storage_waiting', None),
            ({'device_storage': 'waiting', 'device_storage_reason': 'low_space'}, 'device_storage_waiting', {'reason': 'low_space'}),
            ({'device_storage': 'waiting', 'device_quiet_home': True, 'device_storage_reason': 'low_space'}, 'device_storage_waiting', {'reason': 'low_space'}),
            ({'device_storage': 'unusable'}, 'device_storage_unusable', None),
            ({'device_storage': 'ready', 'device_staged_generation': 'g'}, None, None),
            ({'device_storage': 'ready'}, 'private_storage_unavailable', None),
            (None, None, None), ({}, None, None)]:
        def probe():
            assert held == []
            probes.append(1)
            return sample
        monkeypatch.setattr(internal_client, 'health_identity_sync', probe)
        event.listen(engine, 'before_cursor_execute', read_only)
        try:
            if expected is None:
                assert devices.require_ready_storage(bound, command) is None
            else:
                with pytest.raises(MobileError) as denied:
                    devices.require_ready_storage(bound, command)
                assert (denied.value.code, denied.value.status, denied.value.details) == (expected, 503, details)
        finally:
            event.remove(engine, 'before_cursor_execute', read_only)
    assert len(probes) == 9
    def stale():
        assert held == []
        with engine.begin() as reg:
            reg.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)', (RESTAGE_KEY, 'true', 1))
        return {'device_storage': 'ready', 'device_staged_generation': 'old'}
    monkeypatch.setattr(internal_client, 'health_identity_sync', stale)
    with pytest.raises(MobileError, match='device_storage_waiting'):
        devices.require_ready_storage(bound, command)


@pytest.mark.parametrize('command', ['health', 'alarm', 'reminder', 'request'])
@pytest.mark.parametrize('reason', ['floor', 'session', 'retired', 'instance', 'reset'])
def test_precheck_delegates_without_disclosure_on_refusal(bound, install, monkeypatch, command, reason):
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda: {'device_storage':'unusable'})
    if reason == 'floor':
        bound = replace(bound, authority=AuthorizationContext(instance_role=None))
    elif reason == 'session':
        bound = replace(bound, session_id='missing-or-archived')
    elif reason == 'retired':
        with get_cached_sqlite_engine().begin() as reg:
            reg.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                                ('remote_access.retired_registry.v1:' + devices._scope(install)[1], 'true', 1))
    elif reason == 'instance':
        bound = replace(bound, authority=AuthorizationContext(instance_role='owner', is_remote=True,
                                                              instance_id='elsewhere', subject='owner'))
    else:
        from vibe import binding_admission
        monkeypatch.setattr(binding_admission, 'reset_in_progress', lambda: True)
        monkeypatch.setattr(internal_client, 'health_identity_sync', forbidden)
    def answer():
        try:
            if command == 'health':
                return devices.health_status(bound)
            if command == 'request':
                return devices.show_request(bound, 'fixture-request')
            return devices.list_items(bound, command)
        except MobileError as error:
            return error.code, error.status

    if reason == 'reset':
        assert devices.require_ready_storage(bound, command) is None
        return
    original = answer()
    assert devices.require_ready_storage(bound, command) is None
    assert answer() == original
    assert 'device_storage_waiting' not in str(original) and 'device_storage_unusable' not in str(original)


def test_health_only_viewer_is_not_given_storage_state_for_schedule_request(bound, monkeypatch):
    from core.handlers import device_health_commands
    viewer = replace(bound, authority=AuthorizationContext(instance_role='viewer'))
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda: {'device_storage':'waiting'})
    # Model an already classified schedule request: the operation-specific
    # handler must still deny it. The precheck must not ask the private hint.
    monkeypatch.setattr(device_health_commands, 'request_hint', forbidden)
    assert devices.require_ready_storage(viewer, 'request') is None
    monkeypatch.setattr(device_health_commands, 'request_hint', lambda *a, **kw: 'alarm.create')
    with pytest.raises(MobileError) as denied:
        devices.show_request(viewer, 'fixture-schedule-request')
    assert (denied.value.code, denied.value.status) == ('instance_access_forbidden', 403)
