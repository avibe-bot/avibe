"""Refusal evidence for the first Health status on a staged, runtime-bound home."""
from contextlib import contextmanager
from dataclasses import replace

import pytest

from core.handlers import devices
from storage import device_health_source as sources
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_health_cleanup import install, pair_health_install  # noqa: F401
from vibe import permissions


def _unexpected(*args, **kwargs):
    pytest.fail('ownerless status must not open a private source or ask the account service')


def _unknown(code):
    return {'read_allowed': False, 'sync_state': 'unknown', 'diagnostic': {'code': code}}


@pytest.mark.parametrize('case', ['first', 'link-without-observation', 'retired', 'pending-transfer', 'main-error',
                                  'waiting', 'unusable', 'controller-unreachable', 'ready-then-restaged'])
def test_ownerless_status_uses_only_the_current_main_snapshot(fresh_paired_home, install, monkeypatch, case):
    from core.handlers import device_health_service as health
    from vibe import internal_client
    from vibe.device_storage_state import READY, RESTAGE_KEY, current_state

    pair_health_install(install, monkeypatch)
    with serving_paired_origin(monkeypatch, install):
        assert current_state() == READY
        scope = devices._scope(install)
        engine = get_cached_sqlite_engine()
        with engine.begin() as reg:
            assert reg.exec_driver_sql('SELECT count(*) FROM device_channel_observations').scalar_one() == 0
            assert reg.exec_driver_sql('SELECT count(*) FROM device_channel_links').scalar_one() == 0
            if case == 'link-without-observation':
                reg.exec_driver_sql('INSERT INTO device_channel_links '
                                    '(instance_id,binding,pairing_epoch,subject,device_id,epoch,last_seen,grant_revision) '
                                    'VALUES (?,?,?,\'owner\',\'dev\',\'epoch\',0,0)', scope)
            elif case in {'retired', 'pending-transfer'}:
                key = sources.TRANSFER_ROOT if case == 'pending-transfer' else 'remote_access.retired_registry.v1:' + scope[1]
                reg.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?, ?, ?)', (key, '{}', 1))
            elif case == 'main-error':
                reg.exec_driver_sql('DROP TABLE device_channel_links')
        held, samples = set(), []

        def tracked(name, original):
            @contextmanager
            def enter(*args, **kwargs):
                with original(*args, **kwargs) as value:
                    held.add(name)
                    try:
                        yield value
                    finally:
                        held.remove(name)
            return enter

        monkeypatch.setattr(health, 'config_file_lock', tracked('config', health.config_file_lock))
        monkeypatch.setattr(devices, '_preflight_read', tracked('main', devices._preflight_read))
        real_probe = internal_client.health_identity_sync

        def probe():
            assert not held, f'controller queried while holding {held}'
            samples.append(case)
            if case == 'controller-unreachable':
                return None
            if case in {'waiting', 'unusable'}:
                return {'device_storage': case}
            sampled = real_probe()
            if case == 'ready-then-restaged':
                with engine.begin() as reg:
                    reg.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                                        (RESTAGE_KEY, 'true', 1))
            return sampled

        monkeypatch.setattr(internal_client, 'health_identity_sync', probe)
        ctx = replace(devices.invocation(), open_source=_unexpected)
        monkeypatch.setattr(permissions, 'get_current_permissions', _unexpected)
        code = {'first': 'no_linked_device', 'main-error': 'registry_unavailable'}.get(case, 'instance_eligibility_unavailable')
        assert devices.health_status(ctx) == _unknown(code)
        assert samples == [case]
        with engine.connect() as reg:
            assert reg.exec_driver_sql('SELECT count(*) FROM device_channel_observations').scalar_one() == 0
