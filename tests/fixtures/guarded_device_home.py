"""Arrange released device data without running candidate startup or changing its flag."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys


def write_released(tree, registry, kind):
    sys.path.insert(0, str(tree))
    from storage import mobile_store
    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    if kind == 'health':
        mobile_store.MobileStore(registry.parent / 'mobile' / 'mobile.sqlite3')
        return
    assert kind == 'alarm'
    from config import paths
    from storage import system_schedule_service
    from storage.importer import ensure_sqlite_state
    from storage.sessions_service import SQLiteSessionsService
    assert paths.get_sqlite_state_path() == registry
    ensure_sqlite_state()
    with closing(SQLiteSessionsService(registry)) as sessions:
        sid = sessions.reserve_standalone_agent_session(agent_backend='codex', session_anchor='guarded-alarm')
    now = datetime.now(timezone.utc)
    system_schedule_service.create_operation(session_id=sid, instance_id='instance', operation_id='guarded-alarm',
        kind='alarm', title='Test alarm', time_zone='UTC', fire_at=(now + timedelta(days=1)).isoformat(), now=now)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT operation_id FROM system_schedule_operations').fetchall() == [('guarded-alarm',)]


if __name__ == '__main__':
    write_released(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
    sys.exit(0)

import pytest

from config import paths
from tests.test_device_health_release_compat import ROOT, phone_env, source


@pytest.fixture(scope='session')
def guarded_release_tree(tmp_path_factory):
    # These are guarded-path assertions, not optional historical controls.
    tag = 'v3.2.10'
    subprocess.run(['git', 'cat-file', '-e', tag + '^{commit}'], cwd=ROOT, check=True)
    return source(tag, tmp_path_factory.mktemp('guarded-device-writer'))


@pytest.fixture
def released_device_data(guarded_release_tree, tmp_path):
    def seed(registry=None, *, kind='health'):
        registry = paths.get_sqlite_state_path() if registry is None else registry
        assert registry.resolve().is_relative_to(tmp_path.resolve())
        private = registry.parent / 'mobile' / 'mobile.sqlite3'
        home = tmp_path / 'released-device-writer-home'
        home.mkdir(mode=0o700)
        env = phone_env(home)
        if kind == 'alarm':
            assert registry.name == 'vibe.sqlite' and registry.parent.name == 'state'
            env['AVIBE_HOME'] = str(registry.parent.parent)
        subprocess.run([sys.executable, '-IB', __file__, str(guarded_release_tree), str(registry), kind],
                       cwd=home, env=env, check=True, timeout=60)
        if kind == 'health':
            assert private.is_file()
    return seed
