"""Ordinary restarts and launches stay service-first without device census refusals or page waits."""
import json
import os
import subprocess
import sys
import time
from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_empty_move
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.registry_positions import installed_head
from tests.fixtures.device_handoff_entry import prior_install
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.fixtures.device_test_helpers import (
    CHILD_READY_TIMEOUT_SECONDS,
    measure_device_boundary,
    owned_process_group,
    reap_child,
    start_until_ready,
)
from tests.test_device_legacy_cut import released_home
from vibe import cli, device_cutover_handoff as handoff, restart_supervisor as supervisor, runtime

pytestmark = pytest.mark.reap_processes


@pytest.mark.no_sqlite_template
def test_restart_reaches_ready_when_an_old_worker_becomes_unidentifiable_after_stop(tmp_path, monkeypatch, released_device_data):
    """Stopping must commit the job to starting a replacement, not to another device census."""
    import main
    import time
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    released_device_data(kind='alarm')
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())
    tree = tmp_path / 'old-worker'
    prior_install(tree)
    entry = tree / 'main.py'
    entry.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n')
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR', 'AVIBE_HOME') if k in os.environ}
    with owned_process_group([sys.executable, '-B', str(entry)], cwd=tree, env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as worker:
        try:
            assert worker.stdout.readline().strip() == 'ready'
            monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), worker.pid])
            birth = runtime.process_start_token(worker.pid)
            assert birth
            gen = handoff.processes.Generation(worker.pid, birth, 'service')
            # The released service has a known, retiring worker. Its birth can
            # no longer be read after the stop. No host process is signalled.
            monkeypatch.setattr(handoff, 'stopped_generations', lambda: {gen}, raising=False)
            monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
            monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
            monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
            events = []
            def stop(**_):
                events.append('stop')
                original = runtime.process_start_token
                monkeypatch.setattr(runtime, 'process_start_token', lambda pid: None if pid == worker.pid else original(pid))
                entry.unlink()
                return True, {}, 0, None, True, 0
            def start(**_):
                events.append('start')
                with measure_device_boundary(label='guarded_restart:after-stop') as timing:
                    with main._shipping_preparation() as prepare:
                        prepare(config)
                timing.assert_within_budget(context='guarded_restart:after-stop')
                assert prepare.device_storage.state == 'waiting'
                assert not getattr(prepare, 'device_staged_generation', None)
                runtime.mark_service_instance_started()
                return supervisor.StartedRuntime(os.getpid(), None)
            monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', stop)
            monkeypatch.setattr(supervisor, '_start_runtime_processes', start)
            result = supervisor._run_restart_job(job_id='after-stop', delay_seconds=0, vibe_path=None,
                                                 trigger='cli', scope='service')
            assert (events, result) == (['stop', 'start'], 0)
            assert runtime.service_instance_started(os.getpid())
            with closing(SQLiteSessionsService(registry)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT operation_id FROM device_sealed_system_schedule_operations').fetchall() == [('guarded-alarm',)]
            assert worker.poll() is None
        finally:
            reap_child(worker)
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('alarm', [False, True], ids=['empty', 'one-released-alarm'])
@pytest.mark.parametrize('prepare_candidate,stamp', [(False, '20261130_0104'), (True, '20261201_0106')], ids=['direct-3.2.10', 'parent'])
def test_restart_with_visible_unknown_keeps_service_scope_and_reaches_ready(tmp_path, monkeypatch, capsys, alarm, prepare_candidate, stamp):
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
    with owned_process_group([sys.executable, '-B', str(entry)], cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env) as child:
        try:
            assert child.stdout.readline().strip() == 'pending'
            entry.unlink()
            monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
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
            assert scheduled['scope'] == 'service'
            with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(stamp,)]
            calls = []
            prepared = []
            monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', lambda *, stop_ui, **kw:
                                calls.append(('stop', stop_ui)) or (True, {}, 0, None, True, 0))
            def start(*, start_ui, **kw):
                calls.append(('start', start_ui))
                with measure_device_boundary(label=f'guarded_restart:unknown-alarm-{alarm}') as timing:
                    with main._shipping_preparation() as prepare:
                        prepare(config)
                timing.assert_within_budget(context=f'guarded_restart:unknown-alarm-{alarm}')
                assert prepare.device_storage.state == 'waiting'
                assert prepare.device_storage.quiet is (not alarm)
                assert not getattr(prepare, 'device_staged_generation', None)
                runtime.mark_service_instance_started()
                prepared.append(prepare)
                return supervisor.StartedRuntime(os.getpid(), None)
            monkeypatch.setattr(supervisor, '_start_runtime_processes', start)
            monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **kw: pid)
            monkeypatch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
            result = supervisor._run_restart_job(job_id=scheduled['job_id'], delay_seconds=0, vibe_path=None,
                                                 trigger='test', scope='service')
            assert (result, calls) == (0, [('stop', False), ('start', False)])
            assert runtime.service_instance_started(os.getpid())
            with closing(SQLiteSessionsService(main_path)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
                receipt = json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
                assert receipt['phase'] == 'uninspected'
                assert db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.unusable.v1'").fetchone() is None
                assert db.execute('SELECT count(*) FROM device_sealed_system_schedule_operations').fetchone() == (int(alarm),)
            assert child.poll() is None
            real_render_status = runtime.render_status
            monkeypatch.setattr(runtime, 'render_status', lambda **kw: real_render_status(detect_extra_processes=False))
            with serving_prepared_origin(monkeypatch, prepared[0]):
                capsys.readouterr()
                assert cli.cmd_status() == 0
                status = json.loads(capsys.readouterr().out)
                assert 'device_upgrade' not in status
                expected_msg = (
                    'Restart Avibe once and the phone features come back.'
                    if alarm else 'Restart Avibe once, then you can link a phone.'
                )
                assert status['device_storage'] == {'state': 'waiting', 'message': expected_msg}
        finally:
            reap_child(child)
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
def test_seeded_service_start_with_unknown_process_keeps_released_health(tmp_path, monkeypatch, tagged_device_seed):
    import shutil
    import main

    home = tmp_path / 'instance'
    shutil.copytree(tagged_device_seed('pair'), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile/mobile.sqlite3'
    def stamp():
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
    def health_files():
        return {p.name: p.read_bytes() for p in private.parent.glob(private.name + '*')}
    assert stamp() == '20261130_0104' and private.is_file() and device_empty_move.has_device_data(registry)
    before = health_files()
    tree = tmp_path / 'retiring-install'
    entry = prior_install(tree) / 'service_main.py'
    entry.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n')
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR', 'AVIBE_HOME') if k in os.environ}
    with owned_process_group([sys.executable, '-B', str(entry)], cwd=tree, env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'ready'
            entry.unlink()
            # Isolate process enumeration only. Both classifications inspect the live child.
            monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            with pytest.raises(handoff.processes.CoverageUnknown) as unknown:
                handoff.processes.discover(retained=set(), recorded=set())
            assert (unknown.value.blocker.pid, unknown.value.blocker.reason) == (child.pid, 'entry_unresolved')
            with measure_device_boundary(label='guarded_restart:direct-unresolved') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(V2Config.load())
            timing.assert_within_budget(context='guarded_restart:direct-unresolved')
            assert prepare.device_storage.state == 'waiting' and prepare.device_storage.quiet is False
            assert not getattr(prepare, 'device_staged_generation', None)
            runtime.mark_service_instance_started()
            assert runtime.service_instance_started(os.getpid())
            with closing(SQLiteSessionsService(registry)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            assert stamp() == installed_head()
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                receipt = json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
                assert receipt['phase'] == 'uninspected'
                assert db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.unusable.v1'").fetchone() is None
            assert health_files() == before and child.poll() is None
        finally:
            reap_child(child)
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['released-empty-file', 'v3.2.7', 'dangling-main'])
def test_upgrade_job_stops_and_starts_without_a_device_census(tmp_path, monkeypatch, request, layout):
    import shutil
    from storage.compatibility import read_compatibility_epoch
    from tests.test_device_health_release_compat import ROOT, phone_env, source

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
    assert runtime.read_json(runtime.get_restart_status_path())['error'] is None
    if layout == 'released-empty-file':
        assert private.read_bytes() == before
    elif layout == 'dangling-main':
        assert main.is_symlink() and not main.exists()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('entry', ['start', 'desktop-start', 'desktop-handover', 'restart', 'upgrade', 'upgrade-then-retry'])
def test_empty_health_file_launch_starts_ui_without_waiting_for_service(tmp_path, monkeypatch, tagged_device_seed, entry):
    """Exercise launch decisions, service preparation, and the HTTP answer on the same home."""
    from contextlib import ExitStack
    import shutil
    import httpx
    import main as service
    from vibe import api

    home = tmp_path / 'instance'
    seed = tagged_device_seed('empty-file')
    shutil.copytree(seed, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    def stamp():
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute('SELECT version_num FROM alembic_version').fetchall()
    def cut_phase():
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            return json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])['phase']
    assert stamp() == [('20261130_0104',)]
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *a, **kw: {'latest': None, 'has_update': False})
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)

    with ExitStack() as resources:
        old = None
        if entry not in ('start', 'desktop-start', 'desktop-handover'):
            # Run the tagged service entry, including its real lock, DB preparation,
            # signal handler and release. No external workers, OS integrations or IM.
            tree = tmp_path / 'old-service'
            prior_install(tree)
            actor = tree / 'main.py'
            actor.write_text('''import sys, types, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import main
from core import managed_skills
assert Path(main.__file__).resolve() == Path(sys.argv[1]) / 'main.py'
main.start_macos_session_diagnostics = lambda *a: None
managed_skills.prepare_builtin_skills = lambda: None
class Controller:
    def __init__(self, *_): self.stopped = threading.Event()
    def request_shutdown(self, *_): self.stopped.set()
    def run(self):
        from vibe.runtime import mark_service_instance_started
        mark_service_instance_started()
        print('tagged service ready', flush=True)
        self.stopped.wait(45)
sys.modules['core.controller'] = types.SimpleNamespace(Controller=Controller)
main.main()
''')
            from tests.test_device_health_release_compat import phone_env
            old = resources.enter_context(owned_process_group(
                [sys.executable, '-IB', str(actor), str(seed.parents[1] / 'release')], cwd=tree,
                env=dict(phone_env(tmp_path), AVIBE_HOME=str(home), VIBE_DISABLE_STDOUT_LOGGING='1'),
                stdout=subprocess.PIPE, text=True, close_stdin=False))
            assert old.stdout.readline().strip() == 'tagged service ready'
            assert runtime.resolve_service_owner_pid() == old.pid
        extra = None
        if entry == 'upgrade-then-retry':
            tree = tmp_path / 'other-install'
            prior_install(tree)
            other = tree / 'main.py'
            other.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n')
            env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR', 'AVIBE_HOME') if k in os.environ}
            env['AVIBE_HOME'] = str(tmp_path / 'other-instance')
            extra = resources.enter_context(owned_process_group([sys.executable, '-B', str(other)], cwd=tree, env=env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
            assert extra.stdout.readline().strip() == 'ready'
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()] +
                            [p.pid for p in (old, extra) if p is not None and p.poll() is None])
        # Stop code may only signal this test's tagged service; never enumerate
        # the host's ordinary stop candidates or act on the synthetic launch PID.
        real_stop = runtime.stop_pid
        def owned_stop(pid, *args, **kw):
            assert old is not None and pid == old.pid and old.poll() is None
            return real_stop(pid, *args, **kw)
        monkeypatch.setattr(runtime, 'stop_pid', owned_stop)
        monkeypatch.setattr(runtime, 'extra_service_process_pids', lambda **kw: [])
        ordinary_stop = supervisor._stop_runtime_for_restart
        expected_versions = [0, 1] if extra is not None else [1]
        for attempt, expected in enumerate(expected_versions):
            with ExitStack() as lifetime, monkeypatch.context() as launch:
                events, prepared = [], []
                def stop(*, stop_ui, **kw):
                    assert stop_ui
                    events.append('stop')
                    stopped = ordinary_stop(stop_ui=stop_ui, **kw)
                    if not attempt:
                        assert stopped[4]
                        exit_code = old.wait(timeout=CHILD_READY_TIMEOUT_SECONDS)
                        assert os.name == 'nt' or exit_code == 0
                    return stopped
                launch.setattr(supervisor, '_stop_runtime_for_restart', stop)
                def spawn_service(*, start_info, **kw):
                    events.append('service')
                    return start_info.capture(os.getpid(), reused=False)
                def spawn_ui(*args, start_info, **kw):
                    assert not runtime.service_instance_started(os.getpid())
                    assert events[-1] == 'service'
                    events.append('ui')
                    return start_info.capture(os.getpid(), reused=False)
                def service_ready(pid, *args, **kw):
                    if not prepared:
                        if expected == 1:
                            def _run_ready(n: int):
                                if runtime.current_process_owns_service_instance():
                                    runtime.release_service_instance_lock()
                                with measure_device_boundary(label=f'guarded_restart[{entry}]:ready[{n}]') as t:
                                    with service._shipping_preparation() as p:
                                        p(config)
                                return p, t

                            prepare, _ = start_until_ready(
                                _run_ready,
                                label=f'guarded_restart[{entry}]:ready',
                                registry=paths.get_sqlite_state_path(),
                                private_path=paths.get_sqlite_state_path().parent / 'mobile' / 'mobile.sqlite3',
                                on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
                            )
                        else:
                            with measure_device_boundary(label=f'guarded_restart[{entry}]:waiting') as timing:
                                with service._shipping_preparation() as prepare:
                                    prepare(config)
                            timing.assert_within_budget(context=f'guarded_restart[{entry}]:waiting')
                        prepared.append(prepare)
                        lifetime.callback(runtime.release_service_instance_lock)
                        runtime.mark_service_instance_started()
                        events.append('prepared')
                    return pid
                launch.setattr(runtime, 'start_service', spawn_service)
                launch.setattr(runtime, 'wait_for_service_ready', service_ready)
                launch.setattr(runtime, 'start_ui', spawn_ui)
                launch.setattr(runtime, 'wait_for_desktop_startup_ready', service_ready)
                launch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
                launch.setattr(runtime, 'roll_back_start', lambda *_: None)  # synthetic spawn PID is the test runner
                if entry in ('start', 'desktop-start', 'desktop-handover'):
                    assert cli.cmd_start(open_browser=False, desktop_receipt=entry.startswith('desktop'),
                                         hand_over=entry == 'desktop-handover') in (0, None)
                    assert events == ['service', 'ui', 'prepared']
                else:
                    trigger = 'upgrade' if entry.startswith('upgrade') and not attempt else 'cli'
                    # Only intercept dispatch across the detached process boundary;
                    # pass the scheduler's exact argv to the shipping job parser.
                    commands = []
                    with launch.context() as dispatch:
                        def capture(command, **_):
                            commands.append(command)
                            return SimpleNamespace(pid=os.getpid())
                        dispatch.setattr(supervisor, 'subprocess', SimpleNamespace(Popen=capture, STDOUT=subprocess.STDOUT))
                        supervisor._schedule_restart_locked(delay_seconds=0, vibe_path=None, trigger=trigger,
                            scope='all', prepare_show_runtime=False, python_executable=sys.executable)
                    (command,) = commands
                    assert supervisor.main(command[command.index('__restart-supervisor') + 1:]) == 0
                    assert events == ['stop', 'service', 'ui', 'prepared']
                prepare = prepared[0]
                assert runtime.service_instance_started(os.getpid())
                assert prepare.device_storage.state == ('ready' if expected else 'waiting')
                assert prepare.device_storage.quiet is (not expected)
                assert bool(getattr(prepare, 'device_staged_generation', None)) is bool(expected)
                with closing(SQLiteSessionsService(registry)) as sessions:
                    assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
                assert stamp() == [(installed_head(),)]
                assert cut_phase() == ('paired' if expected else 'uninspected')
                origin, _ = lifetime.enter_context(serving_prepared_origin(launch, prepare))
                with httpx.Client(base_url=origin, trust_env=False) as browser:
                    reply = browser.get('/api/version')
                    assert reply.status_code == 200
                    version = reply.json()
                    assert version['device_channel'] == expected
                    assert 'update_hold' not in version and 'device_upgrade' not in version
            if not expected:
                assert extra.poll() is None
                extra.stdin.close()
                assert extra.wait(timeout=10) == 0
