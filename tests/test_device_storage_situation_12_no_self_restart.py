"""Situation 12 (S25, paragraph f): no self-restart or promoted restart when an older page is running."""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import (
    assert_boundary_within_budget,
    measure_device_boundary,
    reap_child,
    record_boundary_timing,
)
from vibe import device_cutover_handoff as handoff, restart_supervisor as supervisor, runtime, upgrade


_OLDER_PAGE = """from vibe.ui_server import run_ui_server
import socket, sys
from vibe import runtime
runtime.register_ui_start()
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    sock.listen(1)
    print(sock.getsockname()[1], flush=True)
    sys.stdin.readline()
sys.exit(0)
run_ui_server('127.0.0.1', 0)
"""

_INSTALLER_HOLDER = """import sys
sys.path.insert(0, sys.argv[1])
from vibe import upgrade
with upgrade.atomic_upgrade_lock(timeout_seconds=0):
    print('locked', flush=True)
    sys.stdin.readline()
"""

_DIRECT_START = """import json, os, sys
sys.path.insert(0, sys.argv[1])
ui_pid = int(sys.argv[2])
ui_birth = sys.argv[3]
from config.v2_config import V2Config
import main
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_handoff as handoff, restart_supervisor as supervisor, runtime

handoff.processes.psutil.pids = lambda: [os.getpid(), ui_pid]

def forbid_restart(*args, **kwargs):
    raise AssertionError('device storage requested a self-restart')

supervisor.schedule_restart = forbid_restart
supervisor._schedule_restart_locked = forbid_restart

live = handoff.processes.discover(retained=set(), recorded=handoff.processes.recorded_pids())
assert len(live) == 1, live
(gen,) = live
assert (gen.pid, gen.start, gen.role) == (ui_pid, ui_birth, 'ui')
assert handoff.processes.has_listener(gen)
assert not handoff._current_page(gen)

try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.default())
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(os.getpid())
    assert not getattr(prepare, 'device_staged_generation', None)
    state = prepare.device_storage
    print(json.dumps({
        'state': state.state,
        'quiet': state.quiet,
        'boundary_elapsed': timing.boundary_elapsed,
        'budget': timing.budget,
        'whole_elapsed': timing.whole_elapsed,
    }), flush=True)
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
"""


def _prepare_released_home(tmp_path: Path, monkeypatch, released_device_data, data_kind: str):
    from core import device_channel_release
    from storage.importer import repair_sqlite_state

    home = (tmp_path / 'instance').resolve()
    assert home.is_relative_to(tmp_path.resolve())
    monkeypatch.setenv('HOME', str(tmp_path.resolve()))
    monkeypatch.setenv('AVIBE_HOME', str(home))
    cfg = V2Config.default()
    cfg.save()
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data(kind=data_kind)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    if data_kind == 'health':
        assert private.is_file()
        before_bytes = private.read_bytes()
    else:
        assert not private.exists()
        before_bytes = None
    return home, cfg, registry, private, before_bytes


def _child_env(tmp_path: Path, home: Path, repo_root: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env['HOME'] = str(tmp_path.resolve())
    if os.name == 'nt':
        env['USERPROFILE'] = str(tmp_path.resolve())
    env['AVIBE_HOME'] = str(home)
    env['PYTHONPATH'] = str(repo_root)
    return env


def _spawn_older_page(stack: ExitStack, repo_root: Path, env: dict[str, str]):
    ui = stack.enter_context(subprocess.Popen(
        [sys.executable, '-B', '-c', _OLDER_PAGE],
        cwd=repo_root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ))
    stack.callback(reap_child, ui)
    port_line = ui.stdout.readline().strip()
    assert port_line.isdigit(), f'older page failed to bind: {ui.stderr.read()}'
    port = int(port_line)
    birth = runtime.process_start_token(ui.pid)
    assert birth
    runtime.write_status('running', 'serving', None, ui.pid)
    assert not (paths.get_runtime_dir() / 'device-page.json').exists()
    return ui, port, birth


def _assert_page_still_serving(ui: subprocess.Popen, port: int) -> None:
    assert ui.poll() is None
    with socket.create_connection(('127.0.0.1', port), timeout=2):
        pass


def _assert_unmoved_home(registry: Path, private: Path, data_kind: str, before_bytes: bytes | None) -> None:
    with closing(SQLiteSessionsService(registry)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        receipt = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
        assert receipt is not None and json.loads(receipt[0])['phase'] == 'uninspected'
        assert db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.unusable.v1'").fetchone() is None
        if data_kind == 'alarm':
            assert db.execute('SELECT operation_id FROM device_sealed_system_schedule_operations').fetchall() == [
                ('guarded-alarm',),
            ]
    if data_kind == 'health':
        assert private.read_bytes() == before_bytes
    else:
        assert not private.exists()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    ('data_kind', 'installer_busy'),
    [
        ('health', False),
        ('alarm', False),
        ('health', True),
    ],
    ids=['direct-start-health', 'direct-start-alarm', 'direct-start-health-installer-busy'],
)
def test_direct_start_with_older_page_waits_without_self_restart(
    tmp_path, monkeypatch, released_device_data, data_kind, installer_busy,
):
    """Paragraph f / Product decision 2, row S25: direct start stays waiting and never requests a full restart."""
    import main

    repo_root = Path(main.__file__).resolve().parent
    home, _cfg, registry, private, before_bytes = _prepare_released_home(
        tmp_path, monkeypatch, released_device_data, data_kind,
    )
    env = _child_env(tmp_path, home, repo_root)

    with ExitStack() as stack:
        ui, port, ui_birth = _spawn_older_page(stack, repo_root, env)
        lock_holder = None
        if installer_busy:
            assert upgrade._install_lock_path().resolve().is_relative_to(tmp_path.resolve())
            lock_holder = stack.enter_context(subprocess.Popen(
                [sys.executable, '-IB', '-c', _INSTALLER_HOLDER, str(repo_root)],
                cwd=tmp_path,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ))
            stack.callback(reap_child, lock_holder)
            assert lock_holder.stdout.readline().strip() == 'locked'

        completed = subprocess.run(
            [sys.executable, '-IB', '-c', _DIRECT_START, str(repo_root), str(ui.pid), ui_birth],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        label = f's12[direct-{data_kind}-installer-{installer_busy}]'
        record_boundary_timing(
            label=label,
            state=payload['state'],
            boundary_elapsed=payload['boundary_elapsed'],
            budget=payload['budget'],
            whole_elapsed=payload['whole_elapsed'],
        )
        assert_boundary_within_budget(
            payload['boundary_elapsed'],
            budget=payload['budget'],
            whole_elapsed=payload['whole_elapsed'],
            state=payload['state'],
            context=label,
        )
        assert payload['state'] == 'waiting'
        assert payload['quiet'] is False

        assert not runtime.get_restart_status_path().exists()
        _assert_page_still_serving(ui, port)
        if lock_holder is not None:
            assert lock_holder.poll() is None
        _assert_unmoved_home(registry, private, data_kind, before_bytes)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('data_kind', ['health', 'alarm'], ids=['service-only-restart-health', 'service-only-restart-alarm'])
def test_service_only_restart_keeps_older_page_running(tmp_path, monkeypatch, released_device_data, data_kind):
    """Paragraph f / Product decision 2, row S25: a service-only restart is never promoted to stop the page."""
    import main

    repo_root = Path(main.__file__).resolve().parent
    home, cfg, registry, private, before_bytes = _prepare_released_home(
        tmp_path, monkeypatch, released_device_data, data_kind,
    )
    env = _child_env(tmp_path, home, repo_root)

    with ExitStack() as stack:
        ui, port, ui_birth = _spawn_older_page(stack, repo_root, env)
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), ui.pid])
        live = handoff.processes.discover(retained=set(), recorded=handoff.processes.recorded_pids())
        assert len(live) == 1
        (gen,) = live
        assert (gen.pid, gen.start, gen.role) == (ui.pid, ui_birth, 'ui')
        assert handoff.processes.has_listener(gen)
        assert not handoff._current_page(gen)

        monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'fixture')
        monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
        monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)

        commands: list[list[str]] = []
        with monkeypatch.context() as spawn:
            def capture(command, **_):
                commands.append(command)
                return SimpleNamespace(pid=os.getpid())
            spawn.setattr(supervisor, 'subprocess', SimpleNamespace(Popen=capture, STDOUT=subprocess.STDOUT))
            scheduled = supervisor._schedule_restart_locked(
                delay_seconds=0,
                vibe_path=None,
                trigger='cli',
                scope='service',
                prepare_show_runtime=False,
                python_executable=sys.executable,
            )
        assert scheduled['scope'] == 'service'
        (command,) = commands
        assert command[command.index('--scope') + 1] == 'service'

        events: list[tuple[str, bool]] = []
        observed: dict[str, object] = {}

        def stop(*, stop_ui, **_):
            events.append(('stop', stop_ui))
            return True, {}, 0, None, True, 0

        def start(*, start_ui, **_):
            events.append(('start', start_ui))
            with measure_device_boundary(label=f's12[service-only-{data_kind}]', record=True) as timing:
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            runtime.mark_service_instance_started()
            observed['timing'] = timing
            observed['state'] = prepare.device_storage
            observed['staged'] = getattr(prepare, 'device_staged_generation', None)
            return supervisor.StartedRuntime(os.getpid(), ui.pid)

        monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', stop)
        monkeypatch.setattr(supervisor, '_start_runtime_processes', start)

        try:
            result = supervisor._run_restart_job(
                job_id=scheduled['job_id'],
                delay_seconds=0,
                vibe_path=None,
                trigger='cli',
                scope='service',
            )
            assert result == 0
            assert events == [('stop', False), ('start', False)]
            assert runtime.service_instance_started(os.getpid())
            observed['timing'].assert_within_budget(context=f's12[service-only-{data_kind}]')
            assert observed['state'].state == 'waiting'
            assert observed['state'].quiet is False
            assert not observed['staged']
            status = runtime.read_json(runtime.get_restart_status_path())
            assert status['ok'] is True and status['scope'] == 'service'
            _assert_page_still_serving(ui, port)
            _assert_unmoved_home(registry, private, data_kind, before_bytes)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
