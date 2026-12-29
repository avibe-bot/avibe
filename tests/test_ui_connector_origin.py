"""Local origin at the UI listener, including reuse and WebSocket upgrades."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import json
import os
import socket
import sys
import threading
from unittest.mock import Mock

import httpx
import psutil
import pytest
import uvicorn
from starlette.responses import Response
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from config import paths
from config.v2_config import V2Config
from core import surface_v1
from tests.ui_server_test_helpers import _save_config, remote_session_cookie
from vibe import local_caller, local_origin, remote_access, ui_server as ui


@pytest.fixture
def listed_pids(monkeypatch):
    original = psutil.pids
    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid()])
    return original


@pytest.fixture
def bound(tmp_path, monkeypatch, listed_pids):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.delenv(ui.TRUSTED_PROXY_IPS_ENV, raising=False)
    monkeypatch.delenv(ui.TRUSTED_PUBLIC_ORIGINS_ENV, raising=False)
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    return _save_config(tmp_path, paired=True)


def _record(pid=None, *, slot='active', offset=0):
    process = psutil.Process(pid)
    record = {'pid': process.pid, 'started_at': process.create_time() + offset}
    remote_access._state_path().write_text(json.dumps({'schema_version': 2, slot: record}))


@asynccontextmanager
async def _client_process(**env):
    # A separate client process can outlive several UI listeners.
    program = '''
import http.client, json, sys
for line in sys.stdin:
    port, headers = json.loads(line)
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    conn.request('GET', '/api/session', headers=headers)
    reply = conn.getresponse()
    print(json.dumps([reply.status, reply.read().decode()]), flush=True)
    conn.close()
'''
    process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', program, env={**os.environ, **env},
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def ask(client, headers=None):
        process.stdin.write((json.dumps([client.base_url.port, headers or {}]) + '\n').encode())
        await process.stdin.drain()
        status, body = json.loads(await asyncio.wait_for(process.stdout.readline(), 12))
        return httpx.Response(status, content=body)

    try:
        yield process.pid, ask
    finally:
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 12)


@pytest.fixture
async def connector(bound):
    async with _client_process() as (pid, ask):
        _record(pid, offset=0.25)
        yield ask


@asynccontextmanager
async def _listener(app=ui.app):
    with socket.create_server(('127.0.0.1', 0)) as sock:
        port = sock.getsockname()[1]
        server = ui._create_ui_server(uvicorn.Config(app, lifespan='off', proxy_headers=False,
                                                     access_log=False, log_config=None))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    pytest.fail('UI listener did not start')
                await asyncio.sleep(0.005)
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)


@pytest.fixture
def lookups(monkeypatch):
    calls = []
    original = psutil.Process.net_connections

    def observe(process, kind):
        calls.append((process.pid, kind, threading.get_ident()))
        return original(process, kind=kind)

    monkeypatch.setattr(psutil.Process, 'net_connections', observe)
    return calls


def _nonlocal(response):
    assert response.status_code == 503
    assert response.json() == {'ok': False, 'error': 'remote_access_host_mismatch'}


async def test_active_connector_after_ui_restart(connector):
    async with _listener() as client:
        before = await connector(client)
    async with _listener() as client:
        _nonlocal(await connector(client))
    _nonlocal(before)


@pytest.mark.parametrize('slot', ['candidate', 'draining'])
async def test_connector_slot_published_while_serving(bound, slot):
    async with _listener() as client:
        assert (await client.get('/api/session', headers={'Connection': 'close'})).json()['author_id'] == 'local'
        _record(slot=slot)
        _nonlocal(await client.get('/api/session'))


@pytest.mark.parametrize('executable', ['Safari', 'com.apple.WebKit.Networking', 'vibe', 'agent'])
async def test_other_local_processes(connector, executable, monkeypatch, tmp_path):
    env = {'AVIBE_SESSION_ID': 'ses_test'} if executable == 'agent' else {}
    async with _client_process(**env) as (pid, ask):
        monkeypatch.setattr(psutil, 'pids', lambda: [pid])
        monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(tmp_path / 'other' / executable))
        async with _listener() as client:
            response = await ask(client)
            assert response.status_code == 200 and response.json()['author_id'] == 'local'
            _nonlocal(await connector(client))


async def test_another_cloudflared_and_stale_record(connector, monkeypatch, tmp_path):
    other = tmp_path / 'other' / 'cloudflared'
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(other))
    state = json.loads(remote_access._state_path().read_text())
    state['draining'] = {'pid': os.getpid(), 'started_at': psutil.Process().create_time() - 100}
    remote_access._state_path().write_text(json.dumps(state))
    remote_access._candidate_pid_path().write_text(str(os.getpid()))
    async with _listener() as client:
        assert (await client.get('/api/session')).json()['author_id'] == 'local'
        _nonlocal(await connector(client))


async def test_unavailable_process_keeps_local_decision_and_counts_by_reason(bound, monkeypatch, caplog):
    _record()
    monkeypatch.setattr(psutil.Process, 'net_connections', Mock(side_effect=psutil.AccessDenied(os.getpid())))
    async with _listener() as client:
        for _ in range(3):
            assert (await client.get('/api/session', headers={'Connection': 'close'})).json()['author_id'] == 'local'
    lines = [line for line in caplog.messages if 'reason=AccessDenied' in line]
    assert len(lines) == 1 and 'count=' in lines[0] and '127.0.0.1' not in lines[0]


async def test_signed_public_origin_has_identical_session_without_lookup(bound, connector, lookups):
    cookie = remote_session_cookie(bound, 'reader@example.test', 'reader', role='member', access_source='email')
    headers = {'Host': 'alex.avibe.bot', 'CF-Connecting-IP': '192.0.2.1', 'X-Forwarded-Proto': 'https',
               'Cookie': f'{remote_access.SESSION_COOKIE_NAME}={cookie}'}
    async with _listener() as client:
        normal = await client.get('/api/session', headers=headers)
        via_connector = await connector(client, headers)
        assert normal.status_code == via_connector.status_code == 200
        assert normal.json()['authenticated'] and normal.json()['sub'] == 'reader'
        assert via_connector.content == normal.content and not lookups
        _nonlocal(await connector(client))


async def test_declared_loopback_proxy_on_and_off(bound, connector, lookups, monkeypatch, caplog):
    monkeypatch.setenv(ui.TRUSTED_PROXY_IPS_ENV, '127.0.0.1')
    monkeypatch.setenv(ui.TRUSTED_PUBLIC_ORIGINS_ENV, 'https://desk.example.test')
    headers = {'X-Forwarded-Host': 'desk.example.test', 'X-Forwarded-Proto': 'https', 'Connection': 'close'}
    async with _listener() as client:
        _nonlocal(await client.get('/api/session', headers=headers))
        _nonlocal(await connector(client, headers))
        assert not lookups
        bound.remote_access.vibe_cloud.enabled = False
        bound.save()
        assert (await client.get('/api/session', headers=headers)).status_code == 200
        _nonlocal(await connector(client, headers))
    assert 'reason=unprepared' not in caplog.text


@pytest.mark.parametrize('source', ['previous', 'legacy', 'record', 'config'])
async def test_connector_executable_without_pid(bound, monkeypatch, tmp_path, source):
    binary = tmp_path / 'tool'
    if source == 'previous':
        binary = paths.get_runtime_dir() / 'cloudflared/versions/previous/platform/id/cloudflared'
    elif source == 'legacy':
        binary = remote_access._legacy_cloudflared_path()
    elif source == 'record':
        remote_access._state_path().write_text(json.dumps({'binary_path': str(binary)}))
    else:
        bound.remote_access.vibe_cloud.cloudflared_path = str(binary)
        bound.save()
    scanned = threading.Event()

    def processes():
        yield os.getpid()
        scanned.set()

    monkeypatch.setattr(psutil, 'pids', processes)
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(binary))
    async with _listener() as client:
        await asyncio.to_thread(scanned.wait, 1)
        _nonlocal(await client.get('/api/session'))
        assert scanned.is_set()


async def test_pair_uses_nonlocal_host_policy(bound, monkeypatch):
    _record()
    pair = Mock(return_value={'ok': False, 'error': 'invalid_request'})
    monkeypatch.setattr(remote_access, 'pair', pair)
    async with _listener() as client:
        headers = {'Origin': str(client.base_url).rstrip('/'), 'Cookie': 'vibe_csrf_token=test', 'X-Vibe-CSRF-Token': 'test'}
        response = await client.post('/api/remote-access/vibe-cloud/pair', headers=headers, json={})
        assert pair.call_count == 0 and response.status_code == 503
        _nonlocal(response)


@pytest.mark.parametrize('half', [False, True], ids=['close', 'shutdown-write'])
async def test_client_finished_before_local_action(bound, half):
    _record()
    actions = []
    done = asyncio.Event()

    async def local_action(scope, receive, send):
        actions.append(scope['path'])
        await Response()(scope, receive, send)

    async def observe(scope, receive, send):
        await ui._SetupNetworkMiddleware(local_action)(scope, receive, send)
        done.set()

    async with _listener(observe) as client:
        with socket.create_connection(('127.0.0.1', client.base_url.port), timeout=2) as sock:
            sock.sendall(b'POST /api/session HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n')
            if half:
                sock.shutdown(socket.SHUT_WR)
            else:
                sock.close()
            await asyncio.wait_for(done.wait(), 3)
            assert not actions


@pytest.mark.parametrize(('size', 'closed', 'recorded'), [
    (0, False, True), (0, True, True),
    (30_000, False, True), (30_000, True, True),
    (5_000_000, False, True), (5_000_000, True, True), (5_000_000, False, False),
])
async def test_upload_local_origin(bound, monkeypatch, listed_pids, size, closed, recorded):
    monkeypatch.setattr(psutil, 'pids', listed_pids)
    peer = Mock(wraps=local_caller._at_the_other_end)
    monkeypatch.setattr(local_caller, '_at_the_other_end', peer)
    sent = asyncio.Event()
    done = asyncio.Event()
    actions = []

    async def local_action(scope, receive, send):
        actions.append(scope['path'])
        await Response()(scope, receive, send)

    async def observe(scope, receive, send):
        await sent.wait()
        await ui._SetupNetworkMiddleware(local_action)(scope, receive, send)
        done.set()

    program = '''
import socket, sys
port, size, closed = map(int, sys.argv[1:])
sys.stdin.readline()
with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
    sock.sendall(f'POST /upload HTTP/1.1\\r\\nHost: localhost\\r\\nContent-Length: {size}\\r\\n\\r\\n'.encode())
    sock.settimeout(.2)
    try:
        sock.sendall(b'x' * size)
    except socket.timeout:
        pass
    if closed:
        sock.close()
    print('ready', flush=True)
    sys.stdin.readline()
'''
    async with _listener(observe) as client:
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-I', '-c', program, str(client.base_url.port), str(size), str(int(closed)),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            if recorded:
                _record(child.pid)
            child.stdin.write(b'start\n')
            assert await asyncio.wait_for(child.stdout.readline(), 5) == b'ready\n'
            sent.set()
            await asyncio.wait_for(done.wait(), 5)
            assert actions == ([] if recorded else ['/upload'])
            if not recorded:
                peer.assert_called_once()
        finally:
            sent.set()
            child.stdin.close()
            await asyncio.wait_for(child.wait(), 5)


async def test_local_page_uses_independent_worker(connector, lookups, monkeypatch):
    loop = asyncio.get_running_loop()
    release = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        run = loop.run_in_executor
        monkeypatch.setattr(loop, 'run_in_executor', lambda executor, *args: run(executor or pool, *args))
        waiting = run(pool, release.wait, 5)
        async with _listener() as client:
            try:
                result = await asyncio.wait_for(client.get('/api/session'), 1.5)
            finally:
                release.set()
                await waiting
            assert result.status_code == 200 and result.json()['author_id'] == 'local'
            assert len(lookups) == 1


async def test_busy_origin_workers_have_one_deadline(bound, monkeypatch, caplog):
    _record()
    release = threading.Event()
    calls = []

    def busy(process, kind):
        calls.append(threading.get_ident())
        release.wait(5)
        return []

    monkeypatch.setattr(psutil.Process, 'net_connections', busy)
    async with _listener() as client:
        try:
            requests = [client.get('/api/session') for _ in range(3)]
            results = await asyncio.wait_for(asyncio.gather(*requests), 1.5)
            assert len(calls) == 2
            assert all(r.json()['author_id'] == 'local' for r in results)
            assert 'reason=lookup_timeout' in caplog.text
        finally:
            release.set()


async def test_unlisted_executable_permission_does_not_mark_scan_incomplete(bound, monkeypatch, caplog):
    attempted = threading.Event()

    def denied(process):
        attempted.set()
        raise psutil.AccessDenied(process.pid)

    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', denied)
    async with _listener() as client:
        assert await asyncio.to_thread(attempted.wait, 2)
        assert (await client.get('/api/session')).json()['author_id'] == 'local'
    assert 'reason=AccessDenied' not in caplog.text and 'reason=incomplete_scan' not in caplog.text


async def test_keep_alive_rechecks_provisional_local_after_scan(bound, monkeypatch, lookups):
    release = threading.Event()
    binary = remote_access._legacy_cloudflared_path()
    table = []

    def executable(process):
        release.wait(5)
        return str(binary)

    async def observe(scope, receive, send):
        table.append(scope['state'][local_origin._KEY].table)
        await ui.app(scope, receive, send)

    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', executable)
    async with _listener(observe) as client:
        try:
            first = await client.get('/api/session')
            assert first.json()['author_id'] == 'local'
        finally:
            release.set()

        async def wait_for_scan():
            while table[0]._scanning:
                await asyncio.sleep(.005)

        await asyncio.wait_for(wait_for_scan(), 2)
        second = await client.get('/api/session')
        assert first.extensions['network_stream'] is second.extensions['network_stream']
        _nonlocal(second)
        _nonlocal(await client.get('/api/session'))
        assert len(lookups) == 1


async def test_slow_configured_path_preserves_recorded_identity(bound, monkeypatch, caplog, tmp_path):
    path = str(tmp_path / 'bin' / 'custom')
    bound.remote_access.vibe_cloud.cloudflared_path = path
    bound.save()
    _record()
    release = threading.Event()
    canonical = local_origin._canonical

    def resolve(value):
        if str(value) == path:
            release.wait(5)
        return canonical(value)

    monkeypatch.setattr(local_origin, '_canonical', resolve)
    async with _listener() as client:
        try:
            _nonlocal(await asyncio.wait_for(client.get('/api/session'), 1.5))
            assert 'reason=FolderTimeout' in caplog.text
        finally:
            release.set()


async def test_unprepared_local_origin_is_counted_once(bound, caplog):
    async def observe(scope, receive, send):
        assert local_origin.allowed(scope) and local_origin.allowed(scope)
        await Response()(scope, receive, send)

    async with _listener(observe) as client:
        assert (await client.get('/')).status_code == 200
    assert sum('reason=unprepared' in message for message in caplog.messages) == 1


async def test_queued_peer_without_identity_keeps_local_decision(bound, monkeypatch, caplog):
    monkeypatch.setattr(local_caller, '_at_the_other_end', lambda *ends: None)
    with socket.create_server(('127.0.0.1', 0)) as server, socket.create_connection(server.getsockname()) as client:
        with server.accept()[0] as sock:
            client.sendall(b'queued')
            assert sock.recv(1, socket.MSG_PEEK)
            scope = {'client': sock.getpeername(), 'server': sock.getsockname(), 'state': {
                local_origin._KEY: local_origin._Connection(local_origin._Connectors(), sock),
            }}
            assert await local_origin.check(scope)
            assert 'reason=unidentified_peer' in caplog.text


async def test_keep_alive_shares_one_lookup_and_direct_policy(bound, lookups):
    _record()
    async with _listener() as client:
        first = await client.get('/api/session')
        second = await client.get('/api/desktop/local-instance')
        assert first.extensions['network_stream'] is second.extensions['network_stream']
        assert second.status_code == 403 and second.json()['error'] == 'direct_loopback_required'
        _nonlocal(first)
        assert len(lookups) == 1 and lookups[0][:2] == (os.getpid(), 'tcp')
        assert lookups[0][2] != threading.get_ident()


@pytest.mark.parametrize(('path', 'host'), [('/ws/echo', '127.0.0.1'), ('/ws/echo', 'alex.avibe.bot'),
                                         (surface_v1.LOOPBACK_CONVERSATIONS, '127.0.0.1')])
async def test_upgrade_uses_local_origin_before_route(bound, monkeypatch, path, host):
    _record()
    monkeypatch.setenv('VIBE_UI_ENABLE_WS_ECHO', 'yes')
    async with _listener() as client:
        with pytest.raises(InvalidStatus) as refused:
            async with connect(f'ws://{host}:{client.base_url.port}{path}', host='127.0.0.1', proxy=None):
                pytest.fail('upgrade accepted')
        response = refused.value.response
        assert response.status_code == 403
        if path != '/ws/echo':
            assert json.loads(response.body) == {'code': 'surface_unauthorized'}


async def test_terminal_delete_adapter_and_docker_loopback_share_connection(bound, monkeypatch):
    _record()
    monkeypatch.setenv('VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS', '1')
    monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_BIND_HOST', '127.0.0.1')
    monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_PEER_IPS', '127.0.0.1')
    results = []

    async def observe(scope, receive, send):
        await ui.app(scope, receive, send)
        with ui.app.test_request_context('/', method='DELETE', base_url='http://127.0.0.1') as req:
            req._request.scope.update(scope)
            adapter = ui._terminal_http_request_adapter()
            results.append((ui._is_local_request(bound), ui._is_direct_loopback_connection(),
                            ui._is_trusted_docker_loopback_request(), ui._websocket_is_local_request(adapter, bound)))

    async with _listener(observe) as client:
        await client.get('/api/session')
    assert results == [(False, False, False, False)]


async def test_unbound_loopback_origin_proxy(bound):
    V2Config.default().save()
    _record()
    async with _listener() as client:
        _nonlocal(await client.get('/api/session', headers={'X-Forwarded-Proto': 'https'}))
