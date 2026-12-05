"""Clear repairs only this registry's sealed device objects before reporting success."""
from contextlib import closing
import sqlite3

import httpx
import pytest

from storage import device_cutover as cut
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.test_device_storage_situation_04_interrupted_move import _advance_main_to_uninspected, _init_precut_home
from tests.test_device_storage_situation_05_moved_home_bad_device_side import _cold_start
from vibe import runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('damage', ['missing', 'view', 'wrong-columns', 'shared-reference'])
def test_clear_damaged_sealed_schedule_restages_after_restart(tmp_path, monkeypatch, released_device_data, damage):
    cfg, registry, private = _init_precut_home(tmp_path, monkeypatch, released_device_data)
    _advance_main_to_uninspected(cfg, registry)
    name = cut.PREFIX + cut.MAIN_TABLES[0]
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute(f'DROP TABLE {name}')
        db.execute('CREATE TABLE untouched_fixture(value TEXT)')
        db.execute("INSERT INTO untouched_fixture VALUES ('not device data')")
        if damage == 'view':
            db.execute(f'CREATE VIEW {name} AS SELECT * FROM untouched_fixture')
        elif damage in ('wrong-columns', 'shared-reference'):
            db.execute(f'CREATE TABLE {name}(wrong TEXT PRIMARY KEY)')
            if damage == 'shared-reference':
                db.execute(f'CREATE TABLE independent(child TEXT REFERENCES {name}(wrong) ON DELETE CASCADE)')
                db.execute(f"INSERT INTO {name} VALUES('keep')")
                db.execute("INSERT INTO independent VALUES('keep')")
    try:
        prepare, _ = _cold_start(cfg)
        assert prepare.device_storage.state == 'unusable' and private.exists()
        runtime.mark_service_instance_started()
        with serving_prepared_origin(monkeypatch, prepare) as (origin, _), httpx.Client(base_url=origin, trust_env=False) as client:
            token = client.get('/api/csrf-token').json()['csrf_token']
            reply = client.post('/api/devices/storage/clear', json={}, headers={'Origin': origin, 'X-Vibe-CSRF-Token': token})
            if damage == 'shared-reference':
                assert reply.status_code == 503 and private.exists()
                with closing(sqlite3.connect(registry)) as db:
                    assert db.execute('SELECT child FROM independent').fetchall() == [('keep',)]
                    assert db.execute(f'SELECT wrong FROM {name}').fetchall() == [('keep',)]
                return
            assert reply.status_code == 200, reply.text
            assert reply.json() == {'ok': True, 'purged': True}
            assert client.get('/api/devices').json()['device_storage']['state'] == 'waiting'
        runtime.release_service_instance_lock()
        if damage == 'missing':
            # A second, independent failure after erase is not the old answer.
            # Without the new diagnosis this POST would wrongly return 409.
            private.parent.mkdir(exist_ok=True)
            private.write_bytes(b'new private file is not a database')
            failed, _ = _cold_start(cfg)
            assert failed.device_storage.state == 'unusable'
            runtime.mark_service_instance_started()
            with serving_prepared_origin(monkeypatch, failed) as (origin, _), httpx.Client(base_url=origin, trust_env=False) as client:
                page = client.get('/api/devices').json()
                assert page['device_storage']['state'] == 'unusable'
                action = page['device_clear_action']
                assert action == {'method': 'POST', 'path': '/api/devices/storage/clear'}
                token = client.get('/api/csrf-token').json()['csrf_token']
                reply = client.post(action['path'], json={}, headers={'Origin': origin, 'X-Vibe-CSRF-Token': token})
                assert reply.status_code == 200 and not private.exists()
            runtime.release_service_instance_lock()
        restarted, _ = _cold_start(cfg)
        assert restarted.device_storage.state == 'ready'
        assert restarted.device_staged_generation
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute('SELECT * FROM untouched_fixture').fetchall() == [('not device data',)]
            for table in cut.MAIN_TABLES:
                assert db.execute('SELECT type FROM sqlite_schema WHERE name=?', (cut.PREFIX + table,)).fetchone() == ('table',)
                assert not db.execute(f'SELECT 1 FROM {cut.PREFIX}{table} LIMIT 1').fetchone()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
