"""The previous RC is an installed format, including its interrupted starts."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.test_device_health_release_compat import phone_env, source

RC1 = 'gh-v3.2.12rc1'
RC1_COMMIT = '9fa6a36faa4aa14722533ab80045738b3ccbad82'


@pytest.fixture(scope='module')
def rc1_code(tmp_path_factory):
    return source(RC1, tmp_path_factory.mktemp('device-rc1'), required_sha=RC1_COMMIT, product_only=True)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('stage', ['waiting', 'intermediate', 'paired', 'v3.2.11', 'gh-v3.2.11rc7'])
def test_tagged_home_starts_current_service_without_losing_released_days(tmp_path, monkeypatch, tagged_device_seed, rc1_code, stage):
    from config import paths
    from config.v2_config import V2Config
    import main as service
    from vibe import device_cutover_processes, runtime
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    home = tmp_path / 'home'
    instance = home / 'instance'
    shutil.copytree(tagged_device_seed('pair'), instance)
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    private = reg.parent / 'mobile/mobile.sqlite3'
    def rows(table):
        with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute(f'SELECT * FROM {table} ORDER BY device_id,day').fetchall()
    before = rows('health_days')
    assert len(before) == 1
    code = '''import os,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import main
from config.v2_config import V2Config
from vibe import runtime
assert Path(main.__file__).resolve().is_relative_to(Path(sys.argv[1]))
assert Path(os.environ['AVIBE_HOME']).parent==Path.cwd()
if sys.argv[2] in ('v3.2.11', 'gh-v3.2.11rc7'):
    runtime.acquire_service_instance_lock()
    main.prepare_sqlite_state(V2Config.load())
else:
    from vibe import device_cutover_handoff as h
    from storage import device_cutover as cut
    h.processes.psutil.pids=lambda: [os.getpid()]
    if sys.argv[2]=='waiting':
        def unavailable(**kwargs): raise h.processes.CoverageUnknown()
        h.processes.discover=unavailable
    elif sys.argv[2]=='intermediate':
        cut.verify_sealed_source=lambda **kwargs: os._exit(71)
    with main._shipping_preparation() as prepare: prepare(V2Config.load())
    assert bool(getattr(prepare,'device_staged_generation',None)) == (sys.argv[2]=='paired')
    if sys.argv[2] == 'waiting':
        # rc1 derives both its deferral and its update hold from this home;
        # a hand-authored JSON blob would not exercise the released gate.
        from vibe.device_update_hold import update_hold
        assert h.local_status()['reason'] == 'coverage_unknown'
        assert update_hold()['reason'] == 'coverage_unknown'
runtime.mark_service_instance_started()
assert runtime.service_instance_started(os.getpid())
runtime.release_service_instance_lock()
'''
    tree = source(stage, tmp_path/'prior', product_only=True) if stage.startswith(('v','gh-')) else rc1_code
    old = subprocess.run([sys.executable, '-IB', '-c', code, str(tree), stage], cwd=home, env=env, timeout=45)
    assert old.returncode == (71 if stage == 'intermediate' else 0)
    def assert_historical_origin():
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone() is None

    assert_historical_origin()
    with closing(sqlite3.connect(reg.as_uri()+'?mode=ro', uri=True)) as db:
        stamp = db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
        receipt = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
    if stage in ('paired','intermediate'):
        assert stamp == '20261201_0107' and json.loads(receipt[0])['phase'] == ('paired' if stage=='paired' else 'main')
    else:
        assert stamp == '20261201_0106' and receipt is None
        if stage == 'waiting':
            assert json.loads((instance/'runtime/device-handoff.json').read_text())['reason'] == 'coverage_unknown'
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    ordinary_prepare = service.prepare_sqlite_state
    def check_ordinary_upgrade(config):
        result = ordinary_prepare(config)
        # Check before the optional worker: it can consume a newborn marker,
        # so a post-start assertion alone would not detect misclassification.
        assert_historical_origin()
        return result
    monkeypatch.setattr(service, 'prepare_sqlite_state', check_ordinary_upgrade)
    try:
        with service._shipping_preparation() as prepare:
            prepare(V2Config.load())
        assert prepare.device_storage.state == 'ready'
        assert prepare.device_staged_generation
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('absent') == RESERVATION_ABSENT
        assert rows('device_private_health_days') == before
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
