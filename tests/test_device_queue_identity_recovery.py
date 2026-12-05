"""A stored queue mismatch permits recovery; an inconclusive read never does."""
from contextlib import closing, contextmanager
import json
import os
import subprocess
import sqlite3

import httpx
import pytest

from config.v2_config import V2Config
from storage import device_cutover as cut, device_request_store as queue
from storage.background import SQLiteBackgroundTaskStore
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.test_device_storage_situation_05_moved_home_bad_device_side import _cold_start
from vibe import device_cutover_processes, device_cutover_handoff as handoff, runtime


KEY = 'device_channel_queue_incarnation_v1'


def _inject_queue_read(monkeypatch, path, identity, witness, case):
    """Intercept only this pytest home's isolated verifier, once, at its real queue check."""
    launch = subprocess.Popen
    code = f'''
import errno, sqlite3
from contextlib import closing
from pathlib import Path
from storage import device_request_store as q
from core.mobile_health_contract import MobileError
original = q.require_incarnation
def read(db, expected):
    if Path({str(witness)!r}).exists():
        return original(db, expected)
    assert expected == {identity!r}
    if {case!r} == 'io-error':
        Path({str(witness)!r}).touch()
        raise OSError(errno.EIO, 'fixture device read failed')
    try:
        original(db, expected)
    except MobileError:
        with closing(sqlite3.connect({str(path)!r}, timeout=0)) as other, other:
            if {case!r} == 'changing-table':
                other.execute('ALTER TABLE held_pushes RENAME TO channel_pushes')
            else:
                assert other.execute('UPDATE channel_identity SET incarnation=? WHERE singleton=1', (expected,)).rowcount == 1
        Path({str(witness)!r}).touch()
        raise
q.require_incarnation = read
'''
    def popen(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[1:3] == ['-IB','-c'] and 'from vibe.device_cutover_handoff import _worker;' in argv[3]:
            argv = list(argv)
            argv[3] = argv[3].replace('from vibe.device_cutover_handoff import _worker;', code + '\nfrom vibe.device_cutover_handoff import _worker;')
        return launch(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', popen)


@contextmanager
def _start(cfg, main, task_name):
    try:
        prepare, _ = _cold_start(cfg)
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        with closing(SQLiteBackgroundTaskStore(main)) as tasks:
            assert tasks.upsert_scheduled_task(dict(id='identity-control', name=task_name, schedule_type='at',
                run_at='2099-01-01T00:00:00Z', timezone='UTC', enabled=False,
                created_at='2026-01-01T00:00:00Z', updated_at='2026-01-01T00:00:00Z'))
            assert tasks.get_scheduled_task('identity-control')['name'] == task_name
        yield prepare
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('case', ['missing', 'different', 'missing-identity-table', 'missing-other-table',
                                  'locked', 'locked-table', 'changing', 'changing-table', 'io-error', 'matching'])
def test_paired_start_queue_identity_and_recovery(tmp_path, monkeypatch, moved_device_source, case):
    source = moved_device_source
    assert source.private.is_relative_to(tmp_path) and source.main.is_relative_to(tmp_path)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = V2Config.load()
    identity = queue.install(source.mobile_store())
    with closing(sqlite3.connect(source.main)) as reg, reg:
        reg.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)',
                    (KEY, json.dumps(identity)))
    damaged = case in ('missing', 'different', 'missing-identity-table', 'missing-other-table')
    locked = case in ('locked', 'locked-table')
    injected = case in ('changing', 'changing-table', 'io-error')
    token = tmp_path / 'queue-read-observed'
    with closing(sqlite3.connect(source.private)) as db:
        assert db.execute('SELECT incarnation FROM channel_identity WHERE singleton=1').fetchone() == (identity,)
        if case == 'missing':
            db.execute('DELETE FROM channel_identity WHERE singleton=1')
        elif case in ('different', 'changing'):
            different = ('0' if identity[0] != '0' else '1') + identity[1:]
            db.execute('UPDATE channel_identity SET incarnation=?', (different,))
        elif case == 'missing-identity-table':
            db.execute('DROP TABLE channel_identity')
        elif case == 'missing-other-table':
            db.execute('DROP TABLE channel_pushes')
        elif case in ('locked-table', 'changing-table'):
            db.execute('ALTER TABLE channel_pushes RENAME TO held_pushes')
        db.commit()
        if case in ('changing', 'changing-table'):
            assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        if locked:
            db.execute('BEGIN EXCLUSIVE')
        if injected:
            _inject_queue_read(monkeypatch, source.private, identity, token, case)
        with _start(cfg, source.main, 'first') as prepare:
            state = 'unusable' if damaged else 'ready' if case == 'matching' else 'waiting'
            if injected:
                assert token.is_file()  # Waiting before the injected read is not a pass.
            assert prepare.device_storage.state == state
            assert bool(getattr(prepare, 'device_staged_generation', None)) == (state == 'ready')
            with closing(sqlite3.connect(source.main)) as reg:
                assert reg.execute('SELECT value_json FROM state_meta WHERE key=?', (handoff.UNUSABLE_KEY,)).fetchall() == (
                    [('true',)] if damaged else [])
            # Close the fixture handle before Clear, including on Windows.
            if not locked:
                db.close()
            with serving_prepared_origin(monkeypatch, prepare) as (origin, _), httpx.Client(base_url=origin, trust_env=False) as client:
                page = client.get('/api/devices').json()
                assert page['device_storage']['state'] == state
                action = page['device_clear_action']
                if damaged:
                    assert action == {'method': 'POST', 'path': '/api/devices/storage/clear'}
                    token = client.get('/api/csrf-token').json()['csrf_token']
                    response = client.post(action['path'], json={}, headers={'Origin': origin, 'X-Vibe-CSRF-Token': token})
                    assert response.status_code == 200 and response.json()['purged']
                elif state == 'waiting':
                    assert action is None
        if case == 'locked-table':
            # The missing table was committed before the lock. Restore it before retry.
            db.execute('ALTER TABLE held_pushes RENAME TO channel_pushes')
            db.commit()
    with _start(cfg, source.main, 'restart') as restarted:
        assert restarted.device_storage.state == 'ready' and restarted.device_staged_generation
        with closing(sqlite3.connect(source.main)) as reg:
            reg.execute('BEGIN')
            assert not reg.execute('SELECT 1 FROM state_meta WHERE key=?', (handoff.UNUSABLE_KEY,)).fetchone()
            assert (cut.open_paired_source(reg).existing_store() is None) == damaged
