"""Owning startup consumers; use only test-owned files and processes, no listener."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import paths
from core import device_channel_release
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.no_sqlite_template


@pytest.mark.parametrize('flags,role', [
    (['-EusB', '-W', 'ignore', '-X', 'utf8', '-m', 'vibe.service_main'], 'service'),
    (['-sXutf8', '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'], 'ui'),
    (['-future', 'operand', '-m', 'vibe.service_main'], 'unknown'),
    (['-m', 'unrelated', '-m', 'vibe.service_main'], None),
    (['tool.py', '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'], None),
    (['-c', 'pass', '/some/vibe/service_main.py'], None),
])
def test_entry_boundary(flags, role):
    assert handoff.processes._role(None, ['python', *flags]) == role


def test_deferred_preparation_rejects_registered_cut_before_repair(monkeypatch, tmp_path):
    import main
    from tests.fixtures.device_handoff_graph import cut_graph

    def unavailable(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', unavailable)
    monkeypatch.setattr(main, 'prepare_sqlite_state', lambda *_: pytest.fail('entered ordinary repair at cut head'))
    try:
        with cut_graph(tmp_path), main._shipping_preparation() as prepare:
            with pytest.raises(handoff.InvalidCutoverState, match='pre-cut migration fence'):
                prepare(SimpleNamespace(platform='avibe'))
        assert not paths.get_sqlite_state_path().exists()
    finally:
        runtime.release_service_instance_lock()


def test_published_child_can_register_while_deferred_service_prepares_and_runs(monkeypatch, tmp_path):
    import main
    from core.controller import Controller
    from tests.test_service_readiness import _install_runtime_ready_dependencies
    from vibe import restart_supervisor

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(restart_supervisor, 'schedule_restart', lambda **_: pytest.fail('recursively scheduled'))
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: {'stage_durations': {'wait_service_lock_release_seconds': 0}})
    # A released supervisor published the child immediately after service spawn.
    # This child uses the real registration lock, but never constructs a server.
    pkg = tmp_path/'vibe'
    pkg.mkdir()
    (pkg/'__init__.py').write_text('from pkgutil import extend_path\n__path__=extend_path(__path__,__name__)\n')
    (pkg/'ui_server.py').write_text('from vibe.runtime import register_ui_start as run_ui_server\n')
    env = {k: os.environ[k] for k in ('HOME', 'AVIBE_HOME', 'PATH')}
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    code = ('from vibe.ui_server import run_ui_server; import sys; print("born",flush=True); sys.stdin.readline(); '
            'run_ui_server(); print("registered",flush=True); sys.stdin.readline()')
    with subprocess.Popen([sys.executable, '-u', '-c', code], cwd=tmp_path, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'born'
            pid_path = paths.get_runtime_ui_pid_path()
            with runtime.ui_start_exclusion(timeout_seconds=0):
                pid_path.write_text(str(child.pid))
            monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), child.pid])
            discover = handoff.processes.discover
            def discover_under_gate(**kw):
                child.stdin.write('register\n')
                child.stdin.flush()
                return discover(**kw)
            monkeypatch.setattr(handoff.processes, 'discover', discover_under_gate)
            with main._shipping_preparation() as prepare:
                assert handoff.local_status()['reason'] == 'waiting_for_previous_ui'
                with runtime.ui_start_exclusion(timeout_seconds=1), pytest.raises(handoff.DeviceNotReady):
                    handoff.current_guard()
                report = prepare(SimpleNamespace(platform='avibe'))
                assert report.db_path == paths.get_sqlite_state_path()
                assert not runtime.service_instance_started(os.getpid())
            # Drive the controller's actual readiness callback through the real
            # runtime publication. Stop just *after* it, before any background
            # maintenance, transports, discovery, or Web watchdog can start.
            controller = Controller.__new__(Controller)
            controller._im_run_exception = None
            events = []
            _install_runtime_ready_dependencies(controller, events)
            class ReadyReached(BaseException):
                pass
            def phase(name, _):
                if name == 'ready':
                    assert runtime.service_instance_started(os.getpid())
                    raise ReadyReached
            controller._log_startup_phase = phase
            with pytest.raises(ReadyReached):
                asyncio.run(controller._on_runtime_ready())
            assert events == ['restore polls', 'recover owners']
            assert child.stdout.readline().strip() == 'registered'
            with closing(sqlite3.connect(report.db_path)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
            assert handoff.local_status()['code'] == 'device_channel_not_ready'
            assert not list(report.db_path.parent.glob('mobile/baseline-*'))
        finally:
            runtime.release_service_instance_lock()
            child.stdin.close()
            child.wait(timeout=5)


@pytest.mark.parametrize('source', [False, True], ids=['installed', 'source-only'])
def test_candidate_restart_uses_exact_code_not_ambient_import_path(monkeypatch, tmp_path, source):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    checkout = tmp_path/'checkout'
    (checkout/'vibe').mkdir(parents=True)
    (checkout/'pyproject.toml').touch()
    (checkout/'vibe/__init__.py').touch()
    (checkout/'vibe/cli.py').write_text('def main():\n    print(__file__)\n')
    monkeypatch.setattr(runtime, 'get_project_root', lambda: checkout)
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_read_recorded_pid', lambda: None)
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(supervisor, 'get_restart_environment', lambda **_: {'PYTHONPATH': '/not-the-checkout'})
    calls = []
    with monkeypatch.context() as m:
        m.setattr(supervisor.subprocess, 'Popen', lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(pid=24))
        supervisor.schedule_restart(trigger='device-storage-handoff', scope='all', python_executable=sys.executable,
                                    source_checkout=checkout if source else None)
    (argv, kw), = calls
    assert argv[0] == sys.executable and 'PYTHONPATH' not in kw['env'] and 'PYTHONHOME' not in kw['env']
    if source:
        # Run only the isolated test CLI, never a supervisor or a real restart.
        assert argv[1] == '-I' and str(checkout) in argv and kw['cwd'] != str(checkout)
        result = subprocess.run(argv, cwd=kw['cwd'], env=kw['env'], check=True, capture_output=True, text=True,
                                timeout=5)
        assert Path(result.stdout.strip()) == checkout/'vibe/cli.py'
    else:
        assert argv[1:4] == ['-c', 'from vibe.cli import main; main()', '__restart-supervisor']
        assert str(checkout) not in argv


@pytest.mark.parametrize('serving', [False, True], ids=['retiree-deadline', 'unrecorded-serving'])
def test_unpublished_ui_never_turns_timeout_into_permission(monkeypatch, serving):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    previous = handoff.processes.Generation(700000, 'old-generation', 'ui')
    clock, restarts = [0.0], []
    def tick(seconds):
        clock[0] += seconds
        assert clock[0] < 2, 'candidate did not release UI admission'
    monkeypatch.setattr(handoff, '_DRAIN_SECONDS', 1)
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick))
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {previous})
    monkeypatch.setattr(handoff.processes.Generation, 'exited', lambda _: False)
    monkeypatch.setattr(handoff.processes, 'has_listener', lambda _: serving)
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: None)
    monkeypatch.setattr(supervisor, 'schedule_restart', lambda **kw: restarts.append(kw))
    try:
        with handoff.storage_start() as outcome:
            assert outcome == handoff.DeviceDeferred('waiting_for_previous_ui')
            with runtime.ui_start_exclusion(timeout_seconds=0), pytest.raises(handoff.DeviceNotReady):
                handoff.current_guard()
            assert not paths.get_sqlite_state_path().exists()
        assert (clock[0] == 0 and len(restarts) == 1) if serving else (clock[0] >= 1 and not restarts)
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('owed_phase', ['predecessor', 'main'])
def test_sealing_uses_bounded_preparation_not_readiness(monkeypatch, owed_phase):
    from storage import device_cutover as cut
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff, 'cut_state', lambda: owed_phase)
    monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid()])
    clock = [0.0]
    pid = os.getpid()
    def verify(*, guard):
        guard.require_live()
        assert runtime.service_instance_migrating(pid) and not runtime.service_instance_started(pid)
        # Drive the real readiness waiter past its normal timeout during the
        # copy, stopping at the unchanged hard cap, never by a readiness claim.
        monkeypatch.setattr(runtime, '_wait_for_scoped_service_pid', lambda *_: pid)
        monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                            sleep=lambda _: clock.__setitem__(0, clock[0]+60)))
        try:
            assert runtime.wait_for_service_ready(pid, timeout=120) is None
            assert clock[0] == runtime.SERVICE_MIGRATION_TIMEOUT_SECONDS
        finally:
            import time
            monkeypatch.setattr(runtime, 'time', time)
    monkeypatch.setattr(cut, 'verify_sealed_source', verify)
    try:
        with handoff.storage_start():
            assert not runtime.service_instance_migrating(pid)
        assert not runtime.service_instance_started(pid) and not runtime.service_instance_migrating(pid)
    finally:
        runtime.release_service_instance_lock()
