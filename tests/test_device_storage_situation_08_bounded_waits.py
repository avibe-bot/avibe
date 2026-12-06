"""Situation 08 (S12, S13): device-storage waits stay within the 10-second start budget.

Contract: service-first-pr-brief.md paragraph e (and paragraph b for S12/S13):
- One wall-clock budget of 10 seconds for everything device storage adds to a start;
  when it is spent the boundary returns 'waiting', old private bytes stay untouched,
  and the service starts and serves ordinary non-device requests.
- S27 (the device move holding the page's ui-start.lock gate) is removed, so a held
  runtime/ui-start.lock adds no 5-second wait and does not block the move.
"""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from storage.lock import migration_lock_path_for
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import (
    measure_device_boundary,
    reap_child,
    register_owned_process,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.reap_processes


_PRIOR_SERVICE_SCRIPT = """import sys
sys.path.insert(0, sys.argv[1])
from vibe import runtime
runtime.acquire_service_instance_lock()
handle = runtime._SERVICE_INSTANCE_LOCK_HANDLE
runtime._SERVICE_INSTANCE_LOCK_HANDLE = None
runtime._SERVICE_INSTANCE_LOCK_OWNER_PID = None
runtime._unlock_file(handle)
handle.close()
print('ready', flush=True)
sys.stdin.readline()
"""

_PRIOR_UI_SCRIPT = """from vibe.ui_server import run_ui_server
import sys
print('ready', flush=True)
sys.stdin.readline()
sys.exit(0)
run_ui_server('127.0.0.1', 0)
"""

_LOCK_HOLDER_SCRIPT = """import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from storage.lock import MigrationFileLock
if sys.argv[3] == 'deferred':
    assert sys.stdin.readline().strip() == 'lock'
with MigrationFileLock(Path(sys.argv[2]), timeout_seconds=0):
    print('held', flush=True)
    sys.stdin.readline()
"""


def _stop_child(proc: subprocess.Popen[str]) -> None:
    reap_child(proc)


def _spawn_contender(variant: str, *, root: Path, home: Path, reg: Path, tmp_path: Path) -> subprocess.Popen[str]:
    env = {key: os.environ[key] for key in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env['AVIBE_HOME'] = str(home)
    if variant == 's12-older-service':
        cmd = [sys.executable, '-IB', '-c', _PRIOR_SERVICE_SCRIPT, str(root)]
        expected_line = 'ready'
    elif variant == 's12-older-ui':
        cmd = [sys.executable, '-B', '-c', _PRIOR_UI_SCRIPT]
        env = {**env, 'PYTHONPATH': str(root)}
        expected_line = 'ready'
    elif variant == 's13-ui-start-lock':
        lock_path = paths.get_runtime_dir() / 'ui-start.lock'
        cmd = [sys.executable, '-IB', '-c', _LOCK_HOLDER_SCRIPT, str(root), str(lock_path), 'immediate']
        expected_line = 'held'
    else:
        assert variant == 's13-migration-lock'
        lock_path = migration_lock_path_for(reg)
        cmd = [sys.executable, '-IB', '-c', _LOCK_HOLDER_SCRIPT, str(root), str(lock_path), 'deferred']
        expected_line = None

    posix = os.name != 'nt'
    proc = subprocess.Popen(
        cmd,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    if expected_line is not None:
        try:
            assert proc.stdout.readline().strip() == expected_line
        except BaseException:
            _stop_child(proc)
            raise
    return proc


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    ('variant', 'expected_state'),
    [
        ('s12-older-service', 'waiting'),
        ('s12-older-ui', 'waiting'),
        ('s13-ui-start-lock', 'ready'),
        ('s13-migration-lock', 'waiting'),
    ],
    ids=['s12-older-service', 's12-older-ui', 's13-ui-start-lock', 's13-migration-lock'],
)
def test_bounded_waits_for_prior_process_and_locks(
    tmp_path, monkeypatch, released_device_data, variant, expected_state,
):
    """Verify paragraph e (S12, S13): device-storage waits never block service start beyond 10 s.

    - s12-older-service (S12, paragraph e): a retiring same-home service process stays alive past
      the 10 s budget -> boundary returns 'waiting' within 10 s, old private bytes untouched.
    - s12-older-ui (S12, paragraph e): an older same-home UI process (without current-build page
      publication) is alive -> boundary returns 'waiting' within 10 s, old private bytes untouched.
    - s13-ui-start-lock (S13, paragraph e): another process holds runtime/ui-start.lock -> S27's
      UI start gate was removed from the device move, so no 5 s wait occurs and the move finishes
      'ready' within 10 s.
    - s13-migration-lock (S13, paragraph e / b): another process holds state/migration.lock when
      the device-storage boundary runs -> yields without a 15 s wait, returns 'waiting' within
      10 s, old private bytes untouched.
    """
    import main

    home = tmp_path / 'instance'
    assert home.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.setenv('AVIBE_HOME', str(home))
    cfg = V2Config.default()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())

    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data()

    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    private = reg.parent / 'mobile' / 'mobile.sqlite3'
    assert private.is_file()
    before = private.read_bytes()

    root = Path(main.__file__).resolve().parent
    contender = _spawn_contender(variant, root=root, home=home, reg=reg, tmp_path=tmp_path)
    try:
        # Isolate process enumeration to this test's processes only; never inspect host processes.
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), contender.pid])
        if variant == 's12-older-service':
            assert {g.pid for g in handoff.previous_service()} == {contender.pid}
        elif variant == 's12-older-ui':
            birth = runtime.process_start_token(contender.pid)
            assert birth
            discovered = handoff.processes.discover(retained=set(), recorded=set())
            assert discovered == {handoff.processes.Generation(contender.pid, birth, 'ui')}

        real_prepare_sqlite = main.prepare_sqlite_state

        def observe_sqlite_done(config):
            report = real_prepare_sqlite(config)
            if variant == 's13-migration-lock':
                contender.stdin.write('lock\n')
                contender.stdin.flush()
                assert contender.stdout.readline().strip() == 'held'
            return report

        monkeypatch.setattr(main, 'prepare_sqlite_state', observe_sqlite_done)

        if expected_state == 'ready':
            def _run_ready_attempt(attempt: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f's08[{variant}][{attempt}]', record=True) as timing:
                    with main._shipping_preparation() as prepare:
                        prepare(cfg)
                runtime.mark_service_instance_started()
                return prepare, timing

            def _check_waiting(prepare, _timing, _attempt):
                assert runtime.service_instance_started(os.getpid())
                assert not getattr(prepare, 'device_staged_generation', None)
                runtime.release_service_instance_lock()

            prepare, _ = start_until_ready(
                _run_ready_attempt,
                label=f's08[{variant}]',
                registry=reg,
                private_path=private,
                on_budget_exhausted=_check_waiting,
            )
        else:
            with measure_device_boundary(label=f's08[{variant}]', record=True) as timing:
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            runtime.mark_service_instance_started()
            timing.assert_within_budget(context=f's08[{variant}]')

        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == expected_state
        assert not prepare.device_storage.quiet
        assert contender.poll() is None

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

        if expected_state == 'waiting':
            assert not getattr(prepare, 'device_staged_generation', None)
            assert private.read_bytes() == before
        else:
            assert getattr(prepare, 'device_staged_generation', None)
            with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT count(*) FROM device_private_devices').fetchone() == (1,)
    finally:
        _stop_child(contender)
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    if variant == 's12-older-service':
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (handoff.UNUSABLE_KEY,)).fetchone() is None
        try:
            with measure_device_boundary(label='s08[retired-service]') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            timing.assert_within_budget()
            assert prepare.device_storage.state == 'ready'
        finally:
            runtime.release_service_instance_lock()
