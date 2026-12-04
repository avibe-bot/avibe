"""Capture Devices HTTP and CLI input from the same live controller on a disposable home."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from storage.lock import MigrationFileLock
from tests.fixtures.device_serving_origin import serving_prepared_origin
from vibe import cli, device_cutover_processes, runtime

ANSWERS = Path(__file__).parent / 'fixtures/device_storage/answers.json'


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('case', ['ready', 'waiting', 'unusable', 'reset_pending'])
def test_device_storage_answers(tmp_path, monkeypatch, released_device_data, case):
    import main
    from core import device_channel_release
    from core.handlers import devices
    from storage.importer import repair_sqlite_state
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
    from vibe import binding_admission, binding_reset

    state = 'unusable' if case == 'reset_pending' else case

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(include_counts=False)
    released_device_data()
    reg = paths.get_sqlite_state_path()
    private = paths.get_mobile_sqlite_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve()) and private.resolve().is_relative_to(tmp_path.resolve())
    with closing(sqlite3.connect(private)) as db:
        old_links = db.execute('SELECT id FROM devices').fetchall()
    if state == 'unusable':
        private.write_bytes(b'not a Health database')
    original = private.read_bytes()
    with ExitStack() as stack:
        if state == 'waiting':
            stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
        stack.callback(runtime.release_service_instance_lock)
        with main._shipping_preparation() as prepare:
            prepare(cfg)
        assert prepare.device_storage.state == state
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        if state != 'ready':
            assert private.read_bytes() == original
        else:
            with closing(sqlite3.connect(private)) as db:
                assert db.execute('SELECT id FROM device_private_devices').fetchall() == old_links
        if case == 'reset_pending':
            from config.v2_config import config_file_lock
            with binding_admission.admitted('reset'), config_file_lock():
                binding_reset._seal(cfg)
        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        with httpx.Client(base_url=origin, trust_env=False) as browser:
            pages = {}
            for lang in ('en','zh'):
                reply = browser.get('/api/devices', headers={'Accept-Language': lang})
                assert reply.status_code == 200, reply.text
                page = reply.json()
                assert page['device_storage'] == prepare.device_storage.localized(lang)
                # Machine-specific values are not interface fixtures.
                for row in page['mine']:
                    if row['id'] == 'host':
                        row.update(display_name='Fixture host', app_version='fixture')
                pages[lang] = page
        listing = devices.list_devices(devices.invocation())
        status = json.loads(cli._render_status())
        assert listing['device_storage'] == status['device_storage'] == pages['en']['device_storage']
        assert all(row['kind']=='host' for row in listing['devices'])
        listing['devices'][0]['name'] = 'Fixture host'
        # Exclude OS diagnostics and normalize the dynamically assigned process id.
        status = {k: status[k] for k in ('state','running','device_storage')}
        answer = {'devices_page':pages, 'device_list':listing, 'status':status}
        if case == 'reset_pending':
            assert listing['device_storage'] == {'state': 'unusable'}
            assert all('next' not in page['device_storage'] for page in pages.values())
        assert answer == json.loads(ANSWERS.read_text(encoding='utf-8'))[case]

        # The page's offer is not authority. A direct POST must independently
        # establish the same state and may never destroy a healthy pairing.
        with httpx.Client(base_url=origin, trust_env=False) as browser:
            token = browser.get('/api/csrf-token').json()['csrf_token']
            headers = {'Origin': origin, 'X-Vibe-CSRF-Token': token}
            before = private.read_bytes()
            reply = browser.post('/api/devices/storage/clear', json={}, headers=headers)
            if case == 'unusable':
                assert reply.status_code == 200 and reply.json() == {'ok': True, 'purged': True}
                assert not private.exists()
                after = browser.get('/api/devices').json()
                assert after['device_clear_action'] is None and after['device_storage']['state'] == 'waiting'
                assert browser.post('/api/devices/storage/clear', json={}, headers=headers).status_code == 409
                with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
                    assert not db.execute('SELECT 1 FROM device_health_links LIMIT 1').fetchone()
                    for table in ('device_sealed_system_schedule_attempts', 'device_sealed_system_schedule_operations'):
                        assert not db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
                    assert not db.execute("SELECT 1 FROM state_meta WHERE key GLOB 'device.storage.retired.v1:*'").fetchone()
            else:
                assert reply.status_code == (403 if case == 'reset_pending' else 409), reply.text
                assert private.read_bytes() == before
            assert browser.get('/api/devices').status_code == 200
    if case == 'unusable':
        # Staging the *new* generation takes an ordinary start; until then the
        # same controller that reported UNUSABLE must not offer another erase.
        from tests.fixtures.device_fresh_paired import started_pair
        with started_pair(monkeypatch, cfg, test_root=tmp_path) as fresh:
            assert fresh.existing_store() is None
            with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
                assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.restage.v1'").fetchone()


@pytest.mark.no_sqlite_template
def test_health_clear_does_not_open_physically_paired_but_unstaged_store(tmp_path, monkeypatch, released_device_data):
    import main
    from core import device_channel_release
    from storage import device_cutover
    from storage.importer import repair_sqlite_state
    from storage.lock import migration_lock_path_for
    from vibe.device_cutover_handoff import prepare_device_storage

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as released:
        released.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(include_counts=False)
    released_device_data()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    with ExitStack() as stack:
        stack.callback(runtime.release_service_instance_lock)
        with main._shipping_preparation() as first:
            first(cfg)
        assert first.device_storage.state == 'ready'
        runtime.release_service_instance_lock()
        # Preserve the physical pair; only the next start's optional attempt loses its lock.
        def held_during_optional_attempt(**kwargs):
            with MigrationFileLock(migration_lock_path_for(reg), timeout_seconds=0):
                return prepare_device_storage(**kwargs)
        with monkeypatch.context() as restart:
            restart.setattr('vibe.device_cutover_handoff.prepare_device_storage', held_during_optional_attempt)
            with main._shipping_preparation() as second:
                second(cfg)
        assert second.device_storage.state == 'waiting' and not getattr(second, 'device_staged_generation', None)
        runtime.mark_service_instance_started()
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            source = device_cutover.open_paired_source(db)
            assert source.existing_store() is not None  # File proof alone would admit the old route.
        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, second))
        def forbidden_private_open(*args, **kwargs):
            pytest.fail('unstaged Health Clear opened private storage')
        monkeypatch.setattr(device_cutover, 'open_paired_source', forbidden_private_open)
        with httpx.Client(base_url=origin, trust_env=False) as browser:
            token = browser.get('/api/csrf-token').json()['csrf_token']
            reply = browser.post('/api/devices/health/clear', json={}, headers={
                'Origin': origin, 'X-Vibe-CSRF-Token': token,
            })
            assert reply.status_code == 503 and reply.json() == {'error': 'private_storage_unavailable'}
            assert browser.get('/api/devices').status_code == 200
