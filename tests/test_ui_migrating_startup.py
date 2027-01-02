"""AUTH-SETUP-941: a bound UI must answer *before* SQLite bootstrap can finish."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import logging
import os
from queue import Queue
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
    overlap_types = set()
    for result in (0, 1):
        kernel.LockFileEx.return_value = result
        assert lock.migration_lock_busy(db) is (not result)
        _, flags, reserved, low, high, overlap = kernel.LockFileEx.call_args.args
        assert (flags, reserved, low, high) == (1, 0, 1, 0)  # FAIL_IMMEDIATELY, not EXCLUSIVE
        assert overlap._obj.offset == overlap._obj.offset_high == 0
        overlap_types.add(type(overlap._obj))
    assert len(overlap_types) == 1
    kernel.LockFileEx.side_effect = ValueError('invalid descriptor')
    handle = path.open()
    with pytest.raises(ValueError, match='invalid descriptor'):
        lock._try_shared_lease(handle)
    assert handle.closed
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


@pytest.mark.parametrize('owner', ['none', 'starting', 'stale', 'reused', 'invalid', 'running', 'legacy'])
def test_only_live_running_owner_can_explain_backup_lock(monkeypatch, tmp_path, owner):
    _bound(monkeypatch, tmp_path)
    db = paths.get_sqlite_state_path()
    if owner not in ('none', 'stale'):
        runtime.acquire_service_instance_lock()
    try:
        if owner not in ('none', 'starting'):
            if owner == 'stale':
                # Even a matching process birth cannot replace a live flock.
                runtime.acquire_service_instance_lock()
            runtime.mark_service_instance_started()
            record = runtime.read_service_instance_lock_record()
            if owner == 'stale':
                runtime.release_service_instance_lock()
            if owner == 'legacy':
                record.pop('start_token')
            elif owner in ('reused', 'invalid'):
                record['start_token'] = 'wrong-birth' if owner == 'reused' else 123
            monkeypatch.setattr(runtime, 'read_service_instance_lock_record', lambda: record)

        async def healthy():
            return {'ok': True, 'service': 'vibe-remote-internal', 'version': 1}

        monkeypatch.setattr(internal_client, 'health_identity', healthy)
        client = ui_server.app.test_client()
        with lock.MigrationFileLock(lock.migration_lock_path_for(db), timeout_seconds=0):
            migrating = owner not in ('running', 'legacy')
            assert runtime.database_migration_in_progress() is migrating
            assert runtime.database_migration_in_progress(db) is migrating
            response = client.get('/ready')
            if migrating:
                assert response.status_code == 503 and response.get_json()['code'] == 'database_migrating'
            else:
                assert response.status_code == 200 and response.get_json()['ready']
    finally:
        runtime.release_service_instance_lock()


def test_running_service_cannot_override_unknown_or_other_database_lock(monkeypatch, tmp_path):
    _bound(monkeypatch, tmp_path)
    runtime.acquire_service_instance_lock()
    try:
        runtime.mark_service_instance_started()
        other = tmp_path / 'other' / 'vibe.sqlite'
        with lock.MigrationFileLock(lock.migration_lock_path_for(other)):
            assert runtime.database_migration_in_progress(other)
        path = lock.migration_lock_path_for(paths.get_sqlite_state_path())
        path.unlink(missing_ok=True)
        path.mkdir(parents=True)
        assert runtime.database_migration_in_progress()
        assert ui_server.app.test_client().get('/ready').get_json()['code'] == 'database_migrating'
    finally:
        runtime.release_service_instance_lock()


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


def test_bound_listener_waits_for_starting_owner_and_schema_without_repair(monkeypatch, tmp_path):
    from storage import importer

    config = _bound(monkeypatch, tmp_path)
    db = paths.get_sqlite_state_path()
    # Step the real checker one poll at a time, including while the service
    # record is empty. Returning to wait means the entire check has finished.
    commands = Queue()
    idle = threading.Event()

    def wait(timeout):
        idle.set()
        return commands.get()

    def tick():
        assert idle.wait(10)
        idle.clear()
        commands.put(False)
        assert idle.wait(10)

    stop = SimpleNamespace(wait=wait, set=lambda: commands.put(True))
    monkeypatch.setattr(cutover, 'threading', SimpleNamespace(Thread=threading.Thread, Event=lambda: stop))
    bootstrap = Mock(side_effect=AssertionError('listener must not bootstrap'))
    monkeypatch.setattr(importer, 'ensure_sqlite_state', bootstrap)
    runtime.acquire_service_instance_lock()
    try:
        assert runtime.service_instance_still_starting(os.getpid())
        start = time.monotonic()
        with cutover.serving_listener():
            assert time.monotonic() - start < 1
            assert cutover.attestation_pending() and not db.exists()
            tick()
            assert cutover.attestation_pending() and not db.exists()
            bootstrap.assert_not_called()
            # The service, not the listener, now prepares this bound home.
            with runtime.service_database_preparation():
                ensure_sqlite_state()
            tick()
            assert cutover.attestation_pending()
            # Reproduce the truncate-to-flush gap on the same locked inode.
            runtime.get_service_lock_path().write_text('')
            assert runtime.service_instance_lock_available() == (False, None)
            tick()
            assert cutover.attestation_pending()
            bootstrap.assert_not_called()
            runtime.mark_service_instance_started()
            with monkeypatch.context() as reused:
                reused.setattr(runtime, 'process_start_token', lambda pid: 'wrong-birth')
                tick()
                assert cutover.attestation_pending()
            tick()
            assert not cutover.attestation_pending()
            # Exercise steady-state polls and a later restart after attestation.
            tick()
            runtime.get_service_lock_path().write_text('')
            tick()
            bootstrap.assert_not_called()
            with get_cached_sqlite_engine().connect() as conn:
                assert cutover.receipt_current(conn, config)
    finally:
        runtime.release_service_instance_lock()


def test_listener_before_service_never_repairs_and_retries_contention(monkeypatch, tmp_path):
    from storage import importer
    from storage.migrations import ServiceUpdatePending

    _bound(monkeypatch, tmp_path)
    db = paths.get_sqlite_state_path()
    with cutover.serving_listener():
        assert cutover.attestation_pending() and not db.exists()
    ensure_sqlite_state()
    # This home is current but its independent resource-kind backfill is pending.
    assert not importer.probe_current_sqlite_state(db)
    assert not importer.probe_current_sqlite_state(db, pending_instance='another-instance')
    assert importer.probe_current_sqlite_state(db, pending_instance='fixture')
    with monkeypatch.context() as reserved:
        # The service PID is reserved but the child hasn't taken the lock yet.
        reserved.setattr(runtime, '_pid_mismatches_service', lambda pid: False)
        # Don't depend on the environment pytest inherited before isolation.
        # An unreadable reservation must still defer, not become a free home.
        reserved.setattr(runtime.psutil.Process, 'environ', Mock(side_effect=runtime.psutil.AccessDenied(os.getpid())))
        paths.get_runtime_pid_path().write_text(str(os.getpid()))
        try:
            with cutover.serving_listener():
                assert cutover.attestation_pending()
        finally:
            paths.get_runtime_pid_path().unlink()
    with monkeypatch.context() as busy:
        busy.setattr(cutover, 'get_cached_sqlite_engine', Mock(side_effect=ServiceUpdatePending()))
        with cutover.serving_listener():
            assert cutover.attestation_pending()
    with closing(sqlite3.connect(db)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        start = time.monotonic()
        with cutover.serving_listener():
            assert time.monotonic() - start < 1 and cutover.attestation_pending()
    with cutover.serving_listener():
        assert not cutover.attestation_pending()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX modes and symlinks')
def test_pending_marker_is_private_and_never_follows_links(monkeypatch, tmp_path):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    cutover._mark_pending()
    path = cutover._pending_path()
    assert path.stat().st_mode & 0o777 == 0o600
    path.unlink()
    target = tmp_path / 'not-a-marker'
    path.symlink_to(target)
    with pytest.raises(OSError):
        cutover._mark_pending()
    assert not target.exists() and cutover.attestation_pending()


def test_address_read_spanning_migration_never_advances_operation(monkeypatch):
    waits = []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) == 2:
            raise StopIteration

    monkeypatch.setattr(instance_address, '_worker_wake', SimpleNamespace(wait=wait, clear=lambda: None))
    monkeypatch.setattr(runtime, 'database_migration_in_progress', Mock(side_effect=[False, True]))
    monkeypatch.setattr(instance_address, '_read_when_asked', lambda: False)
    advance = Mock(return_value=30)
    monkeypatch.setattr(instance_address, '_advance_operation', advance)
    with pytest.raises(StopIteration):
        instance_address._worker_loop()
    assert waits == [None, 1]
    advance.assert_not_called()


def test_mid_pull_migration_retries_resource_acl_in_one_second(monkeypatch):
    dispatched = []
    monkeypatch.setattr(remote_access, '_RESOURCE_ACL_SYNC_POLL_STARTED', False)
    monkeypatch.setattr(remote_access, 'threading', SimpleNamespace(
        Thread=lambda **kw: SimpleNamespace(start=lambda: dispatched.append(kw['target']))))
    monkeypatch.setattr(remote_access, 'sync_resource_acl_once', lambda: {
        'ok': False, 'organizations': [{'ok': False, 'error': 'database_migrating'}],
    })
    sleep = Mock(side_effect=StopIteration)
    monkeypatch.setattr(remote_access, 'time', SimpleNamespace(sleep=sleep))
    remote_access.start_resource_acl_sync_polling(interval_seconds=30)
    with pytest.raises(StopIteration):
        dispatched[0]()
    sleep.assert_called_once_with(1)


def test_migration_refuses_show_auth_and_socket_reconnect_before_storage(monkeypatch, tmp_path):
    from core import show_pages
    from starlette.websockets import WebSocketDisconnect
    from storage import importer

    _bound(monkeypatch, tmp_path)
    client = ui_server.app.test_client()
    forbidden = Mock(side_effect=AssertionError('unexpected storage access'))
    monkeypatch.setattr(show_pages, 'ShowPageStore', forbidden)
    monkeypatch.setattr(importer, 'ensure_sqlite_state', forbidden)
    origin = 'http://127.0.0.1:5123'
    headers = {'host': '127.0.0.1:5123', 'origin': origin}
    with lock.MigrationFileLock(lock.migration_lock_path_for(paths.get_sqlite_state_path())):
        for path in ('/show/ses123/', '/p/share/', '/auth/login', '/auth/callback', '/auth/logout',
                     '/auth/show-identity/callback', '/remote/claim/callback'):
            send = client.post if path in ('/auth/logout', '/auth/show-identity/callback') else client.get
            response = send(path, base_url=origin, headers=headers)
            assert response.status_code == 503 and response.get_json()['code'] == 'database_migrating'
            assert response.get_json()['error']['code'] == 'database_migrating'
            assert response.headers['Retry-After'] == '1' and response.headers['Cache-Control'] == 'no-store'
            assert remote_access.SESSION_COOKIE_NAME not in response.headers.get('set-cookie', '')
        for path in ('/show/ses123/__vite_hmr', '/p/share/__vite_hmr', '/api/terminal/ses123', '/api/events'):
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect(path, headers=headers) as ws:
                    ws.receive_text()
            assert refused.value.code == 1013
        forbidden.assert_not_called()


def _enable_show_prewarm(monkeypatch):
    from core import show_runtime
    from vibe import api

    monkeypatch.setattr(ui_server, '_wait_for_ui_host_ready', AsyncMock())
    monkeypatch.setenv('VIBE_STARTUP_SHOW_PAGE_PREWARM_LIMIT', '1')
    monkeypatch.setattr(api, 'reconcile_startup_dependencies', lambda: {
        'ok': True, 'show_runtime': {'policy': {'state': 'allowed'}, 'install': {'state': 'installed'}},
    })
    monkeypatch.setattr(show_runtime, 'prewarm_show_runtime', AsyncMock(return_value=SimpleNamespace(available=True)))


@pytest.mark.asyncio
@pytest.mark.parametrize('route, reads', [
    ('prewarm', ['list_page'] * 3),
    ('read', ['get']),
    ('apply', ['get']),
    ('private', ['require_access']),
    ('private_hmr', ['require_access']),
    ('public_hmr', ['get_by_share_id']),
    ('callback', ['get_by_share_id', 'get_access']),
    ('public', ['get_by_share_id', 'require_access', 'get_access']),
    ('guest', ['get_by_share_id', 'get', 'get_access']),
])
async def test_show_store_lifetime_stays_on_one_worker(monkeypatch, route, reads):
    from core import show_pages
    from vibe import show_identity
    from vibe.authorization import instance_owner_context

    loop_thread = threading.get_ident()
    page = SimpleNamespace(session_id='ses123', visibility='limited')
    active = set()
    calls = []

    class Store:
        def __init__(self):
            self.owner = threading.get_ident()
            assert self.owner != loop_thread
            active.add(self)

        def record(self, method):
            assert self in active and threading.get_ident() == self.owner
            calls.append(method)

        def require_access(self, session_id, *, user_context):
            self.record('require_access')
            raise show_pages.ShowPageError('Denied', code='resource_access_forbidden')

        def get_by_share_id(self, share_id):
            self.record('get_by_share_id')
            return None if route == 'guest' else page

        def get(self, session_id):
            self.record('get')
            return page if route == 'guest' else None

        def list_page(self, **kwargs):
            self.record('list_page')
            return SimpleNamespace(items=[])

        def get_access(self, session_id):
            self.record('get_access')
            return None

        def close(self):
            assert threading.get_ident() == self.owner
            active.remove(self)

    def context(*args):
        assert not active, 'store held across context resolution'
        return instance_owner_context()

    monkeypatch.setattr(show_pages, 'ShowPageStore', Store)
    monkeypatch.setattr(ui_server, '_load_remote_access_config', lambda **_: V2Config.default())
    with ui_server.app.test_request_context('/p/share/'):
        if route == 'prewarm':
            _enable_show_prewarm(monkeypatch)
            await ui_server._reconcile_startup_dependencies_task()
        elif route in ('read', 'apply'):
            payload = {'page_id': 'ses123'}
            handler = ui_server.show_page_access_settings_read
            if route == 'apply':
                payload.update(expected_revision=1, target_access_mode='private', target_share_id=None, target_emails=[])
                handler = ui_server.show_page_access_settings_apply
            with ui_server.app.test_request_context(
                f'/api/show-pages/ses123/access-settings/{route}', method='POST', json=payload,
            ):
                _, status = await handler('ses123')
                assert status == 404
        elif route.endswith('_hmr'):
            monkeypatch.setattr(ui_server, '_show_runtime_hmr_origin_allowed', lambda ws: True)
            monkeypatch.setattr(ui_server, '_websocket_is_local_request', lambda *args: True)
            ws = AsyncMock()
            if route == 'private_hmr':
                await ui_server.show_runtime_hmr_websocket(ws, 'ses123')
            else:
                await ui_server.public_show_runtime_hmr_websocket(ws, 'share')
            ws.close.assert_awaited_once_with(code=1008)
        elif route == 'private':
            await ui_server.serve_private_show_page('ses123', '')
        elif route == 'callback':
            state = SimpleNamespace(share_id='share', nonce='nonce')
            monkeypatch.setattr(ui_server, '_auth_rate_limited', lambda: False)
            monkeypatch.setattr(ui_server, '_show_identity_callback_fields', AsyncMock(return_value={}))
            monkeypatch.setattr(show_identity, 'read_show_identity_state', Mock(return_value=state))
            monkeypatch.setattr(show_identity, 'verify_show_identity_assertion', Mock())
            await ui_server.complete_show_identity_login()
        else:
            lease = SimpleNamespace(page_id='ses123') if route == 'guest' else None
            monkeypatch.setattr(ui_server, '_show_guest_lease', lambda *args: lease)
            monkeypatch.setattr(ui_server, '_show_public_editor_context', context)
            monkeypatch.setattr(ui_server, '_show_public_authenticated_context', context)
            await ui_server.serve_public_show_page('share', '')
    assert calls == reads
    assert not active


@pytest.mark.asyncio
@pytest.mark.parametrize('route', ['append', 'list', 'replay', 'settle', 'retire'])
async def test_show_event_store_lifetime_stays_on_one_worker(monkeypatch, route):
    from core import show_session_events
    from storage import message_deliveries

    loop_thread = threading.get_ident()
    calls = []

    class Store:
        def __init__(self):
            self.owner = threading.get_ident()
            assert self.owner != loop_thread
            calls.append('open')

        def record(self, method):
            assert self.owner == threading.get_ident()
            calls.append(method)

        def append(self, *args, **kwargs):
            self.record('append')
            return {'id': 'evt', 'session_id': 'ses123'}

        def list(self, *args, **kwargs):
            self.record('list')
            return {'events': [{'id': 'evt'}]}

        def get_event(self, *args):
            self.record('get_event')
            return None

        def close(self):
            self.record('close')

    monkeypatch.setattr(ui_server, '_load_remote_access_config', lambda **_: V2Config.default())
    monkeypatch.setattr(show_session_events, 'ShowSessionEventStore', Store)
    if route in ('retire', 'settle'):
        monkeypatch.setattr(internal_client, 'dispatch_async', AsyncMock(return_value={
            'status_code': 202 if route == 'settle' else 400,
        }))
        monkeypatch.setattr(message_deliveries, 'retire_reserved', Mock(return_value=True))
        await ui_server._run_show_event_dispatch({
            'session_id': 'ses123', 'id': 'evt', 'delivery_id': 'd',
            'delivery': {'id': 'd', 'state': 'reserved', 'dispatch_text': 'hello'},
        })
        assert calls == ['open', 'get_event', 'close']
    elif route == 'append':
        monkeypatch.setattr(ui_server, '_publish_show_session_event', lambda event: calls.append('publish'))
        with ui_server.app.test_request_context('/api/show/sessions/ses123/events', method='POST'):
            await ui_server._show_event_response_from_payload('ses123', {})
        assert calls == ['open', 'append', 'close', 'publish']
    else:
        with ui_server.app.test_request_context('/show/ses123/__show/events'):
            if route == 'list':
                await ui_server._show_events_response('ses123')
            else:
                response = await ui_server._show_events_stream(
                    'ses123', fence=AsyncMock(), public=True, public_share_id='share',
                )
                iterator = response.body_iterator
                try:
                    await anext(iterator)  # connected
                    assert 'evt' in await anext(iterator)
                    assert calls[-1] == 'close'  # no live store across a yield
                finally:
                    await iterator.aclose()
        assert calls == ['open', 'list', 'close']


def _assert_cold_show_during_backup(monkeypatch, client, db, operation, *, events=False):
    from core import show_pages, show_session_events
    from storage import importer

    # The service prepared the home, but the UI process has no memo and the
    # bound home's deferred context still prevents a read-only fast path.
    importer.reset_ensured_sqlite_state()
    assert not importer.probe_current_sqlite_state(db)
    waiting = threading.Event()
    opened, closed = [], []

    module = show_session_events if events else show_pages
    store_type = module.ShowSessionEventStore if events else module.ShowPageStore

    class ObservedStore(store_type):
        def __init__(self):
            opened.append(threading.get_ident())
            super().__init__()

        def close(self):
            super().close()
            closed.append(threading.get_ident())

    class ObservedLock(lock.MigrationFileLock):
        def acquire(self):
            if self.lock_path == lock.migration_lock_path_for(db) and threading.get_ident() in opened:
                waiting.set()
            super().acquire()

    monkeypatch.setattr(module, store_type.__name__, ObservedStore)
    monkeypatch.setattr(importer, 'MigrationFileLock', ObservedLock)
    # Release the lock before joining the request, even on a probe timeout.
    with ThreadPoolExecutor(1) as requests:
        with lock.MigrationFileLock(lock.migration_lock_path_for(db), timeout_seconds=5):
            show = requests.submit(operation)
            assert waiting.wait(3), 'Show lookup never entered SQLite repair'
            start = time.monotonic()
            health = client.get('/health', timeout=.4)
            assert health.status_code == 200 and health.json() == {'status': 'ok'}
            ready = client.get('/ready', timeout=.4)
            assert ready.status_code == 200 and ready.json()['ready'] is True
            assert client.get('/', timeout=.4).status_code == 200
            assert time.monotonic() - start < .5
            assert not show.done()
        result = show.result(timeout=5)
        assert len(opened) == 1 and closed == opened
        return result


def _assert_migrating_health(monkeypatch, client, db, start):
    # Trace only the first public read. A later request could already see a different phase.
    live = ui_server.ui_liveness
    payload_fn, submit = live.payload, live._observers.submit
    events = []

    def note(**data):
        events.append((round(1000 * (time.monotonic() - start), 2), data))

    def traced_submit(fn):
        if fn is not runtime.database_migration_observation:
            return submit(fn)
        note(submitted=True)
        job = submit(fn)
        job.add_done_callback(lambda f: note(observed=type(f.exception()).__name__ if f.exception() else f.result()))
        return job

    async def traced_payload():
        state = live._current()
        note(cached=state.migrating, due=asyncio.get_running_loop().time() >= state.next_check)
        result = await payload_fn()
        note(at_reply=state.migrating, pending=state.phase is not None)
        return result

    def diagnosis():
        record = runtime.read_service_instance_lock_record() or {}
        note(service_pid=runtime.service_lock_holder_pid(), phase=record.get('phase'),
             migration_lock=lock.migration_lock_state(db), fixture_owner=(os.getpid(), threading.get_ident()),
             recheck_blocks_sqlite=runtime.database_migration_in_progress())
        return f'first health (ms since launch): {events}'

    # ui_liveness.payload waits just 40 ms. Only plain liveness may precede the
    # phase, and this fixture keeps both locks held for a full refresh interval.
    with monkeypatch.context() as first:
        first.setattr(live._observers, 'submit', traced_submit)
        first.setattr(live, 'payload', traced_payload)
        deadline = time.monotonic() + 1
        health = client.get('/health')
    assert health.status_code == 200, diagnosis()
    while health.json() == {'status': 'ok'}:
        time.sleep(.05)
        assert time.monotonic() < deadline, diagnosis()
        health = client.get('/health')
        assert health.status_code == 200, diagnosis()
    assert health.json() == {'status': 'ok', 'phase': 'database_migrating'}, diagnosis()
    assert time.monotonic() < deadline, diagnosis()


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

    def pause_before_write(snapshot, **kwargs):
        entered.set()
        if not runtime.database_migration_in_progress():
            assert resume.wait(5)
        return reconcile(snapshot, **kwargs)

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
                ready = client.get('/ready')
                assert ready.status_code == 503 and ready.json() == {
                    'schema_version': 1, 'product': 'avibe', 'ready': False, 'code': 'database_migrating',
                }
                assert ready.headers['X-Avibe-Migration-Step'] == '20261220_0129'
                assert int(ready.headers['X-Avibe-Migration-Elapsed-Seconds']) >= 0
                _assert_migrating_health(monkeypatch, client, db, start)
                route = '/api/web-push/subscriptions'
                refused = client.post(route, json=payload)
                assert refused.status_code == 503 and refused.json()['code'] == 'database_migrating'
                assert time.monotonic() - start < 2
                for path in ('/api/session', '/api/config', '/api/version', '/api/auth/status', '/api/status'):
                    reply = client.get(path)
                    assert reply.status_code == 503 and reply.json()['code'] == 'database_migrating'
                with ThreadPoolExecutor(2) as probes:
                    show = probes.submit(client.get, '/show/ses123/')
                    public = probes.submit(client.get, '/p/share/')
                    assert client.get('/health').status_code == 200
                    assert client.get('/ready').json()['code'] == 'database_migrating'
                    assert show.result().status_code == public.result().status_code == 503
                assert client.get('/').text == 'shell'
                assert client.get('/assets/app.js').text == 'asset'
                remote = {'Host': 'fixture.example.test', 'Cookie': f'{remote_access.SESSION_COOKIE_NAME}=unverified'}
                remote_shell = client.get('/', headers=remote).text
                assert remote_shell.endswith('shell') and 'name="avibe-home-mark"' in remote_shell
                private = client.get('/ready', headers=remote)
                assert private.status_code == 503 and 'X-Avibe-Migration-Step' not in private.headers
                assert not entered.wait(.12) and not cutover.may_dispatch(engine, old)
                for message in ('SQLite writer busy', 'Waiting for the migration lock', 'Authorization revision context update failed'):
                    assert message not in caplog.text
            runtime.mark_service_instance_started()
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
            # Public phase observations can lag SQLite admission by one refresh.
            deadline = time.monotonic() + 1.5
            while client.get('/health').json() != {'status': 'ok'}:
                assert time.monotonic() < deadline
                time.sleep(.05)
            assert client.get('/ready').json()['ready'] is True
            # Startup pruning and hourly backup expiry reuse the migration
            # lock after readiness. Neither is another service migration.
            with lock.MigrationFileLock(lock.migration_lock_path_for(db), timeout_seconds=5):
                ready = client.get('/ready')
                assert ready.status_code == 200 and ready.json()['ready'] is True
                assert client.get('/health').json() == {'status': 'ok'}
                assert client.get('/api/config').status_code == 200
            # Run the startup task on the actual Uvicorn loop, letting only
            # the real target lookup through (no installers or runtime).
            with monkeypatch.context() as cold:
                _enable_show_prewarm(cold)
                loop = ui_server._startup_dependency_reconcile_task.get_loop()

                def prewarm():
                    task = ui_server._reconcile_startup_dependencies_task()
                    return asyncio.run_coroutine_threadsafe(task, loop).result(timeout=10)

                _assert_cold_show_during_backup(cold, client, db, prewarm)
            for path in ('/show/ses123/', '/p/share/'):
                with monkeypatch.context() as cold:
                    response = _assert_cold_show_during_backup(cold, client, db, lambda path=path: client.get(path, timeout=10))
                    assert response.status_code == 404
            with monkeypatch.context() as cold:
                response = _assert_cold_show_during_backup(cold, client, db, lambda: client.post(
                    '/api/show-pages/ses123/access-settings/read', headers=csrf, json={'page_id': 'ses123'}, timeout=10,
                ))
                assert response.status_code == 404
            with monkeypatch.context() as cold:
                headers = {
                    'X-Vibe-Show-Client': 'cli',
                    ui_server.SHOW_CLI_EVENT_TOKEN_HEADER: ui_server.show_cli_event_token(),
                }
                response = _assert_cold_show_during_backup(cold, client, db, lambda: client.post(
                    '/api/show/sessions/ses123/events', headers=headers, json={'type': 'assistant.mark.created'}, timeout=10,
                ), events=True)
                assert response.status_code == 404 and response.json()['code'] == 'session_not_found'
            repaired = client.post(route, json={'subscription': payload, 'binding_repair': True}, headers=csrf)
            assert repaired.status_code == 200 and repaired.json()['accepted']
        finally:
            resume.set()
            runtime.release_service_instance_lock()
            if ui_server._server is not None:
                ui_server._server.should_exit = True
            server.result(timeout=5)
