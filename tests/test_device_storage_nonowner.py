"""The CLI on PATH is not necessarily the build serving the home."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.fixtures.device_test_helpers import CHILD_READY_TIMEOUT_SECONDS, reap_child
from tests.test_device_health_release_compat import phone_env, source


@pytest.mark.no_sqlite_template
def test_new_cli_reads_beside_a_released_service_without_moving_its_registry(tmp_path):
    tree = source('v3.2.11', tmp_path / 'released', product_only=True)
    root = Path(__file__).resolve().parents[1]
    home = tmp_path / 'home'
    home.mkdir()
    env = phone_env(home)
    ready = home / 'old-ready'
    reg = Path(env['AVIBE_HOME']) / 'state/vibe.sqlite'
    old_program = '''import os,sys
from contextlib import closing
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import main
from config import paths
from config.v2_config import V2Config
from vibe import runtime
assert Path(main.__file__).resolve().parent == Path(sys.argv[1])
assert paths.get_sqlite_state_path().resolve().is_relative_to(Path.cwd())
config = V2Config.default()
config.save()
runtime.acquire_service_instance_lock()
try:
    main.prepare_sqlite_state(config)
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(os.getpid())
    Path('old-ready').touch()
    assert input() == 'lookup'
    from storage.sessions_service import SQLiteSessionsService, RESERVATION_ABSENT
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as s:
        assert s.classify_reserved_agent_session('absent') == RESERVATION_ABSENT
    print('cold lookup answered', flush=True)
finally:
    runtime.release_service_instance_lock()
'''
    new_cli = '''import sys
from pathlib import Path
root = sys.argv.pop(1)
sys.path.insert(0,root)
from vibe import cli
assert Path(cli.__file__).resolve().parents[1] == Path(root)
cli.main()
'''
    with subprocess.Popen([sys.executable, '-IB', '-c', old_program, str(tree)], cwd=home, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as old:
        try:
            deadline = time.monotonic() + CHILD_READY_TIMEOUT_SECONDS
            while not ready.exists():
                assert old.poll() is None and time.monotonic() < deadline, 'released service did not reach READY'
                time.sleep(.05)
            with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
                def snapshot():
                    return (db.execute('SELECT version_num FROM alembic_version').fetchall(),
                            db.execute('PRAGMA schema_version').fetchone(),
                            db.execute("SELECT key,value_json FROM state_meta WHERE key LIKE 'device.storage.%' "
                                       "OR key LIKE '%compatibility_epoch%' ORDER BY key").fetchall())
                before = snapshot()
                assert before[0] == [('20261201_0106',)]
                from tests.fixtures.registry_positions import parent_missing_application_schema
                pending = parent_missing_application_schema(reg)
                for args, kind in [(['data', 'query', '--sql', 'SELECT 1 AS ok'], 'data_query'),
                                   (['session', 'list'], 'agent_sessions'), (['status'], 'service_status')]:
                    run = subprocess.run([sys.executable, '-IB', '-c', new_cli, str(root), *args], cwd=home,
                                         env=env, capture_output=True, text=True, timeout=20)
                    if pending and kind in ('data_query', 'agent_sessions'):
                        assert (run.returncode, run.stdout) == (1, ''), (kind, run.stderr)
                        error = json.loads(run.stderr)
                        assert (error['ok'], error['kind'], error['code'], error['execution']) == (
                            False, 'error', 'service_update_pending', 'not_executed')
                    else:
                        assert run.returncode == 0, (run.stdout, run.stderr)
                        result = json.loads(run.stdout)
                        assert result['ok'] and result['kind'] == kind
                    assert snapshot() == before
            out, _ = old.communicate('lookup\n', timeout=15)
            assert old.returncode == 0 and 'cold lookup answered' in out
        finally:
            reap_child(old)
