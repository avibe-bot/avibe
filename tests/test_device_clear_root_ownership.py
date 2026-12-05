"""The whole-device Clear route must not erase unowned or replacement entries."""
from contextlib import closing
import os
import sqlite3

import httpx
import pytest

from storage import device_cutover as cut, device_detach as detach, device_pool_erase as pool
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.test_device_storage_situation_04_interrupted_move import _advance_main_to_uninspected, _init_precut_home
from tests.test_device_storage_situation_05_moved_home_bad_device_side import _cold_start
from vibe import runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['external-root', 'two-roots', 'rename-denied', 'after-rename'])
def test_clear_requires_owned_root_and_replays_exact_detach(tmp_path, monkeypatch, released_device_data, layout):
    cfg, registry, private = _init_precut_home(tmp_path, monkeypatch, released_device_data)
    _advance_main_to_uninspected(cfg, registry)
    outside = tmp_path/'separate-owner'
    outside.mkdir()
    private.write_bytes(b'broken original Health bytes')
    foreign = outside/'mobile/mobile.sqlite3'
    if layout == 'external-root':
        private.parent.rename(foreign.parent)
        private.parent.symlink_to(foreign.parent, target_is_directory=True)
    else:
        foreign.parent.mkdir()
        foreign.write_bytes(b'other owner')
    if layout == 'two-roots':
        physical = outside/'registry.sqlite'
        registry.rename(physical)
        registry.symlink_to(physical)
    before = private.read_bytes(), foreign.read_bytes()
    def rows():
        with closing(sqlite3.connect(registry.as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            return cut._phase(db), db.execute('SELECT * FROM device_health_links ORDER BY 1').fetchall()
    initial = rows()
    try:
        prepare, _ = _cold_start(cfg)
        assert prepare.device_storage.state == 'unusable'
        runtime.mark_service_instance_started()
        with serving_prepared_origin(monkeypatch, prepare) as (origin, _), httpx.Client(base_url=origin, trust_env=False) as client:
            token = client.get('/api/csrf-token').json()['csrf_token']
            def clear():
                return client.post('/api/devices/storage/clear', json={}, headers={'Origin': origin,'X-Vibe-CSRF-Token': token})
            with monkeypatch.context() as fault:
                if layout in ('rename-denied', 'after-rename'):
                    rename = detach.rename_exclusive
                    def interrupt(src, dst):
                        assert src == private.parent.resolve()
                        if layout == 'after-rename':
                            rename(src, dst)
                        raise PermissionError('fixture: interrupted detach')
                    fault.setattr(detach, 'rename_exclusive', interrupt)
                result = clear()
            assert result.status_code == 503 and result.json()['error'] == 'private_storage_unavailable', result.text
            assert rows() == initial and foreign.read_bytes() == before[1]
            if layout != 'after-rename':
                assert private.read_bytes() == before[0]
                assert not list(registry.parent.glob('.device-retired-*'))
                if layout == 'external-root':
                    assert private.parent.is_symlink()
                return
            retired, = registry.parent.glob('.device-retired-*')
            assert not os.path.lexists(private.parent) and (retired/private.name).read_bytes() == before[0]
            with closing(sqlite3.connect(registry)) as db:
                assert db.execute('SELECT 1 FROM state_meta WHERE key=?',(pool.INTENT,)).fetchone()
            assert clear().json() == {'ok': True, 'purged': True}
            assert not retired.exists() and not private.parent.exists() and foreign.read_bytes() == before[1]
        runtime.release_service_instance_lock()
        restarted, _ = _cold_start(cfg)
        assert restarted.device_storage.state == 'ready' and restarted.device_staged_generation
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
