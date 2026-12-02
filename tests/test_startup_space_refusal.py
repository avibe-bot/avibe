"""One refused SQLite admission crosses the service, launcher and status boundaries."""
import json
import os
from types import SimpleNamespace

import pytest

import main
from config import paths
from core import device_channel_release, managed_skills, process_diagnostics
from storage.migration_space import Capacity, SpacePlan
from tests.ui_server_test_helpers import csrf_headers
from vibe import cli, restart_supervisor as supervisor, runtime
from vibe.ui_server import app


@pytest.mark.parametrize('free,temp_free,path,deficit', [
    (21_270_000_000, 9_010_000_000, '/var/tmp', 55_030_000_000),
    (9_010_000_000, 21_270_000_000, '/home/data', 55_030_000_000),
])
def test_two_deficient_pools_pair_the_largest_shortfall_and_its_path(free, temp_free, path, deficit):
    from storage.migration_space import InsufficientMigrationSpaceError

    plan = SpacePlan(0, 0, 0, 0, 64_040_000_000, None, (
        Capacity(('/home/data', '/home/data/backups'), free), Capacity(('/var/tmp',), temp_free)))
    with pytest.raises(InsufficientMigrationSpaceError) as error:
        plan.require()
    assert error.value.startup_refusal == {'kind': 'insufficient_disk_space', 'path': path,
                                          'need_bytes': deficit, 'nothing_changed': True}


@pytest.mark.parametrize('recovered', [True, False])
def test_refused_start_and_retry(monkeypatch, tmp_path, capsys, recovered):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    paths.ensure_data_dirs()
    config = SimpleNamespace(platform='avibe', runtime=SimpleNamespace(default_cwd=str(tmp_path), log_level='INFO'))
    plan = SpacePlan(0, 0, 0, 0, 3_000_000_000, None, (
        Capacity(('/temp',), 2_000_000_000), Capacity(('/database', '/backups'), 899_999_999)))
    expected = {'kind': 'insufficient_disk_space', 'need_bytes': 2_100_000_001,
                'path': '/database', 'nothing_changed': not recovered}
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    for name in ('observe_service_startup', 'raise_open_file_limit', 'setup_logging', 'shutdown_service_logging',
                 'acquire_service_instance_lock', 'release_service_instance_lock', 'start_macos_session_diagnostics'):
        monkeypatch.setattr(main, name, lambda *args: None)
    monkeypatch.setattr(managed_skills, 'prepare_builtin_skills', lambda: None)
    monkeypatch.setattr(process_diagnostics, 'log_process_snapshot', lambda *_: None)
    monkeypatch.setattr(main, 'load_config', lambda: config)
    monkeypatch.setattr(main, 'prepare_sqlite_state', lambda _: plan.require(recovered=recovered))
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'test')
    monkeypatch.setattr(supervisor, '_wait_for_service_lock_release', lambda: True)
    monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', lambda **_: (True, {}, 0, None, True, 0))
    from vibe import __version__, upgrade
    runtime.write_json(upgrade._restart_handoff_path(), {'target': __version__, 'job_id': 'job',
                                                        'started_at': '2026-11-01T00:00:00Z'})
    monkeypatch.setattr(runtime, 'pid_alive', lambda _: False)
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
    monkeypatch.setattr(runtime, 'resolve_service_state', lambda **_: runtime.ServiceState('stopped', '', None, None, []))

    def start(**_):
        with pytest.raises(SystemExit) as refused:
            main.main()
        assert refused.value.code == 1
        return supervisor.StartedRuntime(os.getpid(), None)

    monkeypatch.setattr(supervisor, '_start_runtime_processes', start)
    assert supervisor._run_restart_job(job_id='job', delay_seconds=0, vibe_path='/vibe', trigger='upgrade',
                                       scope='service') == 3
    job = cli._wait_for_upgrade_restart('job', timeout=0)
    assert job['ok'] is False
    assert job['startup_refusal'] == job['upgrade_result']['startup_refusal'] == expected
    assert cli._wait_for_upgrade_restart('different-job', timeout=0) is None
    text = job['error']
    assert 'Free at least 2.2 GB on the disk that holds /database' in text
    assert ('nothing was changed' in text) is (not recovered)

    assert cli.cmd_status() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['upgrade_result']['startup_refusal'] == expected
    assert upgrade.install_snapshot(__version__)[1]['startup_refusal'] == expected
    client = app.test_client()
    web = client.get('/status').get_json()
    control = client.post('/api/control', json={'action': 'status'}, headers=csrf_headers(client)).get_json()['status']
    zh = client.get('/status', headers={'Accept-Language': 'zh-CN'}).get_json()
    assert '2.2 GB' in zh['detail'] and '/database' in zh['detail']
    assert 'Avibe 没有启动' in zh['detail'] and ('数据没有改动' in zh['detail']) is (not recovered)
    assert zh['startup_refusal'] == expected
    for status in [payload, web, control]:
        assert status['startup_refusal'] == expected
        assert status['detail'] == text

    monkeypatch.setattr(runtime, 'ensure_config', lambda: None)
    def refuse_again():
        start()
        raise RuntimeError('child did not acquire lock')
    monkeypatch.setattr(runtime, 'start_service', refuse_again)
    response = client.post('/api/control', json={'action': 'start'},
                           headers={**csrf_headers(client), 'Accept-Language': 'zh-CN'})
    assert response.status_code == 409
    assert response.get_json()['error'] == response.get_json()['status']['detail'] == zh['detail']
    assert response.get_json()['status']['startup_refusal'] == expected

    # A new Desktop asks for details; older shells get their exact v1 fallback.
    config.ui = SimpleNamespace(setup_host='127.0.0.1', setup_port=5123, open_browser=False)
    config.has_configured_platform_credentials = lambda: True
    monkeypatch.setattr(cli, '_ensure_config', lambda: config)
    monkeypatch.setattr(cli, '_handover_superseded_desktop_runtime', lambda **_: 0)
    monkeypatch.setattr(runtime, 'roll_back_start', lambda *_: None)
    def start_and_refuse(*, start_info, **_):
        start_info.capture(os.getpid(), reused=False)
        refuse_again()

    monkeypatch.setattr(runtime, 'start_service', start_and_refuse)
    assert cli.cmd_start(open_browser=False) == 1
    assert capsys.readouterr().err.strip() == text  # no receipt, generic exception or traceback
    for version in (2, 3):
        assert cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_receipt_version=version) == 1
        frame = json.loads(capsys.readouterr().out.split('@avibe-desktop-start:')[1])
        base = {'origin': 'http://127.0.0.1:5123', 'outcome': 'failed'}
        if version == 2:
            assert frame == {**base, 'schema_version': 1, 'reason': 'runtime_not_ready'}
        else:
            assert frame == {**base, 'schema_version': 3, 'reason': expected['kind'],
                             **{k: v for k, v in expected.items() if k != 'kind'}}

    # A healthy service must not inherit a prior refusal in its current status,
    # even before its startup cleanup. The restart job remains historical.
    monkeypatch.setattr(runtime, 'resolve_service_state', lambda **_: runtime.ServiceState('running', 'ok', 1, 1, []))
    monkeypatch.setattr('vibe.upgrade.process_generation', lambda _: None)
    monkeypatch.setattr('core.show_git.show_git_checkpointing_active', lambda: True)
    healthy = runtime.render_status()
    runtime.clear_service_start_failure()
    assert runtime.render_status() == healthy
    assert 'startup_refusal' not in json.loads(healthy)


def test_db_request_refusal_logs_once_until_changed_or_recovered(tmp_path, monkeypatch, caplog, sqlite_db_factory):
    from core.services.settings import default_config
    from storage import db, migrations
    from storage.migration_space import InsufficientMigrationSpaceError

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    paths.ensure_data_dirs()
    default_config().save()
    database = sqlite_db_factory(paths.get_sqlite_state_path())
    client = app.test_client()
    healthy_status = client.get('/status').content
    healthy = client.get('/api/projects')
    assert healthy.status_code == 200
    original = migrations.require_upgrade_space
    required = 0

    def admission(path, decision):
        if required:
            SpacePlan(0, 0, 0, 0, required, None, (Capacity(('/database',), 0),)).require()
        return original(path, decision)

    monkeypatch.setattr(migrations, 'require_upgrade_space', admission)
    for required in (200_000_000, 300_000_000, 0, 300_000_000, 0):
        db.dispose_cached_sqlite_engines(database)
        caplog.clear()
        if not required:
            runtime.clear_service_start_failure()
            response = client.get('/api/projects')
            assert (response.status_code, response.content) == (200, healthy.content)
            assert client.get('/status').content == healthy_status
            continue
        with pytest.raises(InsufficientMigrationSpaceError) as error:
            admission(database, None)
        refusal = error.value.startup_refusal
        runtime.record_service_start_failure(refusal['kind'], startup_refusal=refusal)
        for route in ('/api/projects', '/status', '/api/projects/missing', '/api/projects'):
            response = client.get(route)
            if route == '/status':
                assert response.status_code == 200 and response.get_json()['startup_refusal'] == refusal
            else:
                assert response.status_code == 500 and response.get_json() == {'error': str(error.value)}
        records = [r for r in caplog.records if r.name == 'vibe.ui_server' and r.levelno >= 30]
        assert [r.getMessage() for r in records] == [runtime.space_refusal_detail(refusal)]
        assert records[0].exc_info is None
