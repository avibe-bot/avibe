"""The ordinary restart of an unused released home does not survey another process."""
import json
import os
import subprocess
import sys
from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from tests.fixtures.device_handoff_entry import prior_install
from tests.test_device_legacy_cut import released_home
from vibe import cli, device_cutover_handoff as handoff, restart_supervisor as supervisor, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('alarm', [False, True], ids=['empty', 'one-released-alarm'])
@pytest.mark.parametrize('prepare_candidate,stamp', [(False, '20261130_0104'), (True, '20261201_0106')], ids=['direct-3.2.10', 'parent'])
def test_restart_with_visible_unknown_only_waits_when_device_move_is_owed(tmp_path, monkeypatch, capsys, alarm, prepare_candidate, stamp):
    import main
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--one-alarm' if alarm else '--empty',
                  prepare_candidate=prepare_candidate)
    config = V2Config.default()
    config.save()
    main_path = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(stamp,)]
        assert db.execute('SELECT count(*) FROM system_schedule_operations').fetchone() == (int(alarm),)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    # A retired installation's service is still alive after its launch file was removed.
    tree = tmp_path / 'retiring-install'
    prior_install(tree)
    entry = tree / 'main.py'
    entry.write_text('import sys\nprint("pending", flush=True)\nsys.stdin.readline()\n')
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR', 'AVIBE_HOME') if k in os.environ}
    with subprocess.Popen([sys.executable, '-B', str(entry)], cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env) as child:
        try:
            assert child.stdout.readline().strip() == 'pending'
            entry.unlink()
            monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), child.pid])
            with pytest.raises(handoff.processes.CoverageUnknown) as unknown:
                handoff.processes.discover(retained=set(), recorded=set())
            assert unknown.value.blocker.pid == child.pid
            monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
            monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
            monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
            # Capture only the detached spawn; run its actual job entry below on these files.
            with monkeypatch.context() as spawn:
                spawn.setattr(supervisor, 'subprocess', SimpleNamespace(Popen=lambda *a, **kw: child, STDOUT=subprocess.STDOUT))
                scheduled = supervisor._schedule_restart_locked(delay_seconds=0, vibe_path=None, trigger='test',
                    scope='service', prepare_show_runtime=False, python_executable=sys.executable)
            assert scheduled['scope'] == ('all' if alarm else 'service')
            with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(stamp,)]
            calls = []
            monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', lambda *, stop_ui, **kw:
                                calls.append(('stop', stop_ui)) or (True, {}, 0, None, True, 0))
            def start(*, start_ui, **kw):
                calls.append(('start', start_ui))
                with main._shipping_preparation() as prepare:
                    prepare(config)
                assert prepare.device_staged_generation
                return supervisor.StartedRuntime(os.getpid(), None)
            monkeypatch.setattr(supervisor, '_start_runtime_processes', start)
            monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **kw: pid)
            monkeypatch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
            result = supervisor._run_restart_job(job_id=scheduled['job_id'], delay_seconds=0, vibe_path=None,
                                                 trigger='test', scope='service')
            assert (result, calls) == ((2, []) if alarm else (0, [('stop', False), ('start', False)]))
            assert handoff.cut_state() == ('predecessor' if alarm else 'paired')
            with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(stamp if alarm else '20261201_0107',)]
            assert handoff._status_path().exists() == alarm
            assert child.poll() is None
            monkeypatch.setattr(cli, '_render_status', lambda: runtime.render_status(detect_extra_processes=False))
            capsys.readouterr()
            assert cli.cmd_status() == 0
            status = json.loads(capsys.readouterr().out).get('device_upgrade')
            assert status['reason'] == 'coverage_unknown' if alarm else status is None
        finally:
            child.stdin.close()
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
def test_uncertain_registry_without_device_data_keeps_ordinary_stop(tmp_path, monkeypatch):
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty', prepare_candidate=False)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    path = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
        assert not handoff.restart_needs_handoff()
        for mutation, restore in [
            ("UPDATE alembic_version SET version_num='20990101_9999'", "UPDATE alembic_version SET version_num='20261130_0104'"),
            ("INSERT INTO alembic_version VALUES ('20261201_0105')", "DELETE FROM alembic_version WHERE version_num='20261201_0105'"),
            ('ALTER TABLE device_health_links RENAME TO saved_links', 'ALTER TABLE saved_links RENAME TO device_health_links'),
        ]:
            db.execute(mutation)
            db.commit()
            assert not handoff.restart_needs_handoff(), mutation
            db.execute(restore)
            db.commit()
        assert not handoff.restart_needs_handoff()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['released-empty-file', 'v3.2.7', 'dangling-main'])
def test_upgrade_job_stops_and_starts_without_a_device_census(tmp_path, monkeypatch, request, layout):
    import shutil
    from storage.compatibility import read_compatibility_epoch
    from tests.test_device_health_release_compat import ROOT, phone_env, source
    from vibe import device_start_messages, device_update_hold

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    main = paths.get_sqlite_state_path()
    private = main.parent / 'mobile/mobile.sqlite3'
    if layout == 'released-empty-file':
        seed = request.getfixturevalue('tagged_device_seed')('empty-file')
        shutil.copytree(seed, home, dirs_exist_ok=True)
        with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
            assert all(db.execute(f'SELECT count(*) FROM {t}').fetchone() == (0,) for t in ('devices', 'health_days'))
        before = private.read_bytes()
    elif layout == 'v3.2.7':
        tree = home / 'writer'
        tree.mkdir(parents=True)
        source(layout, tree, product_only=True)
        env = dict(phone_env(tmp_path), AVIBE_HOME=str(home), VIBE_REMOTE_HOME=str(home))
        subprocess.run([sys.executable, '-IB', str(ROOT / 'scripts/migration_release_health_fixture.py'),
                        str(tree), str(home), 'initialize'], cwd=home, env=env, timeout=90, check=True)
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261118_0091',)]
            assert read_compatibility_epoch(db) == 3
    else:
        main.parent.mkdir(parents=True, exist_ok=True)
        main.symlink_to('missing-registry')

    def unknown(**_):
        raise handoff.processes.CoverageUnknown()

    monkeypatch.setattr(handoff.processes, 'discover', unknown)
    calls = []
    monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', lambda *, stop_ui, **kw:
                        calls.append(('stop', stop_ui)) or (True, {}, 0, None, True, 0))
    monkeypatch.setattr(supervisor, '_start_runtime_processes', lambda *, start_ui, **kw:
                        calls.append(('start', start_ui)) or supervisor.StartedRuntime(os.getpid(), None))
    monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **kw: pid)
    monkeypatch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
    assert supervisor._run_restart_job(job_id='ordinary', delay_seconds=0, vibe_path=None,
                                       trigger='upgrade', scope='service') == 0
    assert calls == [('stop', False), ('start', False)]
    assert not handoff._status_path().exists()
    assert device_update_hold.update_hold() is None
    assert device_start_messages.format_handoff_message(handoff.local_status()) is None
    assert runtime.read_json(runtime.get_restart_status_path())['error'] is None
    if layout == 'released-empty-file':
        assert private.read_bytes() == before
    elif layout == 'dangling-main':
        assert main.is_symlink() and not main.exists()
