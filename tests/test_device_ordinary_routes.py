"""Ordinary settings and activity remain usable while the private side is closed."""
from contextlib import ExitStack
import os

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from storage.lock import MigrationFileLock
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.test_device_legacy_cut import released_home
from tests.test_instance_address import OLD, predecessor_address  # noqa: F401
from vibe import api, device_cutover_processes, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('state', ['ready', 'waiting', 'unusable'])
def test_ordinary_routes_do_not_depend_on_private_storage(tmp_path, monkeypatch, request, state):
    import main
    if state == 'ready':
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
    else:
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair')
    request.getfixturevalue('predecessor_address')
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *args, **kwargs: {'latest': None, 'has_update': False})
    private = paths.get_mobile_sqlite_path()
    assert private.resolve().is_relative_to(tmp_path.resolve())
    with ExitStack() as stack:
        if state == 'unusable':
            private.write_bytes(b'invalid private store')
        if state == 'waiting':
            stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
        before = private.read_bytes() if private.exists() else None
        stack.callback(runtime.release_service_instance_lock)
        with main._shipping_preparation() as prepare:
            prepare(cfg)
        assert prepare.device_storage.state == state
        runtime.mark_service_instance_started()
        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        client = stack.enter_context(httpx.Client(base_url=origin, trust_env=False))
        for route in ('version', 'session', 'settings', 'instance-address', 'devices/activity'):
            reply = client.get('/api/' + route)
            assert reply.status_code == 200, (route, reply.text)
            assert 'error' not in reply.json()
        token = client.get('/api/csrf-token').json()['csrf_token']
        preview = client.post('/api/instance-address/preview', json={'prefix': 'new'},
                              headers={'Origin': origin, 'X-Vibe-CSRF-Token': token})
        assert preview.status_code == 200 and preview.json()['confirmation_id'], preview.text
        if state != 'ready':
            assert private.read_bytes() == before
