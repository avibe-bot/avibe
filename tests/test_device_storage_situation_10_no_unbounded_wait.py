"""Situation 10 (Group B, paragraph e): no unbounded wait on migration lock (S23) or page start gate (S27)."""
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut, device_empty_move as empty, migrations
from storage.db import create_sqlite_engine
from tests.fixtures.registry_positions import seed_empty_predecessor
from storage.lock import MigrationLockTimeout, migration_lock_path_for, probe_lock_holder
from storage.mobile_store import MobileStore
from storage.registry_binding import RegistryBinding
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import (
    CHILD_READY_TIMEOUT_SECONDS,
    BoundaryMeasurement,
    assert_boundary_within_budget,
    measure_device_boundary,
    owned_process_group,
    reap_child,
    record_boundary_timing,
    register_owned_process,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.reap_processes


def _clean_env(root: Path | None = None) -> dict[str, str]:
    env = {key: os.environ[key] for key in ('HOME', 'AVIBE_HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    if root is not None:
        env['PYTHONPATH'] = str(root)
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _seed_predecessor(tmp_path: Path, monkeypatch) -> tuple[Path, V2Config]:
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    cfg = V2Config.default()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    seed_empty_predecessor(reg, test_root=tmp_path)
    cfg.save()
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    return reg, cfg


def _seed_interrupted_empty_move(reg: Path, *, phase: str, monkeypatch) -> dict:
    cfg = migrations.alembic_config(reg)
    binding = RegistryBinding(reg)
    cfg.attributes['empty_move_binding'] = binding
    engine = create_sqlite_engine(reg)
    try:
        with engine.begin() as conn:
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            empty.seal_empty(conn, cfg, '20261201_0107', '20261201_0106')
            conn.exec_driver_sql("UPDATE alembic_version SET version_num='20261201_0107'")
    finally:
        engine.dispose()
    sealed = cfg.attributes['empty_move_record']
    if phase == 'sealed':
        class _Interrupt(BaseException):
            pass

        def stop(*_args, **_kwargs):
            raise _Interrupt()

        with monkeypatch.context() as interrupted:
            interrupted.setattr(cut, '_publish_pair', stop)
            with pytest.raises(_Interrupt):
                empty.finish_empty(binding, sealed)
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        record = cut._phase(db)
    assert record['phase'] == phase and record.get('empty_move') is True and record['file'] is None
    return record


def _terminate(proc: subprocess.Popen | None) -> None:
    reap_child(proc)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    ['fresh-empty-move', 'resume-empty-main', 'resume-empty-sealed'],
    ids=['s23-fresh-empty-migration-lock', 's23-resume-empty-main-migration-lock', 's23-resume-empty-sealed-migration-lock'],
)
def test_s23_empty_move_migration_lock_wait_is_bounded(tmp_path, monkeypatch, variant):
    """Paragraph e / S23: empty move and empty-move recovery never wait unboundedly on migration.lock."""
    import main

    from contextlib import nullcontext
    from tests.fixtures.registry_positions import ordinary_parent_open, parent_writer_context
    reg, _ = _seed_predecessor(tmp_path, monkeypatch)
    before_record = None
    if variant != 'fresh-empty-move':
        with parent_writer_context(monkeypatch, tmp_path, through_cut=True):
            before_record = _seed_interrupted_empty_move(reg, phase=variant.removeprefix('resume-empty-'), monkeypatch=monkeypatch)
    else:
        assert not (reg.parent / 'mobile/mobile.sqlite3').exists()

    root = Path(main.__file__).resolve().parent
    holder = (
        'import sys\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'from pathlib import Path\n'
        'from storage.lock import MigrationFileLock, migration_lock_path_for\n'
        'with MigrationFileLock(migration_lock_path_for(Path(sys.argv[2])), timeout_seconds=0):\n'
        '    print("held", flush=True)\n'
        '    sys.stdin.readline()\n'
    )
    ordinary_start = (
        'import os, sys\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'import main\n'
        'from config.v2_config import V2Config\n'
        'from vibe import runtime\n'
        'runtime.acquire_service_instance_lock()\n'
        'try:\n'
        '    main.prepare_sqlite_state(V2Config.default())\n'
        '    runtime.mark_service_instance_started()\n'
        '    assert runtime.service_instance_started(os.getpid())\n'
        '    print("started", flush=True)\n'
        'finally:\n'
        '    runtime.release_service_instance_lock()\n'
    )
    env = _clean_env()
    with owned_process_group(
        [sys.executable, '-IB', '-c', holder, str(root), str(reg)],
        cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as lock:
        try:
            assert lock.stdout.readline().strip() == 'held'

            # Direct S23 lock paths must time out promptly instead of waiting without limit.
            direct_start = time.monotonic()
            with pytest.raises(MigrationLockTimeout):
                if variant == 'fresh-empty-move':
                    migrations.run_migrations(reg, move_empty=True)
                else:
                    empty.resume_empty(reg)
            assert_boundary_within_budget(
                time.monotonic() - direct_start,
                context=f's10[{variant}]:direct-lock-timeout',
            )

            # Service-start device boundary must return WAITING within the product budget.
            runtime.acquire_service_instance_lock()
            try:
                with measure_device_boundary(label=f's10[{variant}]:locked', record=True) as timing:
                    state = handoff.prepare_device_storage()
                timing.assert_within_budget(context=f's10[{variant}]:locked')
                assert state.state == 'waiting'
            finally:
                runtime.release_service_instance_lock()

            # Existing state stays intact and non-device lookups still answer while lock is held.
            with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
                if before_record is None:
                    assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
                    assert not (reg.parent / 'mobile/mobile.sqlite3').exists()
                else:
                    assert cut._phase(db) == before_record
                    if variant == 'resume-empty-sealed':
                        assert (reg.parent / 'mobile/mobile.sqlite3' / before_record['cut']).is_file()
            with ordinary_parent_open(reg) if before_record is None else nullcontext():
                with closing(SQLiteSessionsService(reg)) as sessions:
                    assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

            # Release the external lock holder and verify the real service start entry completes.
            assert lock.poll() is None
            assert reap_child(lock) == 0
            started = subprocess.run(
                [sys.executable, '-IB', '-c', ordinary_start, str(root)],
                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45,
            )
            assert started.returncode == 0, started.stderr
            assert 'started' in started.stdout.splitlines()
            with closing(SQLiteSessionsService(reg)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        finally:
            reap_child(lock)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'layout',
    ['quiet-health-file', 'released-phone'],
    ids=['s27-quiet-health-file-move-in-flight', 's27-released-phone-move-in-flight'],
)
def test_s27_page_server_answers_while_device_move_is_in_flight(tmp_path, monkeypatch, released_device_data, layout):
    """Paragraph e / S27: the device move does not hold ui-start.lock; the page answers while the move runs."""
    import main

    reg, _ = _seed_predecessor(tmp_path, monkeypatch)
    private = reg.parent / 'mobile/mobile.sqlite3'
    if layout == 'released-phone':
        released_device_data(reg, kind='health')
    else:
        with monkeypatch.context() as prior:
            prior.setattr(device_channel_release, 'SHIPS_V1', False)
            MobileStore(private)
    assert private.is_file()
    before = private.read_bytes()

    root = Path(main.__file__).resolve().parent
    prior_code = (
        'import sys\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'from vibe import runtime\n'
        'runtime.acquire_service_instance_lock()\n'
        'handle = runtime._SERVICE_INSTANCE_LOCK_HANDLE\n'
        'runtime._unlock_file(handle)\n'
        'handle.close()\n'
        'print("retired", flush=True)\n'
        'sys.stdin.readline()\n'
    )
    service_code = (
        'import json, os, sys\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'prior_pid = int(sys.argv[2])\n'
        'import main\n'
        'from config.v2_config import V2Config\n'
        'from tests.fixtures.device_test_helpers import measure_device_boundary\n'
        'from vibe import device_cutover_handoff as handoff, runtime\n'
        'handoff.processes.psutil.pids = lambda: [os.getpid(), prior_pid]\n'
        'real_drained = handoff._drained\n'
        'def observed_drained(previous, deadline, **kwargs):\n'
        '    print("in-move", flush=True)\n'
        '    sys.stdin.readline()\n'
        '    return real_drained(previous, deadline, **kwargs)\n'
        'handoff._drained = observed_drained\n'
        'try:\n'
        '    with measure_device_boundary() as timing:\n'
        '        with main._shipping_preparation() as prepare:\n'
        '            prepare(V2Config.load())\n'
        '    runtime.mark_service_instance_started()\n'
        '    assert runtime.service_instance_started(os.getpid())\n'
        '    print(json.dumps({\n'
        '        "state": prepare.device_storage.state,\n'
        '        "boundary_elapsed": timing.boundary_elapsed,\n'
        '        "budget": timing.budget,\n'
        '        "whole_elapsed": timing.whole_elapsed,\n'
        '    }), flush=True)\n'
        'finally:\n'
        '    if runtime.current_process_owns_service_instance():\n'
        '        runtime.release_service_instance_lock()\n'
    )
    env = _clean_env(root)
    ui_proc = None
    service_proc = None
    with owned_process_group(
        [sys.executable, '-IB', '-c', prior_code, str(root)],
        cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as prior_proc:
        try:
            assert prior_proc.stdout.readline().strip() == 'retired'
            posix = os.name != 'nt'
            service_proc = subprocess.Popen(
                [sys.executable, '-IB', '-c', service_code, str(root), str(prior_proc.pid)],
                cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=posix,
            )
            register_owned_process(service_proc, founded_group=posix)
            assert service_proc.stdout.readline().strip() == 'in-move'
            assert service_proc.poll() is None
            assert probe_lock_holder(migration_lock_path_for(reg)) == 'held'
            assert probe_lock_holder(paths.get_runtime_dir() / 'ui-start.lock') != 'held'

            port = _free_port()
            bind_result = tmp_path / 'ui-bind-result'
            ui_env = {**env, runtime._UI_BIND_RESULT_ENV: str(bind_result)}
            ui_proc = subprocess.Popen(
                runtime.ui_server_argv(sys.executable, '127.0.0.1', port),
                cwd=tmp_path, env=ui_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                start_new_session=posix,
            )
            register_owned_process(ui_proc, founded_group=posix)
            with monkeypatch.context() as bounded:
                bounded.setattr(runtime, 'SERVICE_SLOW_START_TIMEOUT_SECONDS', CHILD_READY_TIMEOUT_SECONDS)
                runtime._wait_for_ui_bind(ui_proc.pid, port, bind_result)
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=CHILD_READY_TIMEOUT_SECONDS) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode('utf-8'))['status'] == 'ok'
            # Order/state proof (R1/R3): page answered while the device move was still in flight.
            assert service_proc.poll() is None
            assert probe_lock_holder(migration_lock_path_for(reg)) == 'held'

            # communicate() sends EOF itself. On Python 3.12 it otherwise
            # attempts to flush a stream the test has already closed.
            out, err = service_proc.communicate(timeout=45)
            assert service_proc.returncode == 0, err
            result = json.loads(out.strip().splitlines()[-1])
            record_boundary_timing(
                label=f's10[s27-in-flight-{layout}]',
                state=result['state'],
                boundary_elapsed=result['boundary_elapsed'],
                budget=result['budget'],
                whole_elapsed=result['whole_elapsed'],
            )
            assert result['state'] == 'waiting'
            assert_boundary_within_budget(
                result['boundary_elapsed'],
                budget=result['budget'],
                whole_elapsed=result['whole_elapsed'],
                state=result['state'],
                context=f's10[s27-in-flight-{layout}]',
            )
            assert private.read_bytes() == before
            with closing(SQLiteSessionsService(reg)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        finally:
            _terminate(ui_proc)
            _terminate(service_proc)
            _terminate(prior_proc)


@pytest.mark.no_sqlite_template
def test_s27_quiet_home_moves_when_current_page_server_is_already_serving(tmp_path, monkeypatch):
    """Paragraph e / S27: a quiet home still moves without making the page wait, even beside the current page server."""
    import main

    reg, _ = _seed_predecessor(tmp_path, monkeypatch)
    private = reg.parent / 'mobile/mobile.sqlite3'
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        MobileStore(private)
    assert private.is_file()

    root = Path(main.__file__).resolve().parent
    service_code = (
        'import json, os, sys\n'
        'sys.path.insert(0, sys.argv[1])\n'
        'ui_pid = int(sys.argv[2])\n'
        'import main\n'
        'from config.v2_config import V2Config\n'
        'from tests.fixtures.device_test_helpers import measure_device_boundary\n'
        'from vibe import device_cutover_handoff as handoff, runtime\n'
        'handoff.processes.psutil.pids = lambda: [os.getpid(), ui_pid]\n'
        'try:\n'
        '    with measure_device_boundary() as timing:\n'
        '        with main._shipping_preparation() as prepare:\n'
        '            prepare(V2Config.load())\n'
        '    runtime.mark_service_instance_started()\n'
        '    assert runtime.service_instance_started(os.getpid())\n'
        '    print(json.dumps({\n'
        '        "state": prepare.device_storage.state,\n'
        '        "quiet": prepare.device_storage.quiet,\n'
        '        "boundary_elapsed": timing.boundary_elapsed,\n'
        '        "budget": timing.budget,\n'
        '        "whole_elapsed": timing.whole_elapsed,\n'
        '    }), flush=True)\n'
        'finally:\n'
        '    if runtime.current_process_owns_service_instance():\n'
        '        runtime.release_service_instance_lock()\n'
    )
    env = _clean_env(root)
    port = _free_port()
    bind_result = tmp_path / 'ui-bind-result'
    ui_env = {**env, runtime._UI_BIND_RESULT_ENV: str(bind_result)}
    with owned_process_group(
        runtime.ui_server_argv(sys.executable, '127.0.0.1', port),
        cwd=tmp_path, env=ui_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        close_stdin=False,
    ) as ui_proc:
        with monkeypatch.context() as bounded:
            bounded.setattr(runtime, 'SERVICE_SLOW_START_TIMEOUT_SECONDS', CHILD_READY_TIMEOUT_SECONDS)
            runtime._wait_for_ui_bind(ui_proc.pid, port, bind_result)
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=CHILD_READY_TIMEOUT_SECONDS) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode('utf-8'))['status'] == 'ok'

        def _run_attempt(attempt: int):
            run = subprocess.run(
                [sys.executable, '-IB', '-c', service_code, str(root), str(ui_proc.pid)],
                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45,
            )
            assert run.returncode == 0, run.stderr
            payload = json.loads(run.stdout.strip().splitlines()[-1])
            record_boundary_timing(
                label=f's10[s27-current-page][{attempt}]',
                state=payload['state'],
                boundary_elapsed=payload['boundary_elapsed'],
                budget=payload['budget'],
                whole_elapsed=payload['whole_elapsed'],
            )
            return payload, BoundaryMeasurement(
                budget=payload['budget'],
                boundary_elapsed=payload['boundary_elapsed'],
                whole_elapsed=payload['whole_elapsed'],
                state=payload['state'],
            )

        payload, _ = start_until_ready(
            _run_attempt,
            label='s10[s27-current-page]',
            registry=reg,
            private_path=private,
        )
        assert payload['state'] == 'ready'
        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
