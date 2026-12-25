"""Situation 09 (S14): the page never waits for the service when an unmoved Health file exists."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.registry_positions import installed_head
from tests.fixtures.device_handoff_entry import earlier_page, owned_page
from tests.fixtures.device_test_helpers import (
    CHILD_KILL_WAIT_SECONDS,
    CHILD_READY_TIMEOUT_SECONDS,
    measure_device_boundary,
    reap_child,
    register_owned_process,
    start_until_ready,
)
from vibe import cli, device_cutover_handoff as handoff, restart_supervisor as supervisor, runtime

pytestmark = pytest.mark.reap_processes

_DOCKER_ENTRYPOINT = Path(__file__).resolve().parents[1] / 'scripts' / 'docker-entrypoint.sh'

_DOCKER_SHIM_PYTHON = """#!/bin/bash
echo "$*" >> "$CALLS_LOG"
case "$*" in
    *get_runtime_dir*) echo "$AVIBE_HOME/docker-runtime" ;;
    *vibe.docker_start*) exit 0 ;;
    "main.py") exec sleep 60 ;;
    *run_ui_server*)
        printf 'ui-started\\n' >&"$UI_STARTED_FD"
        exec sleep 60
        ;;
esac
exit 0
"""


def _copy_quiet_home(tmp_path, monkeypatch, tagged_device_seed):
    home = tmp_path / 'instance'
    shutil.copytree(tagged_device_seed('empty-file'), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    assert registry.resolve().is_relative_to(tmp_path.resolve())
    assert private.resolve().is_relative_to(tmp_path.resolve())
    config = V2Config.default()
    config.save()
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        assert all(db.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,) for table in ('devices', 'health_days'))
    return home, registry, private, config


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _clean_env(tmp_path: Path, home: Path, root: Path, **extra: str) -> dict[str, str]:
    scratch_home = tmp_path / 'home'
    scratch_home.mkdir(exist_ok=True)
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env.update(
        HOME=str(scratch_home),
        AVIBE_HOME=str(home),
        PYTHONPATH=str(root),
        PYTHONUNBUFFERED='1',
    )
    env.update(extra)
    return env


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('entry', ['start', 'desktop-start', 'restart', 'docker-full'])
def test_page_starts_without_waiting_for_service_on_quiet_home(tmp_path, monkeypatch, tagged_device_seed, entry):
    """Paragraph e, S14: start, desktop-start, restart and Docker full start the page without waiting for the service."""
    import main as service

    home, registry, _, config = _copy_quiet_home(tmp_path, monkeypatch, tagged_device_seed)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
    monkeypatch.setattr('vibe.install_generations.collect_install_generations', lambda *a, **kw: None)

    if entry == 'docker-full':
        if shutil.which('bash') is None or os.name == 'nt':
            pytest.skip('needs bash')
        bin_dir = tmp_path / 'bin'
        bin_dir.mkdir()
        shim = bin_dir / 'python'
        shim.write_text(_DOCKER_SHIM_PYTHON, encoding='utf-8')
        shim.chmod(0o755)
        calls_log = tmp_path / 'calls.log'
        calls_log.touch()
        read_fd, write_fd = os.pipe()
        env = {
            **os.environ,
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'AVIBE_HOME': str(home),
            'CALLS_LOG': str(calls_log),
            'UI_STARTED_FD': str(write_fd),
        }
        proc = subprocess.Popen(
            ['bash', str(_DOCKER_ENTRYPOINT), 'full'],
            env=env,
            pass_fds=(write_fd,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        register_owned_process(proc, founded_group=True)
        os.close(write_fd)
        try:
            ready_fds, _, _ = select.select([read_fd], [], [], CHILD_READY_TIMEOUT_SECONDS)
            signal_bytes = os.read(read_fd, 64) if ready_fds else b''
            # Order/state proof (R1/R3): UI started while the 60s main.py shim is still alive.
            still_running = proc.poll() is None
        finally:
            os.close(read_fd)
            reap_child(proc, close_stdin=False, grace=0.0, kill_wait=CHILD_KILL_WAIT_SECONDS, founded_group=True)
        calls = [line for line in calls_log.read_text(encoding='utf-8').splitlines() if line]
        assert signal_bytes == b'ui-started\n'
        assert still_running
        assert not any('docker_start' in call for call in calls)
        assert any(call == 'main.py' for call in calls)
        assert any('run_ui_server' in call for call in calls)
        # The reaped ordering shims must not become candidates for the real storage census.
        assert not handoff.processes.recorded_pids()

        try:
            def _run_docker_prep(attempt: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f's09[docker-full][{attempt}]', record=True) as timing:
                    with service._shipping_preparation() as prepare:
                        prepare(config)
                runtime.mark_service_instance_started()
                return prepare, timing

            def _check_docker_waiting(prepare, _timing, _attempt):
                assert runtime.service_instance_started(os.getpid())
                assert not getattr(prepare, 'device_staged_generation', None)
                runtime.release_service_instance_lock()

            prepare, _ = start_until_ready(
                _run_docker_prep,
                label='s09[docker-full]',
                registry=registry,
                private_path=registry.parent / 'mobile' / 'mobile.sqlite3',
                on_budget_exhausted=_check_docker_waiting,
            )
            assert runtime.service_instance_started(os.getpid())
            assert prepare.device_storage.state == 'ready'
            assert getattr(prepare, 'device_staged_generation', None)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        return

    events = []
    prepared = []

    def spawn_service(*, start_info, **kw):
        events.append('service')
        return start_info.capture(os.getpid(), reused=False)

    def spawn_ui(*args, start_info, **kw):
        assert not runtime.service_instance_started(os.getpid())
        assert events[-1] == 'service'
        events.append('ui')
        return start_info.capture(os.getpid(), reused=False)

    def service_ready(pid, *args, **kw):
        def _run_entry_prep(attempt: int):
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            with measure_device_boundary(label=f's09[{entry}][{attempt}]', record=True) as timing:
                with service._shipping_preparation() as prepare:
                    prepare(config)
            runtime.mark_service_instance_started()
            return prepare, timing

        def _check_entry_waiting(prepare, _timing, _attempt):
            assert runtime.service_instance_started(os.getpid())
            assert not getattr(prepare, 'device_staged_generation', None)
            runtime.release_service_instance_lock()

        prepare, _ = start_until_ready(
            _run_entry_prep,
            label=f's09[{entry}]',
            registry=registry,
            private_path=registry.parent / 'mobile' / 'mobile.sqlite3',
            on_budget_exhausted=_check_entry_waiting,
        )
        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == 'ready'
        assert getattr(prepare, 'device_staged_generation', None)
        prepared.append(prepare)
        events.append('prepared')
        return pid

    monkeypatch.setattr(runtime, 'start_service', spawn_service)
    monkeypatch.setattr(runtime, 'start_ui', spawn_ui)
    monkeypatch.setattr(runtime, 'wait_for_service_ready', service_ready)
    monkeypatch.setattr(runtime, 'wait_for_desktop_startup_ready', service_ready)
    monkeypatch.setattr(runtime, 'claim_ready_service', lambda *a, **kw: None)
    monkeypatch.setattr(runtime, 'roll_back_start', lambda *a, **kw: None)

    try:
        if entry in ('start', 'desktop-start'):
            assert cli.cmd_start(open_browser=False, desktop_receipt=(entry == 'desktop-start')) in (0, None)
            assert events == ['service', 'ui', 'prepared']
        else:
            monkeypatch.setattr(
                supervisor,
                '_stop_runtime_for_restart',
                lambda *, stop_ui, **kw: events.append('stop') or (True, {}, 0, None, True, 0),
            )
            commands = []
            with monkeypatch.context() as dispatch:
                def capture(command, **_):
                    commands.append(command)
                    return SimpleNamespace(pid=os.getpid())

                dispatch.setattr(supervisor, 'subprocess', SimpleNamespace(Popen=capture, STDOUT=subprocess.STDOUT))
                supervisor._schedule_restart_locked(
                    delay_seconds=0,
                    vibe_path=None,
                    trigger='cli',
                    scope='all',
                    prepare_show_runtime=False,
                    python_executable=sys.executable,
                )
            (command,) = commands
            assert supervisor.main(command[command.index('__restart-supervisor') + 1:]) == 0
            assert events == ['stop', 'service', 'ui', 'prepared']

        assert len(prepared) == 1
        assert runtime.service_instance_started(os.getpid())
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    ('page_kind', 'expected_state'),
    [('current-page', 'ready'), ('earlier-page', 'waiting')],
)
def test_quiet_home_with_running_page_server(tmp_path, monkeypatch, tagged_device_seed, page_kind, expected_state):
    """Paragraph e, S14: removing the page wait must still let a quiet home move beside the current page server."""
    import main as service

    home, registry, private, config = _copy_quiet_home(tmp_path, monkeypatch, tagged_device_seed)
    before_private = private.read_bytes()
    root = Path(service.__file__).resolve().parent

    with ExitStack() as resources:
        if page_kind == 'current-page':
            port = _free_loopback_port()
            bind_result = tmp_path / 'ui-bind-result'
            env = _clean_env(tmp_path, home, root, **{runtime._UI_BIND_RESULT_ENV: str(bind_result)})
            page = resources.enter_context(
                owned_page(
                    runtime.ui_server_argv(sys.executable, '127.0.0.1', port),
                    cwd=tmp_path,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
            runtime._wait_for_ui_bind(page.pid, port, bind_result)
            with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False) as browser:
                reply = browser.get('/health', timeout=10.0)
                assert reply.status_code == 200
            # Verify the current build's page did not touch the unmoved Health file.
            assert private.read_bytes() == before_private
        else:
            tree = tmp_path / 'prior-ui'
            earlier_page(tree)
            env = _clean_env(tmp_path, home, tree)
            page = resources.enter_context(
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

        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), page.pid])
        if page_kind == 'current-page':
            live = handoff.processes.discover(retained=set(), recorded=handoff.processes.recorded_pids())
            assert {(g.pid, g.role) for g in live} == {(page.pid, 'ui')}

        resources.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        if expected_state == 'ready':
            def _run_page_prep(attempt: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f's09[{page_kind}][{attempt}]', record=True) as timing:
                    with service._shipping_preparation() as prepare:
                        prepare(config)
                runtime.mark_service_instance_started()
                return prepare, timing

            def _check_page_waiting(prepare, _timing, _attempt):
                assert runtime.service_instance_started(os.getpid())
                assert not getattr(prepare, 'device_staged_generation', None)
                runtime.release_service_instance_lock()

            prepare, _ = start_until_ready(
                _run_page_prep,
                label=f's09[{page_kind}]',
                registry=registry,
                private_path=private,
                on_budget_exhausted=_check_page_waiting,
            )
        else:
            with measure_device_boundary(label=f's09[{page_kind}]', record=True) as timing:
                with service._shipping_preparation() as prepare:
                    prepare(config)
            runtime.mark_service_instance_started()
            timing.assert_within_budget(context=f's09[{page_kind}]')

        assert runtime.service_instance_started(os.getpid())
        assert page.poll() is None
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        assert prepare.device_storage.state == expected_state
        if expected_state == 'ready':
            assert getattr(prepare, 'device_staged_generation', None)
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                receipt = json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
                assert receipt['phase'] == 'paired'
        else:
            assert prepare.device_storage.quiet is True
            assert not getattr(prepare, 'device_staged_generation', None)
            assert private.read_bytes() == before_private
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                receipt = json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
                assert receipt['phase'] == 'uninspected'
