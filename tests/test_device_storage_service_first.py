"""Device start is optional; the ordinary registry repair/validation owner is not."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import measure_device_boundary, reap_child
from vibe import device_cutover_handoff as handoff, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('devices', [False, True], ids=['no-device-control', 'released-phone'])
def test_main_migration_lock_wait_is_ordinary_with_and_without_devices(tmp_path, monkeypatch, released_device_data, devices):
    """The optional probe yields under a held lock; the same ordinary preparation resumes in both cases."""
    import main
    from core import device_channel_release
    from storage.importer import repair_sqlite_state

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    cfg = V2Config.default()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    if devices:
        released_device_data()
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    private = reg.parent / 'mobile/mobile.sqlite3'
    assert private.exists() is devices
    before = private.read_bytes() if devices else None
    root = Path(main.__file__).resolve().parent
    holder = '''import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from storage.lock import MigrationFileLock, migration_lock_path_for
with MigrationFileLock(migration_lock_path_for(Path(sys.argv[2])), timeout_seconds=0):
    print('held', flush=True)
    sys.stdin.readline()
'''
    # Use separate processes: acquiring one's own thread's re-entrant lock
    # would exercise neither the OS lock nor the ordinary startup wait.
    ordinary = '''import sys
sys.path.insert(0, sys.argv[1])
from config.v2_config import V2Config
import main
from vibe import runtime
from storage.lock import MigrationFileLock
acquire = MigrationFileLock.acquire
def observed(self):
    print('ordinary acquire', flush=True)
    return acquire(self)
MigrationFileLock.acquire = observed
runtime.acquire_service_instance_lock()
try:
    main.prepare_sqlite_state(V2Config.default())
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(__import__('os').getpid())
    print('ready', flush=True)
finally:
    runtime.release_service_instance_lock()
'''
    env = {key: os.environ[key] for key in ('HOME','AVIBE_HOME','PATH','SYSTEMROOT','TMPDIR') if key in os.environ}
    with subprocess.Popen([sys.executable, '-IB', '-c', holder, str(root), str(reg)], cwd=tmp_path,
                          env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as lock:
        try:
            assert lock.stdout.readline().strip() == 'held'
            runtime.acquire_service_instance_lock()
            try:
                with measure_device_boundary(label=f'service_first[devices={devices}]') as timing:
                    assert handoff.prepare_device_storage().state == 'waiting'
                timing.assert_within_budget(context=f'service_first[devices={devices}]')
            finally:
                runtime.release_service_instance_lock()
            assert lock.poll() is None
            with subprocess.Popen([sys.executable, '-IB', '-c', ordinary, str(root)], cwd=tmp_path,
                                  env=env, stdout=subprocess.PIPE, text=True) as preparation:
                try:
                    assert preparation.stdout.readline().strip() == 'ordinary acquire'
                    with pytest.raises(subprocess.TimeoutExpired):
                        preparation.wait(timeout=.25)
                    assert reap_child(lock) == 0
                    out, _ = preparation.communicate(timeout=45)
                    assert preparation.returncode == 0 and 'ready' in out.splitlines()
                finally:
                    reap_child(preparation, close_stdin=False)
            with closing(SQLiteSessionsService(reg)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            if devices:
                assert before == private.read_bytes()
        finally:
            reap_child(lock)
