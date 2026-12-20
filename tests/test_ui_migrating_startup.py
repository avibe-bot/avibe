"""AUTH-SETUP-941: a bound UI must answer *before* SQLite bootstrap can finish."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import logging
import os
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from storage import lock, remote_access_authorization_service, web_push_cutover as cutover, web_push_service as push
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from vibe import connection_runtime, instance_address, internal_client, remote_access, runtime, ui_server


def test_probe_preserves_nested_local_owner_and_pid(tmp_path):
    db = tmp_path / 'vibe.sqlite'
    path = lock.migration_lock_path_for(db)
    assert not lock.migration_lock_busy(db) and not path.exists()
    with lock.MigrationFileLock(path):
        with lock.MigrationFileLock(path):
            assert lock.migration_lock_busy(db)
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(lock.migration_lock_busy, db).result(timeout=1)
        assert lock.probe_lock_holder(path) == 'held'
    assert not lock.migration_lock_busy(db)
    assert path.read_text() == str(os.getpid())
    path.unlink()
    path.mkdir()  # Not a missing file: inspection failed.
    assert lock.migration_lock_busy(db)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX flock')
def test_probe_detects_independent_handle_but_not_another_reader(tmp_path):
    import fcntl

    db = tmp_path / 'vibe.sqlite'
    path = lock.migration_lock_path_for(db)
    with path.open('w') as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert runtime.database_migration_in_progress(db)
        assert lock.probe_lock_holder(path) == 'held'
        fcntl.flock(owner, fcntl.LOCK_SH)
        assert not runtime.database_migration_in_progress(db)


def test_windows_probe_only_tries_shared_byte_zero(monkeypatch, tmp_path):
    import ctypes
    import ctypes.wintypes  # noqa: F401

    db = tmp_path / 'vibe.sqlite'
    path = lock.migration_lock_path_for(db)
    path.write_text('123')
    # Exercise the real LockFileEx adapter without changing the host's os.name.
    kernel = Mock()
    monkeypatch.setattr(lock, 'os', SimpleNamespace(name='nt', path=os.path, fspath=os.fspath))
    monkeypatch.setitem(sys.modules, 'msvcrt', SimpleNamespace(get_osfhandle=lambda fd: fd))
    monkeypatch.setattr(ctypes, 'WinDLL', lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: 33, raising=False)
    monkeypatch.setattr(ctypes, 'WinError', OSError, raising=False)
    for result in (0, 1):
        kernel.LockFileEx.return_value = result
        assert lock.migration_lock_busy(db) is (not result)
        _, flags, reserved, low, high, overlap = kernel.LockFileEx.call_args.args
        assert (flags, reserved, low, high) == (1, 0, 1, 0)  # FAIL_IMMEDIATELY, not EXCLUSIVE
        assert overlap._obj.offset == overlap._obj.offset_high == 0
    assert path.read_text() == '123'


def test_only_live_service_phase_counts_without_lock(monkeypatch, tmp_path):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    runtime.acquire_service_instance_lock()
    try:
        with runtime.service_database_preparation():
            assert runtime.database_migration_in_progress()
            with monkeypatch.context() as stale:
                stale.setattr(runtime, 'process_start_token', lambda pid: 'reused')
                assert not runtime.database_migration_in_progress()
        assert not runtime.database_migration_in_progress()
    finally:
        runtime.release_service_instance_lock()


def _bound(monkeypatch, tmp_path):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = 'fixture'
    cloud.instance_secret = 'test-only'
    cloud.session_secret = 'test-cookie'
    cloud.public_url = 'https://fixture.example.test'
    cloud.enabled = True
    config.save()
    monkeypatch.setattr(remote_access, '_device_json_request', lambda *args: {'authorization_revision': 17})
    return config


def test_revision_keeps_watermark_but_defers_sqlite_until_next_observation(monkeypatch, tmp_path):
    config = _bound(monkeypatch, tmp_path)
    write = Mock()
    kind = Mock()
    monkeypatch.setattr(remote_access, '_persist_instance_kind', kind)
    monkeypatch.setattr(remote_access, '_post_runtime_status', lambda *args: {'instance_kind': 'personal'})
    monkeypatch.setattr(remote_access_authorization_service, 'mark_matching_revision_checked', write)
    with lock.MigrationFileLock(lock.migration_lock_path_for(paths.get_sqlite_state_path())):
        assert remote_access.sync_authorization_revision_once(config)['ok']
        assert remote_access.current_authorization_revision(config) == 17
        write.assert_not_called()
        assert remote_access.sync_resource_acl_once(config)['error'] == 'database_migrating'
        assert remote_access.report_runtime_status(config)['ok']
        kind.assert_not_called()
        client = ui_server.app.test_client()
        assert client.get('/health').get_json()['phase'] == 'database_migrating'
        assert client.get('/ready').get_json()['code'] == 'database_migrating'
    assert remote_access.sync_authorization_revision_once(config)['ok']
    write.assert_called_once()
    assert write.call_args.kwargs['authorization_revision'] == 17


def test_bound_socket_serves_during_migration_and_retires_before_unpausing(monkeypatch, tmp_path, caplog):
    config = _bound(monkeypatch, tmp_path)
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, '192.0.2.10')
    monkeypatch.setenv(ui_server.TRUSTED_PUBLIC_ORIGINS_ENV, 'https://desk.example.test')
    ensure_sqlite_state()
    with cutover.listener_publications():
        cutover.reconcile_startup(config)
    engine = get_cached_sqlite_engine()
    payload = {'endpoint': 'https://push.example.test/anon', 'keys': {'auth': 'auth', 'p256dh': 'key'}}
    with engine.begin() as conn:
        old = push.upsert_subscription(conn, user_key='local', payload=payload)
    monkeypatch.delenv(ui_server.TRUSTED_PUBLIC_ORIGINS_ENV)
    assert cutover.may_dispatch(engine, old)  # The old receipt still matches the config file.

    # Keep the actual bind, listener contexts and ASGI lifespan. Isolate process-
    # global workers, external transports, dependency installers and process scans.
    import core.show_runtime
    import vibe.browser_loopback

    monkeypatch.setattr(core.show_runtime, 'sweep_orphan_show_runtime_servers', lambda: None)
    monkeypatch.setattr(vibe.browser_loopback, 'local_browser_channel_enabled', lambda: False)
    monkeypatch.setattr(ui_server, '_configure_ui_logging', lambda level: None)
    monkeypatch.setattr(ui_server, 'shutdown_service_logging', lambda: None)
    monkeypatch.setattr(ui_server, '_reconcile_remote_access_for_ui_start', lambda config: None)
    monkeypatch.setattr(ui_server, '_wait_for_ui_host_ready', lambda: asyncio.Event().wait())
    monkeypatch.setattr(connection_runtime, 'start', lambda: None)
    monkeypatch.setattr(instance_address, 'start', lambda **kw: None)
    monkeypatch.setattr(remote_access, '_post_runtime_status', lambda *args: {})
    monkeypatch.setattr(remote_access, 'start_runtime_monitoring', remote_access.sync_authorization_revision_once)
    monkeypatch.setattr(ui_server, '_server', None)
    monkeypatch.setattr(ui_server, 'get_ui_dist_path', lambda: tmp_path / 'dist')
    (tmp_path / 'dist/assets').mkdir(parents=True)
    (tmp_path / 'dist/index.html').write_text('shell')
    (tmp_path / 'dist/assets/app.js').write_text('asset')

    async def controller():
        return {'ok': True, 'service': 'vibe-remote-internal', 'version': 1}

    monkeypatch.setattr(internal_client, 'health_identity', controller)
    monkeypatch.setattr(cutover, '_POLICY_CHECK_INTERVAL', .05)
    entered, resume = threading.Event(), threading.Event()
    reconcile = cutover.reconcile_startup

    def pause_before_write(snapshot):
        entered.set()
        if not runtime.database_migration_in_progress():
            assert resume.wait(5)
        return reconcile(snapshot)

    monkeypatch.setattr(cutover, 'reconcile_startup', pause_before_write)
    sockets = []
    bind = ui_server._bind_ui_sockets

    def capture_bind(*args, **kwargs):
        sockets.extend(bind(*args, **kwargs))
        return sockets

    monkeypatch.setattr(ui_server, '_bind_ui_sockets', capture_bind)
    caplog.set_level(logging.INFO)
    db = paths.get_sqlite_state_path()
    runtime.acquire_service_instance_lock()
    with ThreadPoolExecutor(1) as pool, httpx.Client(trust_env=False, timeout=1) as client:
        try:
            with (
                runtime.service_database_preparation(),
                lock.MigrationFileLock(lock.migration_lock_path_for(db)),
                closing(sqlite3.connect(db)) as writer,
            ):
                writer.execute('BEGIN IMMEDIATE')
                runtime.publish_database_step('20261220_0129')
                start = time.monotonic()
                server = pool.submit(ui_server.run_ui_server, '127.0.0.1', 0)
                while not getattr(ui_server._server, 'started', False):
                    assert not server.done(), server.result()
                    assert time.monotonic() - start < 2
                    time.sleep(.01)
                client.base_url = f'http://127.0.0.1:{sockets[0].getsockname()[1]}'
                health = client.get('/health')
                assert health.status_code == 200 and health.json() == {'status': 'ok', 'phase': 'database_migrating'}
                ready = client.get('/ready')
                assert ready.status_code == 503 and ready.json() == {
                    'schema_version': 1, 'product': 'avibe', 'ready': False, 'code': 'database_migrating',
                }
                assert ready.headers['X-Avibe-Migration-Step'] == '20261220_0129'
                assert int(ready.headers['X-Avibe-Migration-Elapsed-Seconds']) >= 0
                route = '/api/web-push/subscriptions'
                refused = client.post(route, json=payload)
                assert refused.status_code == 503 and refused.json()['code'] == 'database_migrating'
                assert time.monotonic() - start < 2
                for path in ('/api/session', '/api/config', '/api/version', '/api/auth/status', '/api/status'):
                    reply = client.get(path)
                    assert reply.status_code == 503 and reply.json()['code'] == 'database_migrating'
                assert client.get('/').text == 'shell'
                assert client.get('/assets/app.js').text == 'asset'
                remote = {'Host': 'fixture.example.test', 'Cookie': f'{remote_access.SESSION_COOKIE_NAME}=unverified'}
                assert client.get('/', headers=remote).text == 'shell'
                private = client.get('/ready', headers=remote)
                assert private.status_code == 503 and 'X-Avibe-Migration-Step' not in private.headers
                assert not entered.wait(.12) and not cutover.may_dispatch(engine, old)
                for message in ('SQLite writer busy', 'Waiting for the migration lock', 'Authorization revision context update failed'):
                    assert message not in caplog.text
            assert entered.wait(2)
            assert not cutover.may_dispatch(engine, old)
            csrf = {'Origin': str(client.base_url).rstrip('/'), ui_server.CSRF_HEADER_NAME: client.cookies[ui_server.CSRF_COOKIE_NAME]}
            for mode in ('explicit_enable', 'binding_repair'):
                assert client.post(route, json={'subscription': payload, mode: True}, headers=csrf).status_code == 503
            resume.set()
            deadline = time.monotonic() + 3
            while cutover.attestation_pending():
                assert time.monotonic() < deadline
                time.sleep(.01)
            with engine.connect() as conn:
                assert push.is_binding_retired(conn, payload['endpoint'])
                assert cutover.receipt_current(conn, config)
            assert client.get('/health').json() == {'status': 'ok'}
            assert client.get('/ready').json()['ready'] is True
            repaired = client.post(route, json={'subscription': payload, 'binding_repair': True}, headers=csrf)
            assert repaired.status_code == 200 and repaired.json()['accepted']
        finally:
            resume.set()
            runtime.release_service_instance_lock()
            if ui_server._server is not None:
                ui_server._server.should_exit = True
            server.result(timeout=5)
