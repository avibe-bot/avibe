"""Compatibility hint and consumer surfaces for quiet waiting vs generic waiting, unusable, ready, and no responder."""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from tests.fixtures.device_handoff_entry import earlier_page, owned_page
from tests.fixtures.device_serving_origin import serving_paired_origin, serving_prepared_origin
from tests.fixtures.device_test_helpers import measure_device_boundary
from tests.test_instance_address import LOCAL, predecessor_address  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, cli, cli_device_channel, device_cutover_handoff as handoff, internal_client, runtime, ui_server
from vibe import ui_device_channel_routes as routes
from vibe.device_quiet_home import quiet_unmoved_home, restart_hint

QUIET_SENTENCES = {
    'en': 'Restart Avibe once, then you can link a phone.',
    'zh': '重启一次 Avibe，就能连接手机了。',
}
WAITING_SENTENCES = {
    'en': 'Restart Avibe once and the phone features come back.',
    'zh': '重启一次 Avibe，手机相关的功能就会恢复。',
}
UNUSABLE_SENTENCES = {
    'en': "The device data on this Avibe can't be used. Clear it, then link your phone again.",
    'zh': '这个 Avibe 上的设备数据用不了了。清空后重新连接手机即可。',
}

QUIET_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True}
WAITING_HEALTH = {'device_storage': 'waiting'}
UNUSABLE_HEALTH = {'device_storage': 'unusable'}


def serve(monkeypatch, identity):
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda *a, **k: identity)

    async def _async_identity(*a, **k):
        return identity

    monkeypatch.setattr(internal_client, 'health_identity', _async_identity)


def quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase: str = 'empty-file'):
    home = tmp_path / 'instance'
    shutil.copytree(tagged_device_seed(phase), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    if phase == 'empty-file':
        V2Config.default().save()
    request.getfixturevalue('predecessor_address')
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    assert device_channel_release.SHIPS_V1
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(home.resolve())
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    return home, cfg


def vibe_device(line):
    outputs = []
    cli_device_channel.execute(cli.build_parser().parse_args(shlex.split(line)[1:]), outputs.append)
    (output,) = outputs
    return output


def status_json(monkeypatch, capsys) -> dict:
    monkeypatch.setattr(
        cli,
        '_render_status',
        lambda: json.dumps({
            **json.loads(runtime.render_status(detect_extra_processes=False)),
            **(
                {'device_storage': __import__('vibe.device_storage_state', fromlist=['current_state']).current_state().localized('en')}
                if device_channel_release.SHIPS_V1
                else {}
            ),
        }),
    )
    monkeypatch.setattr('vibe.upgrade.blocked_upgrade_for_cli', lambda _v: None)
    capsys.readouterr()
    assert cli.cmd_status() == 0
    return json.loads(capsys.readouterr().out)


def _spawn_earlier_page(stack: ExitStack, tmp_path: Path, home: Path):
    tree = tmp_path / 'prior-ui'
    earlier_page(tree)
    scratch_home = tmp_path / 'home'
    scratch_home.mkdir(exist_ok=True)
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env.update(HOME=str(scratch_home), AVIBE_HOME=str(home), PYTHONPATH=str(tree), PYTHONUNBUFFERED='1')
    page = stack.enter_context(
        owned_page(
            runtime.ui_server_argv(sys.executable, '127.0.0.1', 0),
            cwd=tree,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
    )
    assert page.stdout.readline().strip() == 'ready'
    return page


@pytest.mark.no_sqlite_template
def test_only_quiet_waiting_state_enables_compatibility_hint(tmp_path, monkeypatch, tagged_device_seed, request):
    quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)

    serve(monkeypatch, QUIET_HEALTH)
    assert quiet_unmoved_home() is True and restart_hint() == QUIET_SENTENCES

    # Disk files in runtime/ do not control the hint; only the service-reported quiet waiting state does.
    stale = paths.get_runtime_dir() / 'device-cutover-status.json'
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text('{}', encoding='utf-8')
    assert quiet_unmoved_home() is True and restart_hint() == QUIET_SENTENCES
    stale.unlink()

    for other in (WAITING_HEALTH, {}, UNUSABLE_HEALTH, None):
        serve(monkeypatch, other)
        assert quiet_unmoved_home() is False and restart_hint() is None

    # Switch-off suppresses the compatibility hint even if the service reports quiet waiting.
    serve(monkeypatch, QUIET_HEALTH)
    with monkeypatch.context() as off:
        off.setattr(device_channel_release, 'SHIPS_V1', False)
        assert quiet_unmoved_home() is False and restart_hint() is None


@pytest.mark.no_sqlite_template
def test_consumers_distinguish_quiet_waiting_generic_waiting_unusable_and_no_responder(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request
):
    from core.handlers import devices

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)
    # These consumers use the installed service's registry and its independently reported device state.
    from tests.fixtures.registry_positions import prepare_uninspected_main
    prepare_uninspected_main(cfg, paths.get_sqlite_state_path())
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})  # no release lookup
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL)

    def surfaces():
        listed = vibe_device('vibe device list')
        status = status_json(monkeypatch, capsys)
        version = local.get('/api/version', base_url=LOCAL).get_json()
        catalog_en = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': 'en'}).get_json()
        catalog_zh = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': 'zh'}).get_json()
        link = local.post(
            routes.REDEEM_PATH,
            base_url=LOCAL,
            json={},
            headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
        )
        return listed, status, version, catalog_en, catalog_zh, link

    serve(monkeypatch, QUIET_HEALTH)
    listed, status, version, catalog_en, catalog_zh, link = surfaces()
    assert listed['next'] == cli_device_channel.RESTART_TO_LINK_NEXT
    assert 'restart_to_link' not in listed and 'device_storage' not in listed
    assert status['device_storage'] == {'state': 'waiting', 'message': QUIET_SENTENCES['en']}
    assert version['device_channel'] == 0 and version['hint'] == QUIET_SENTENCES
    assert catalog_en['device_storage'] == {'state': 'waiting', 'next': QUIET_SENTENCES['en']}
    assert catalog_zh['device_storage'] == {'state': 'waiting', 'next': QUIET_SENTENCES['zh']}
    assert 'device_channel_restart' not in catalog_en
    assert link.status_code == 503 and link.get_json() == {
        'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': QUIET_SENTENCES,
    }

    for identity, expected_state, expected_sentences, expected_cli_next in (
        (WAITING_HEALTH, 'waiting', WAITING_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT),
        (UNUSABLE_HEALTH, 'unusable', UNUSABLE_SENTENCES, cli_device_channel.DEVICE_STORAGE_UNUSABLE_NEXT),
        (None, 'waiting', WAITING_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT),
    ):
        serve(monkeypatch, identity)
        listed, status, version, catalog_en, catalog_zh, link = surfaces()
        assert listed['next'] == expected_cli_next
        assert 'restart_to_link' not in listed and 'device_storage' not in listed
        assert status['device_storage'] == {'state': expected_state, 'message': expected_sentences['en']}
        assert version['device_channel'] == 0 and 'hint' not in version
        assert catalog_en['device_storage'] == {'state': expected_state, 'next': expected_sentences['en']}
        assert catalog_zh['device_storage'] == {'state': expected_state, 'next': expected_sentences['zh']}
        assert 'device_channel_restart' not in catalog_en
        assert link.status_code == 503 and link.get_json() == {
            'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0,
        }

    # Switch-off keeps the pre-switch response shape with no device_channel, hint, or device_storage fields.
    from vibe import permissions

    def _offline_permissions(*_args, **_kwargs):
        raise permissions.PermissionsUnavailableError('offline')

    serve(monkeypatch, QUIET_HEALTH)
    with monkeypatch.context() as off:
        off.setattr(device_channel_release, 'SHIPS_V1', False)
        off.setattr(permissions, 'get_current_permissions', _offline_permissions)
        status = status_json(monkeypatch, capsys)
        version = local.get('/api/version', base_url=LOCAL).get_json()
        catalog = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': 'en'}).get_json()
        link = local.post(
            routes.REDEEM_PATH,
            base_url=LOCAL,
            json={},
            headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
        )
        assert 'device_storage' not in status
        assert version == {'current': '3.2.11'}
        assert 'device_storage' not in catalog and 'device_clear_action' not in catalog
        assert 'device_channel_restart' not in catalog
        assert link.status_code == 503 and link.get_json() == {
            'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0,
        }


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('phase', ['empty-file', 'pair'])
def test_real_waiting_home_distinguishes_quiet_empty_file_from_populated_phone(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request, phase
):
    import main
    from core.handlers import devices

    home, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase=phase)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    private = paths.get_mobile_sqlite_path()
    assert private.is_file()
    before_bytes = private.read_bytes()

    with ExitStack() as stack:
        page = _spawn_earlier_page(stack, tmp_path, home)
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), page.pid])
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        with measure_device_boundary(label=f'quiet_home[{phase}]') as timing:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        runtime.mark_service_instance_started()
        timing.assert_within_budget(context=f'quiet_home[{phase}]')
        assert runtime.service_instance_started(os.getpid())
        assert private.read_bytes() == before_bytes

        is_quiet = phase == 'empty-file'
        expected = QUIET_SENTENCES if is_quiet else WAITING_SENTENCES
        assert prepare.device_storage.state == 'waiting'
        assert prepare.device_storage.quiet is is_quiet

        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        assert quiet_unmoved_home() is is_quiet
        assert restart_hint() == (QUIET_SENTENCES if is_quiet else None)

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 0
            if is_quiet:
                assert version['hint'] == QUIET_SENTENCES
            else:
                assert 'hint' not in version

            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {'state': 'waiting', 'next': expected[lang]}
                assert 'device_channel_restart' not in catalog

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            expected_link = {'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
            if is_quiet:
                expected_link['hint'] = QUIET_SENTENCES
            assert link.status_code == 503 and link.json() == expected_link

        listed = vibe_device('vibe device list')
        assert listed['next'] == (
            cli_device_channel.RESTART_TO_LINK_NEXT if is_quiet else cli_device_channel.DEVICE_STORAGE_WAITING_NEXT
        )
        status = status_json(monkeypatch, capsys)
        assert status['device_storage'] == {'state': 'waiting', 'message': expected['en']}


@pytest.mark.no_sqlite_template
def test_a_moved_home_does_not_say_it(tmp_path, monkeypatch, capsys, tagged_device_seed, request):
    from core.handlers import devices

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase='empty-file')
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)

    with serving_paired_origin(monkeypatch, cfg) as (origin, controller):
        assert controller.device_storage.state == 'ready' and not controller.device_storage.quiet
        assert controller.device_staged_generation
        assert quiet_unmoved_home() is False and restart_hint() is None

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 1 and 'hint' not in version
            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {'state': 'ready'}
                assert 'device_channel_restart' not in catalog

        listed = vibe_device('vibe device list')
        assert listed['next'] == cli_device_channel.NO_PHONE_NEXT
        assert 'restart_to_link' not in listed and 'device_storage' not in listed

        status = status_json(monkeypatch, capsys)
        assert 'device_storage' not in status
