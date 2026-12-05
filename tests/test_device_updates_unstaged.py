"""Each backend update entry keeps its ordinary offer and install edge on an unstaged home."""
import asyncio
from contextlib import ExitStack
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from config import paths
from config.v2_config import UpdateConfig, V2Config
from core import device_channel_release
from core.update_checker import UpdateChecker
from storage.importer import repair_sqlite_state
from storage.lock import MigrationFileLock
from tests.fixtures.device_serving_origin import serving_prepared_origin
from vibe import api, cli, device_cutover_processes, runtime, ui_server, upgrade

TARGET = '99.0.0'
OFFER = dict(current='3.2.10', latest=TARGET, has_update=True, error=None, announced=True)


@pytest.fixture(params=['waiting', 'unusable'])
def unstaged(request, monkeypatch, tmp_path, released_device_data):
    import main
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as released:
        released.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(include_counts=False)
    released_device_data()
    private = paths.get_mobile_sqlite_path()
    assert private.resolve().is_relative_to(tmp_path.resolve())
    with ExitStack() as stack:
        if request.param == 'waiting':
            stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
        else:
            private.write_bytes(b'not a Health store')
        before = private.read_bytes()
        stack.callback(runtime.release_service_instance_lock)
        with main._shipping_preparation() as prepare:
            prepare(cfg)
        assert prepare.device_storage.state == request.param
        runtime.mark_service_instance_started()
        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        browser = stack.enter_context(httpx.Client(base_url=origin, trust_env=False))
        browser.headers.update({'Origin': origin, 'X-Vibe-CSRF-Token': browser.get('/api/csrf-token').json()['csrf_token']})
        assert browser.get('/api/devices').json()['device_storage']['state'] == request.param
        yield browser
        assert private.read_bytes() == before


@pytest.fixture
def offer(monkeypatch):
    monkeypatch.setattr(api, 'get_build_identity', lambda: SimpleNamespace(kind='package', as_dict=lambda: {'kind': 'package'}))
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *a, **kw: OFFER.copy())
    monkeypatch.setattr(cli, 'get_latest_version', lambda: OFFER.copy())
    for module in (api, upgrade):
        monkeypatch.setattr(module, 'is_desktop_managed_runtime', lambda: False)
        monkeypatch.setattr(module, 'self_update_block', lambda **kw: None)
    monkeypatch.setattr(api, 'exact_release_spec', lambda target: 'avibe-os==' + target)


@pytest.fixture
def installer(offer, monkeypatch):
    # No subprocess or activation: the fake installer records the actual selected plan,
    # then returns a failed installation so no code path can schedule a restart.
    installer = Mock(return_value=SimpleNamespace(returncode=1, stdout='', stderr='fixture installer stopped'))
    for module in (api, upgrade):
        monkeypatch.setattr(module, 'build_upgrade_plan', lambda **kw: upgrade.UpgradePlan([kw['target_version']], {}, 'pip'))
        monkeypatch.setattr(module, 'execute_upgrade_plan', installer)
    monkeypatch.setattr(cli, 'cache_running_vibe_path', lambda: '/fixture/vibe')
    monkeypatch.setattr(api, 'get_running_vibe_path', lambda: '/fixture/vibe')
    return installer


@pytest.mark.no_sqlite_template
def test_command(unstaged, installer, capsys):
    cli.cmd_upgrade()
    assert f'New version available: {TARGET}' in capsys.readouterr().out
    assert installer.call_args.args[0].command == [TARGET]


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('surface', ['page', 'version-panel'])
def test_standalone_http(unstaged, installer, surface):
    snapshot = (unstaged.get('/api/version').json() if surface == 'page' else
                unstaged.post('/api/update/check', json={}).json()['snapshot'])
    assert snapshot['has_update'] and snapshot['latest'] == TARGET and 'install' in snapshot['host_actions']
    assert 'update_hold' not in snapshot
    response = unstaged.post('/api/upgrade', json={'target_version': snapshot['latest'], 'confirm_interrupt': True})
    assert response.status_code == 200
    assert installer.call_args.args[0].command == [TARGET]


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('surface', ['desktop-idle', 'desktop-manual'])
def test_desktop_contract(unstaged, monkeypatch, offer, surface):
    for module in (api, upgrade):
        monkeypatch.setattr(module, 'is_desktop_managed_runtime', lambda: True)
    monkeypatch.setattr(api, 'desktop_update_snapshot', lambda _: {**OFFER, 'host_actions': ['install']})
    from vibe import desktop_update_request as mailbox
    monkeypatch.setattr('vibe.internal_client.desktop_update_idle', AsyncMock(return_value={'idle_seconds': 3600}))
    monkeypatch.setattr('vibe.upgrade_interruptions.count_upgrade_interruptions', AsyncMock(return_value=SimpleNamespace(requires_confirmation=False)))
    async def acknowledge(request_id):
        request = mailbox.read_desktop_update_request()
        assert request['request_id'] == request_id and request['target'] == TARGET
        return {'host_actions': ['install']}, {'phase': 'accepted', 'request_id': request_id}
    monkeypatch.setattr(ui_server, '_wait_for_desktop_update_ack', acknowledge)
    snapshot = unstaged.get('/api/version').json()
    assert snapshot['managed_by'] == 'desktop' and snapshot['has_update'] and 'update_hold' not in snapshot
    if surface == 'desktop-idle':
        # The native idle installer consumes this answer; it has no backend install call.
        response = unstaged.get('/api/desktop/update/idle')
        assert response.status_code == 200 and response.json() == {'idle_seconds': 3600}
    else:
        response = unstaged.post('/api/desktop/update/request', json={'target_version': snapshot['latest']})
        assert response.status_code == 200 and response.json()['delivery'] == 'install', response.text


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('surface', ['idle-auto', 'chat'])
def test_controller_installs(unstaged, monkeypatch, surface):
    im = SimpleNamespace(edit_message=AsyncMock())
    controller = SimpleNamespace(config=SimpleNamespace(language='en', platform='discord'), get_im_client_for_context=lambda ctx: im)
    checker = UpdateChecker(controller, UpdateConfig(auto_update=True, notify_admins=True))
    checker._perform_update = AsyncMock(return_value={'ok': True, 'restarting': True})
    monkeypatch.setattr(checker, '_reload_config', lambda: None)
    monkeypatch.setattr(checker, '_reconcile_managed_dependencies', AsyncMock())
    monkeypatch.setattr(checker, '_reconcile_backend_auto_updates', AsyncMock())
    monkeypatch.setattr(checker, '_supports_unattended_self_update', lambda current: (True, None))
    monkeypatch.setattr(checker, '_notification_targets_waiting_for_transport', lambda *args: False)
    monkeypatch.setattr(checker, '_within_notification_grace_period', lambda version: False)
    monkeypatch.setattr(checker, '_is_idle', lambda: surface == 'idle-auto')
    checker._send_update_notification = AsyncMock(return_value=True)
    monkeypatch.setattr('core.update_checker._fetch_pypi_version_sync', lambda **kw: OFFER.copy())
    asyncio.run(checker._do_check())
    checker._send_update_notification.assert_awaited_once_with(OFFER['current'], TARGET)
    if surface == 'chat':
        checker._perform_update.assert_not_awaited()
        ctx = SimpleNamespace(channel_id='c', message_id='m', platform='discord', platform_specific={})
        asyncio.run(checker.handle_update_button_click(ctx, TARGET))
    assert checker._perform_update.await_args.args == (TARGET,)
