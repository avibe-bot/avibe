from __future__ import annotations

import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vibe import upgrade


pytestmark = pytest.mark.usefixtures("package_install_disk_capacity")


@pytest.mark.parametrize(('language', 'readme'), [('en', 'README.md'), ('zh', 'README_ZH.md')])

def test_desktop_download_url_matches_the_primary_windows_readme_link(language, readme):
    root = Path(__file__).resolve().parents[1]
    windows = (root / readme).read_text(encoding='utf-8').split('### Windows\n', 1)[1]
    download_line = windows.lstrip().splitlines()[0]
    assert upgrade.WINDOWS_DESKTOP_DOWNLOAD_URLS[language] == download_line.split('[avibe.bot](', 1)[1].split(')', 1)[0]


@pytest.mark.parametrize(('os_name', 'desktop', 'tool', 'uv', 'blocked'), [
    ('nt', False, False, 'uv.exe', True), ('nt', False, True, None, True),
    ('nt', False, True, 'uv.exe', False), ('nt', True, False, None, False),
    ('posix', False, False, None, False),
])
def test_self_update_admission(monkeypatch, os_name, desktop, tool, uv, blocked):
    monkeypatch.setattr('vibe.runtime.get_service_main_path', lambda: Path('service_main.py'))
    monkeypatch.delenv('VIBE_BUILD_METADATA_PATH', raising=False)
    monkeypatch.setattr(upgrade, 'os', SimpleNamespace(name=os_name))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: desktop)
    monkeypatch.setattr(upgrade, 'is_uv_tool_install', lambda exe: tool)
    monkeypatch.setattr(upgrade, 'find_uv_binary', lambda: uv)
    assert upgrade.windows_pip_self_update_blocked() is blocked


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_posix_pip_still_executes_the_same_install(monkeypatch, platform):
    monkeypatch.setattr(upgrade, 'os', SimpleNamespace(name='posix', environ=os.environ))
    monkeypatch.setattr(upgrade.sys, 'platform', platform)
    monkeypatch.setattr(upgrade, 'is_uv_tool_install', lambda exe: False)
    monkeypatch.setattr(upgrade, 'find_uv_binary', lambda **kw: None)
    monkeypatch.setattr(upgrade, 'installed_metadata_describes_running_code', lambda: True)
    assert upgrade.self_update_block() is None
    # Stop at the process-launch boundary; neither install anything nor fetch a wheel.
    env = {'PATH': '', 'TMPDIR': os.environ['TMPDIR']} if 'TMPDIR' in os.environ else {'PATH': ''}
    spec = 'test-input.whl'
    monkeypatch.setattr('vibe.release_dependencies.prepare_release', lambda s, d: (s, None))
    plan = upgrade.build_upgrade_plan(python_executable='/env/python', package_spec=spec, base_env=env)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    assert plan.method == 'pip' and upgrade.execute_upgrade_plan(plan, run=run).returncode == 0
    run.assert_called_once()
    assert run.call_args.args == (['/env/python', '-m', 'pip', 'install', '--upgrade', spec],)
    actual_env = run.call_args.kwargs['env']
    assert actual_env['PATH'] == env['PATH'] and actual_env['PIP_NO_CACHE_DIR'] == '1'
    assert not Path(actual_env['TMPDIR']).exists()


def test_cli_returns_two_before_install(monkeypatch, tmp_path, capsys):
    from vibe import cli
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: True)
    monkeypatch.setattr(upgrade, 'build_upgrade_plan', Mock(side_effect=AssertionError('unexpected plan')))
    from config.v2_config import V2Config
    monkeypatch.setattr(V2Config, 'load', lambda: SimpleNamespace(language='zh'))
    block = upgrade.self_update_block()
    assert block['code'] == 'windows_pip_install' and block['message'].endswith(upgrade.WINDOWS_DESKTOP_DOWNLOAD_URLS['zh'])
    english = upgrade.self_update_block(language='en')['message']
    assert english != block['message']
    assert cli.cmd_upgrade() == 2
    assert english in capsys.readouterr().out.splitlines()


def test_check_update_json_reports_english_block(monkeypatch, tmp_path, capsys):
    import json
    from config.v2_config import V2Config
    from vibe import cli

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(V2Config, 'load', lambda: SimpleNamespace(language='zh'))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: True)
    monkeypatch.setattr(cli, 'get_latest_version', lambda: dict(error=None, latest='9.9.9', has_update=True))
    assert cli.cmd_check_update(SimpleNamespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    block = upgrade.self_update_block(language='en')
    assert block['message'].endswith(upgrade.WINDOWS_DESKTOP_DOWNLOAD_URLS['en'])
    assert payload['self_update_block'] == block


@pytest.mark.parametrize(
    ('blocked', 'has_update', 'expected_tail'),
    [
        (
            True,
            True,
            [
                '\033[32mNew version available: 9.9.9\033[0m',
                '',
                'This Avibe was installed with pip, which cannot update itself on Windows. '
                'On Windows, use the Avibe desktop app: https://avibe.bot/#download',
            ],
        ),
        (
            False,
            True,
            [
                '\033[32mNew version available: 9.9.9\033[0m',
                '',
                "Run '\033[1mvibe upgrade\033[0m' to update.",
            ],
        ),
        (
            True,
            False,
            ['\033[32mYou are using the latest version.\033[0m'],
        ),
    ],
)
def test_check_update_text_output(monkeypatch, tmp_path, capsys, blocked, has_update, expected_tail):
    from config.v2_config import V2Config
    from vibe import cli

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(V2Config, 'load', lambda: SimpleNamespace(language='zh'))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: blocked)
    monkeypatch.setattr(
        cli,
        'get_latest_version',
        lambda: dict(error=None, latest='9.9.9' if has_update else cli.__version__, has_update=has_update),
    )
    assert cli.cmd_check_update(SimpleNamespace(json=False)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f'Current version: {cli.__version__}', 'Checking for updates...', *expected_tail]
    if blocked:
        assert not any('vibe upgrade' in line for line in lines)


def test_real_handlers_agree_on_refusal(monkeypatch, tmp_path):
    import json
    from unittest.mock import AsyncMock
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import api, ui_server
    from vibe.build_identity import BuildIdentity
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr('vibe.__version__', '3.2.12')
    monkeypatch.setattr(api, 'get_build_identity', lambda: BuildIdentity(kind='package'))
    monkeypatch.setattr(api, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: True)
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *a, **kw: dict(current='3.2.12', latest='3.2.13', has_update=True, error=None))
    monkeypatch.setattr(ui_server, 'device_listener_ready', AsyncMock(return_value=True))
    monkeypatch.setattr(api, 'build_upgrade_plan', Mock(side_effect=AssertionError('unexpected install')))
    client = ui_server.app.test_client()
    origin = 'http://127.0.0.1:5123'
    headers = csrf_headers(client, origin)
    snapshot = client.get('/api/version', base_url=origin)
    assert snapshot.status_code == 200
    from vibe.upgrade_interruptions import UpgradeInterruptions
    monkeypatch.setattr('vibe.upgrade_interruptions.count_upgrade_interruptions',
                        AsyncMock(return_value=UpgradeInterruptions(agents=1, watches=0, tasks=0)))
    response = client.post('/api/upgrade', json={'target_version':'3.2.13', 'confirm_interrupt':False}, headers=headers, base_url=origin)
    assert response.status_code == 200
    snapshot, refusal = snapshot.get_json(), response.get_json()
    assert refusal == api.do_upgrade(target_version='3.2.13')
    assert refusal['ok'] is refusal['restarting'] is False
    assert snapshot['self_update_block'] == {k:refusal[k] for k in ('code','message')}
    assert 'install' not in snapshot['host_actions'] and 'update_hold' not in snapshot
    fixture = Path(__file__).parent / 'fixtures/windows_pip_self_update.json'
    actual = {'snapshot':snapshot, 'refusal':refusal}
    assert actual == json.loads(fixture.read_text(encoding='utf-8'))
    from config.v2_config import V2Config
    # Supply a complete update preference in a first-run home as well.
    monkeypatch.setattr(V2Config, 'load', lambda: SimpleNamespace(language='zh', update=SimpleNamespace(auto_update=True, prereleases=False)))
    localized = client.get('/api/version', base_url=origin).get_json()['self_update_block']
    assert localized == upgrade.self_update_block(language='zh')
    assert localized['message'] != refusal['message']
    assert api.do_upgrade()['message'] == localized['message']
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: False)
    assert 'self_update_block' not in client.get('/api/version', base_url=origin).get_json()


@pytest.mark.parametrize('blocked', [True, False], ids=['windows-pip', 'other-unsupported-source'])
def test_idle_refusal_is_silent_only_for_this_reason(monkeypatch, tmp_path, blocked):
    import asyncio
    from unittest.mock import AsyncMock
    from config.v2_config import UpdateConfig
    from core import update_checker as mod
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    checker = mod.UpdateChecker(SimpleNamespace(config=SimpleNamespace(platform='slack')), UpdateConfig(
        notify_admins=True, auto_update=True, check_interval_minutes=1))
    monkeypatch.setattr(checker, '_reconcile_managed_dependencies', AsyncMock())
    monkeypatch.setattr(checker, '_reconcile_backend_auto_updates', AsyncMock())
    monkeypatch.setattr(mod, '_fetch_pypi_version_sync', lambda: dict(current='3.2.12', latest='3.2.13',
                        has_update=True, announced=True))
    monkeypatch.setattr(upgrade, 'os', SimpleNamespace(**{**vars(os), 'name': 'nt'}))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'is_uv_tool_install', lambda _: False)
    monkeypatch.delenv('VIBE_BUILD_METADATA_PATH', raising=False)
    entry = tmp_path / ('service_main.py' if blocked else 'main.py')
    monkeypatch.setattr('vibe.runtime.get_service_main_path', lambda: entry)
    if not blocked:
        assert checker._supports_unattended_self_update('3.2.12') == (False, f'service is running from source checkout at {entry}')
    monkeypatch.setattr(checker, '_notification_targets_waiting_for_transport', lambda *_: False)
    monkeypatch.setattr(checker, '_is_idle', lambda: True)
    send, install = AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(checker, '_send_update_notification', send)
    monkeypatch.setattr(checker, '_perform_update', install)
    asyncio.run(checker._do_check())
    install.assert_not_awaited()
    if blocked:
        send.assert_not_awaited()
        assert checker.state.notified_version is None
    else:
        send.assert_awaited_once_with('3.2.12', '3.2.13')
        assert checker.state.notified_version == '3.2.13'


@pytest.fixture
def windows_source(monkeypatch, tmp_path):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setenv('VIBE_BUILD_METADATA_PATH', str(tmp_path / 'source.json'))
    monkeypatch.setattr('vibe.runtime.get_service_main_path', lambda: tmp_path / 'main.py')
    monkeypatch.setattr(upgrade, 'os', SimpleNamespace(**{**vars(os), 'name': 'nt'}))
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)


@pytest.mark.parametrize(('entry', 'metadata', 'blocked'), [
    ('main.py', False, False), ('service_main.py', True, False), ('service_main.py', False, True),
])
def test_windows_entry_and_metadata(monkeypatch, tmp_path, entry, metadata, blocked):
    from vibe import api
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    if metadata:
        monkeypatch.setenv('VIBE_BUILD_METADATA_PATH', str(tmp_path / 'source.json'))
    else:
        monkeypatch.delenv('VIBE_BUILD_METADATA_PATH', raising=False)
    monkeypatch.setattr(upgrade, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(upgrade, 'is_uv_tool_install', lambda _: False)
    monkeypatch.setattr(upgrade, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(api, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr('vibe.runtime.get_service_main_path', lambda: tmp_path / entry)
    assert upgrade.windows_pip_self_update_blocked() is blocked
    if blocked:
        planner = Mock(side_effect=AssertionError('must not plan an install'))
        monkeypatch.setattr(api, 'build_upgrade_plan', planner)
        result = api.do_upgrade(target_version='9.9.9')
        assert result['code'] == 'windows_pip_install' and result['ok'] is False
        planner.assert_not_called()


def test_windows_plain_checkout_keeps_install_action_and_planner(windows_source, monkeypatch):
    from vibe import api
    monkeypatch.delenv('VIBE_BUILD_METADATA_PATH')
    monkeypatch.setattr(upgrade, 'is_uv_tool_install', lambda _: False)
    monkeypatch.setattr(api, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *a, **kw: dict(latest='9.9.9', has_update=True, error=None))
    snapshot = api.get_version_info()
    assert snapshot['build']['kind'] == 'package'
    assert 'install' in snapshot['host_actions'] and 'self_update_block' not in snapshot
    monkeypatch.setattr(api, 'exact_release_spec', lambda version: f'avibe-os=={version}')
    plan = Mock(side_effect=ValueError('planner boundary'))
    monkeypatch.setattr(api, 'build_upgrade_plan', plan)
    assert api.do_upgrade(target_version='9.9.9')['output'] == 'planner boundary'
    assert plan.call_args.kwargs['target_version'] == '9.9.9'


def test_do_upgrade_refuses_even_when_config_is_unreadable(monkeypatch, tmp_path):
    from vibe import api
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(api.V2Config, 'load', Mock(side_effect=PermissionError()))
    monkeypatch.setattr(api, 'is_desktop_managed_runtime', lambda: False)
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: True)
    result = api.do_upgrade()
    assert result['code'] == 'windows_pip_install' and result['ok'] is False
    assert result['message'] == upgrade.self_update_block(language='en')['message']


def test_windows_source_snapshot(windows_source):
    from vibe import api
    snapshot = api.get_version_info()
    assert snapshot['build']['kind'] == 'source'
    assert 'self_update_block' not in snapshot and 'install' not in snapshot['host_actions']


def test_windows_source_cli_keeps_update_lookup(windows_source, monkeypatch):
    from vibe import cli
    check = Mock(return_value={'error': None, 'has_update': False})
    monkeypatch.setattr(cli, 'get_latest_version', check)
    assert cli.cmd_upgrade() == 0
    check.assert_called_once_with()


@pytest.mark.parametrize('target', [None, '3.2.13'])
def test_windows_source_api_still_reaches_planner(windows_source, monkeypatch, target):
    from vibe import api
    plan = Mock(side_effect=ValueError('source planner boundary'))
    monkeypatch.setattr(api, 'build_upgrade_plan', plan)
    result = api.do_upgrade(target_version=target)
    assert result['output'] == 'source planner boundary'
    assert plan.call_args.kwargs['target_version'] is None


def test_existing_im_button_inherits_the_real_refusal(monkeypatch, tmp_path):
    import asyncio
    from unittest.mock import AsyncMock
    from config.v2_config import UpdateConfig
    from core.update_checker import UpdateChecker
    from vibe import api
    from vibe.i18n import t
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(upgrade, 'windows_pip_self_update_blocked', lambda: True)
    monkeypatch.setattr(api, 'is_desktop_managed_runtime', lambda: False)
    build = Mock(side_effect=AssertionError('must not plan an install'))
    monkeypatch.setattr(api, 'build_upgrade_plan', build)
    client = SimpleNamespace(edit_message=AsyncMock())
    checker = UpdateChecker(SimpleNamespace(config=SimpleNamespace(language='en'),
                            get_im_client_for_context=lambda _: client), UpdateConfig())
    ctx = SimpleNamespace(channel_id='c', message_id='m', platform='discord', platform_specific={})
    asyncio.run(checker.handle_update_button_click(ctx, target_version='3.2.13'))
    assert client.edit_message.await_args.kwargs['text'] == t('update.upgradeFailed', 'en')
    build.assert_not_called()
