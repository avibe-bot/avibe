"""Local origin at the UI listener, including reuse and WebSocket upgrades."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
import errno
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
from tests.fixtures.device_serving_origin import joined_origin_scans
from tests.ui_server_test_helpers import _save_config, remote_session_cookie
from vibe import device_listener_readiness as proof, local_caller, local_origin, remote_access, runtime, ui_server as ui


@pytest.fixture
def listed_pids(monkeypatch):
    original = psutil.pids
    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid()])
    with joined_origin_scans(monkeypatch):
        yield original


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


def _accepted(stack, server, table, *, finished=False, payload=b'queued'):
    peer = stack.enter_context(socket.create_connection(server.getsockname(), timeout=2))
    sock = stack.enter_context(server.accept()[0])
    scope = {'type': 'http', 'method': 'GET', 'path': '/api/session', 'client': sock.getpeername(),
             'server': sock.getsockname(), 'state': {local_origin._KEY: local_origin._Connection(table, sock)}}
    if finished:
        assert peer.send(payload) > 0
        peer.close()
    return scope


async def _settled(table):
    await asyncio.to_thread(table._refresh)

    async def wait():
        while table._scanning:
            await asyncio.sleep(.005)

    await asyncio.wait_for(wait(), 2)


async def test_busy_origin_workers_have_one_deadline(bound, monkeypatch, caplog):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    release = threading.Event()
    calls = []

    def busy(process, kind):
        calls.append(threading.get_ident())
        release.wait(6)
        return []

    monkeypatch.setattr(psutil.Process, 'net_connections', busy)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        closed = [_accepted(stack, server, table, finished=True) for _ in range(36)]
        live = _accepted(stack, server, table)
        next_request = {**live, 'state': live['state'].copy()}
        try:
            start = time.monotonic()
            batch = [*closed[:18], live, *closed[18:]]
            results = await asyncio.wait_for(asyncio.gather(*(local_origin.check(s) for s in batch)), 4)
            assert not any(results[:18] + results[19:])
            assert 1.9 <= time.monotonic() - start and len(calls) == 2
            assert 'reason=lookup_timeout' in caplog.text
        finally:
            release.set()
        assert await local_origin.check(next_request)
        assert len(calls) == 3


@pytest.mark.parametrize(('case', 'status', 'checks'), [
    ('connector', 503, 1), ('local', 200, 1), ('permission', 200, 2), ('unsupported', 200, 2),
    ('unexpected', 200, 2), ('interrupted', 200, 2), ('thread', 503, 2), ('memory', 503, 2),
    ('process', 503, 2), ('record', 503, 1), ('pid', 503, 1), ('candidate_pid', 503, 1),
])
async def test_origin_outcomes_and_lifetime(bound, monkeypatch, case, status, checks):
    _record()
    failure = OSError(errno.EMFILE, 'test')
    files = {'record': remote_access._state_path(), 'pid': remote_access._pid_path(),
             'candidate_pid': remote_access._candidate_pid_path()}
    paths_open = Path.open
    original = psutil.Process.net_connections
    calls = []
    fail = False

    def open_file(path, *args, **kwargs):
        if fail and path == files.get(case):
            raise failure
        return paths_open(path, *args, **kwargs)

    def sockets(process, kind):
        calls.append(process.pid)
        if case == 'connector':
            return original(process, kind=kind)
        if fail and case not in files and case != 'local':
            raise {'permission': psutil.AccessDenied(), 'unsupported': OSError(errno.ENOPROTOOPT, 'test'),
                   'unexpected': RuntimeError(), 'interrupted': InterruptedError(errno.EINTR, 'test'),
                   'thread': RuntimeError("can't start new thread"), 'memory': MemoryError(), 'process': failure}[case]
        return []

    monkeypatch.setattr(Path, 'open', open_file)
    monkeypatch.setattr(psutil.Process, 'net_connections', sockets)
    async with _listener() as client:
        # Finish the first scan on a separate connection before the two requests.
        await client.get('/api/session', headers={'Connection': 'close'})
        calls.clear()
        fail = True
        first = await client.get('/api/session')
        fail = False
        second = await client.get('/api/session')
        assert first.extensions['network_stream'] is second.extensions['network_stream']
        assert first.status_code == status
        assert second.status_code == (503 if case == 'connector' else 200)
        assert len(calls) == checks


@pytest.mark.parametrize('source', ['intact', 'record', 'empty', 'pid', 'candidate_pid', 'settings',
                                    'process', 'named', 'volume'])
async def test_local_session_with_partial_sources(bound, monkeypatch, tmp_path, caplog, source):
    release = threading.Event()
    if source in ('record', 'empty'):
        remote_access._state_path().write_text('{' if source == 'record' else '')
    elif source in ('pid', 'candidate_pid'):
        (remote_access._pid_path() if source == 'pid' else remote_access._candidate_pid_path()).write_text('')
    elif source == 'settings':
        paths.get_config_path().write_text('{')
    elif source in ('process', 'named'):
        if source == 'named':
            _record(offset=-500)
        monkeypatch.setattr(type(psutil.Process()._proc), 'exe', Mock(side_effect=RuntimeError()))
    elif source == 'volume':
        path = str(tmp_path / 'bin' / 'custom')
        bound.remote_access.vibe_cloud.cloudflared_path = path
        bound.save()
        original = local_origin._canonical

        def resolve(value):
            if str(value) == path:
                release.wait(5)
            return original(value)

        monkeypatch.setattr(local_origin, '_canonical', resolve)
    try:
        async with _listener() as client:
            for _ in range(4):
                reply = await client.get('/api/session', headers={'Connection': 'close'})
                assert reply.status_code == 200 and reply.json()['author_id'] == 'local'
        if source != 'intact':
            assert any('Local origin inspection unavailable' in line and 'incomplete_scan' not in line
                       for line in caplog.messages)
    finally:
        release.set()


async def test_connector_executable_with_partial_sources(bound, monkeypatch, lookups):
    remote_access._state_path().write_text('{')
    remote_access._pid_path().write_text('')
    async with _client_process() as (pid, ask):
        scanned = threading.Event()

        def binaries(process):
            if process.pid != pid:
                raise RuntimeError()
            scanned.set()
            return str(paths.get_runtime_dir() / 'cloudflared/versions/previous/cloudflared')

        monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), pid])
        monkeypatch.setattr(type(psutil.Process()._proc), 'exe', binaries)
        async with _listener() as client:
            assert await asyncio.to_thread(scanned.wait, 2)
            assert (await client.get('/api/session')).status_code == 200
            _nonlocal(await ask(client))
            assert any(process == pid for process, _, _ in lookups)


async def test_path_resolution_retry_on_same_connection(bound, monkeypatch, tmp_path):
    path = str(tmp_path / 'bin' / 'custom')
    bound.remote_access.vibe_cloud.cloudflared_path = path
    bound.save()
    original = local_origin._canonical
    clock = Mock(return_value=100.)
    monkeypatch.setattr(local_origin, 'time', SimpleNamespace(monotonic=clock))
    attempts = []

    def resolve(value):
        if str(value) == path:
            attempts.append(clock())
            if len(attempts) == 1:
                from core.folder_health import FolderTimeout
                raise FolderTimeout(path, started=True)
        return original(value)

    monkeypatch.setattr(local_origin, '_canonical', resolve)
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: original(path))
    table = local_origin._Connectors()
    await _settled(table)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        live = _accepted(stack, server, table)

        async def request():
            return await local_origin.check({**live, 'state': live['state'].copy()})

        assert await request()
        clock.return_value = 129.9
        assert await request() and attempts == [100.]
        clock.return_value = 130.1
        await _settled(table)
        assert attempts == [100., 130.1] and not await request()


@pytest.mark.parametrize('read', ['_connected', '_unread'])
@pytest.mark.parametrize(('error', 'local'), [(errno.ECONNRESET, False), (errno.EBADF, False),
                                             (errno.ENOPROTOOPT, True), (errno.EMFILE, False)])
async def test_socket_read_failure(bound, monkeypatch, read, error, local):
    monkeypatch.setattr(local_origin, read, Mock(side_effect=OSError(error, 'test')))
    table = local_origin._Connectors()
    await _settled(table)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        assert await local_origin.check(scope) is local
        assert scope['state'][local_origin._KEY].lookup is None


@pytest.mark.parametrize('error', [psutil.NoSuchProcess, psutil.ZombieProcess])
async def test_missing_candidate_and_missing_holder(bound, monkeypatch, error):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    monkeypatch.setattr(psutil, 'Process', Mock(side_effect=error(os.getpid())))
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert await local_origin.check(_accepted(stack, server, table))
        monkeypatch.setattr(local_origin, '_unread', lambda sock: 1)
        monkeypatch.setattr(local_caller, '_at_the_other_end', lambda *pair: os.getpid())
        assert not await local_origin.check(_accepted(stack, server, table))


async def test_candidate_rows_check_ports_then_addresses(bound, monkeypatch, caplog):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        client, endpoint = scope['client'], scope['server']
        rows = [SimpleNamespace(laddr=('unavailable', 0), raddr=endpoint),
                SimpleNamespace(laddr=('127.0.0.2', client[1]), raddr=endpoint)]
        monkeypatch.setattr(psutil.Process, 'net_connections', lambda process, kind: rows)
        assert await local_origin.check(scope)
        assert scope['state'][local_origin._KEY].lookup is not None
        assert 'reason=ValueError' not in caplog.text
        rows.extend([SimpleNamespace(laddr=('unavailable', client[1]), raddr=endpoint),
                     SimpleNamespace(laddr=client, raddr=endpoint)])
        assert not await local_origin.check({**scope, 'state': {local_origin._KEY: local_origin._Connection(
            table, scope['state'][local_origin._KEY].sock)}})


async def test_resource_failure_precedes_partial_read(bound, monkeypatch):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    monkeypatch.setattr(psutil.Process, 'net_connections', Mock(side_effect=OSError(errno.ENFILE, 'test')))
    monkeypatch.setattr(local_origin, '_unread', Mock(side_effect=NotImplementedError()))
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert not await local_origin.check(_accepted(stack, server, table))


async def test_current_worker_lifetimes(bound, monkeypatch, caplog):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    original = psutil.Process.net_connections
    gates = [threading.Event(), threading.Event()]
    started = [threading.Event(), threading.Event()]
    entered = []
    clock = Mock(return_value=100.)
    monkeypatch.setattr(local_origin, 'time', SimpleNamespace(monotonic=clock))

    def held(process, kind):
        index = len(entered)
        entered.append(clock())
        if index < 2:
            started[index].set()
            gates[index].wait(5)
        return original(process, kind=kind)

    monkeypatch.setattr(psutil.Process, 'net_connections', held)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        waiting = []
        try:
            for index in range(2):
                clock.return_value += 61
                waiting.append(asyncio.create_task(local_origin.check(_accepted(stack, server, table))))
                assert await asyncio.to_thread(started[index].wait, 1)
            clock.return_value += 59
            recent = asyncio.create_task(local_origin.check(_accepted(stack, server, table)))
            waiting.append(recent)
            await asyncio.wait({recent}, timeout=.03)
            assert not recent.done()
            clock.return_value += 2
            live = _accepted(stack, server, table)
            after = {**live, 'state': live['state'].copy()}
            assert await asyncio.wait_for(local_origin.check(live), .5)
            assert live['state'][local_origin._KEY].lookup is None and 'reason=workers_stalled' in caplog.text
            gates[0].set()
            assert not await waiting[0] and not await recent
            assert not await local_origin.check(after) and len(entered) == 4
        finally:
            for gate in gates:
                gate.set()
            await asyncio.gather(*waiting)


async def test_busy_pool_tracks_individual_work(bound, monkeypatch):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    original = psutil.Process.net_connections
    # Keep both slots occupied for 16 simulated seconds, one second per pair.
    clock = Mock(return_value=100.)
    monkeypatch.setattr(local_origin, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(local_origin, '_STALLED_AFTER', 10., raising=False)
    gates = [threading.Event() for _ in range(16)]
    calls = []

    def brief(process, kind):
        calls.append(clock())
        gates[(len(calls) - 1) // 2].wait(3)
        return original(process, kind=kind)

    monkeypatch.setattr(psutil.Process, 'net_connections', brief)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        pending = []
        try:
            for index, gate in enumerate(gates):
                pending.extend(asyncio.create_task(local_origin.check(_accepted(stack, server, table))) for _ in range(2))
                if index:
                    await asyncio.sleep(.005)
                    gates[index - 1].set()
                for _ in range(100):
                    if len(calls) == len(pending):
                        break
                    await asyncio.sleep(.005)
                assert len(calls) == len(pending)
                clock.return_value += 1
        finally:
            for gate in gates:
                gate.set()
            results = await asyncio.gather(*pending)
        assert not any(results) and calls[-1] - calls[0] == 15


async def test_queued_clients_and_local_request(bound, monkeypatch, listed_pids):
    monkeypatch.setattr(psutil, 'pids', listed_pids)
    _record()
    results = []
    connected = local_origin._connected
    queued = set()
    # Hold the state observation at established while the body is still queued.
    monkeypatch.setattr(local_origin, '_connected', lambda sock: sock in queued or connected(sock))

    async def observe(scope, receive, send):
        table = scope['state'][local_origin._KEY].table
        with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            closed = [_accepted(stack, server, table, finished=True, payload=b'x' * 65536) for _ in range(40)]
            queued.update(s['state'][local_origin._KEY].sock for s in closed)
            batch = [local_origin.check(s) for s in closed]
            batch.insert(20, ui.app(scope, receive, send))
            results.extend(await asyncio.gather(*batch))

    async with _client_process() as (_, ask), _listener(observe) as client:
        reply = await ask(client)
        assert reply.status_code == 200 and reply.json()['author_id'] == 'local'
    assert results == [False] * 20 + [None] + [False] * 20


async def test_completed_worker_after_loop_pause(bound, monkeypatch, caplog):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    loop = asyncio.get_running_loop()
    finished = threading.Event()

    def pause():
        assert finished.wait(1)
        time.sleep(3)

    def sockets(process, kind):
        loop.call_soon_threadsafe(pause)
        time.sleep(.001)
        finished.set()
        return []

    monkeypatch.setattr(psutil.Process, 'net_connections', sockets)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert await local_origin.check(_accepted(stack, server, table))
        assert finished.is_set() and 'reason=lookup_timeout' not in caplog.text


@pytest.fixture
def ready_listener(bound, monkeypatch):
    monkeypatch.setenv('AVIBE_DESKTOP_RUNTIME_ID', 'a' * 64)
    monkeypatch.setattr(runtime, 'resolve_service_owner_pid', lambda **kwargs: os.getpid())
    monkeypatch.setattr(runtime, 'service_instance_migrating', lambda pid: False)
    monkeypatch.setattr(runtime, 'database_migration_in_progress', lambda: False)
    monkeypatch.setattr('storage.lock.migration_lock_state', lambda path: 'free')
    monkeypatch.setattr('vibe.internal_client.health_identity', AsyncMock(return_value={
        'desktop_runtime_id': 'a' * 64, 'device_staged_generation': 'b' * 32,
    }))
    _record()
    return {'schema_version': 1, 'product': 'avibe', 'ready': True, 'desktop_runtime_id': 'a' * 64}


@pytest.mark.parametrize('adoption', [False, True], ids=['after-receipt', 'adoption'])
async def test_startup_probes_with_both_workers_busy(ready_listener, adoption, lookups, caplog):
    release = threading.Event()
    jobs = [local_origin._WORKERS.submit(lambda: release.wait(6)) for _ in range(2)]
    try:
        async with _listener() as client:
            if adoption:
                assert await asyncio.wait_for(asyncio.to_thread(runtime.ui_server_compatible, '127.0.0.1',
                                                                client.base_url.port), 1.5)
            else:
                reply = await asyncio.wait_for(client.get('/ready'), 1.5)
                assert reply.status_code == 200 and reply.json() == ready_listener
            assert not lookups and 'reason=lookup_timeout' not in caplog.text and 'reason=unprepared' not in caplog.text
    finally:
        release.set()
        await asyncio.gather(*(asyncio.wrap_future(job) for job in jobs))


async def test_exact_get_probes_do_not_set_connection_origin(ready_listener, lookups, caplog):
    async with _listener() as client:
        first = await client.get('/ready')
        assert first.json() == ready_listener
        assert (await client.get('/health')).json() == {'status': 'ok'}
        assert not lookups and 'reason=unprepared' not in caplog.text
        next_reply = await client.get('/api/session')
        assert first.extensions['network_stream'] is next_reply.extensions['network_stream']
        _nonlocal(next_reply)
        for method, path in [('POST', '/ready'), ('HEAD', '/health'), ('GET', '/ready/'), ('GET', '/%68ealth')]:
            assert (await client.request(method, path, headers={'Connection': 'close'})).status_code == 503


async def test_health_challenge_follows_request_origin(ready_listener, monkeypatch):
    monkeypatch.setattr(ui, '_DEVICE_LISTENER', 'c' * 32)
    attempts = Mock(side_effect=[psutil.AccessDenied(), OSError(errno.EMFILE, 'test'), []])
    monkeypatch.setattr(psutil.Process, 'net_connections', attempts)
    async with _listener() as client:
        for expected in (True, False, True):
            r = await client.get('/health', headers={proof.CHALLENGE: 'd' * 32})
            assert r.status_code == 200 and r.json() == {'status': 'ok'}
            assert (proof.ACK in r.headers) is expected and (proof.LISTENER in r.headers) is expected
        assert attempts.call_count == 3


async def test_first_device_probe_during_scan(ready_listener, monkeypatch):
    remote_access._state_path().unlink()
    monkeypatch.setattr(ui, '_DEVICE_LISTENER', 'c' * 32)
    started, release = threading.Event(), threading.Event()
    calls = []

    def executable(process):
        started.set()
        release.wait(5)
        return sys.executable

    async def observe(scope, receive, send):
        calls.append(scope['path'])
        await ui.app(scope, receive, send)

    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', executable)
    async with _listener(observe) as client:
        monkeypatch.setenv('VIBE_UI_PORT', str(client.base_url.port))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            ticket = await ui.device_listener_ticket()
            assert ticket == ('b' * 32, 'c' * 32, str(client.base_url).rstrip('/'))
            assert calls == ['/health']
        finally:
            release.set()


async def test_health_challenge_on_connector_connection(ready_listener, monkeypatch, lookups):
    monkeypatch.setattr(ui, '_DEVICE_LISTENER', 'c' * 32)
    async with _listener() as client:
        invalid = await client.get('/health', headers={proof.CHALLENGE: 'invalid'})
        assert not lookups and proof.ACK not in invalid.headers and proof.LISTENER not in invalid.headers
        session = await client.get('/api/session')
        _nonlocal(session)
        reply = await client.get('/health', headers={proof.CHALLENGE: 'd' * 32})
        assert invalid.extensions['network_stream'] is session.extensions['network_stream'] is reply.extensions['network_stream']
        assert reply.status_code == 200 and reply.json() == {'status': 'ok'}
        assert proof.ACK not in reply.headers and proof.LISTENER not in reply.headers
        assert len(lookups) == 1


async def test_signed_origin_probe_policy(ready_listener, lookups):
    headers = {'Host': 'alex.avibe.bot', 'CF-Ray': 'test', 'Accept': 'application/json'}
    async with _listener() as client:
        assert (await client.get('/health', headers=headers)).json() == {'status': 'ok'}
        ready = await client.get('/ready', headers=headers)
        assert ready.status_code == 401 and ready.json()['error'] == 'remote_access_login_required'
        assert not lookups
        assert (await client.get('/ready')).json() == ready_listener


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
    table = local_origin._Connectors()
    await _settled(table)
    monkeypatch.setattr(local_caller, '_at_the_other_end', lambda *ends: None)
    with socket.create_server(('127.0.0.1', 0)) as server, socket.create_connection(server.getsockname()) as client:
        with server.accept()[0] as sock:
            client.sendall(b'queued')
            assert sock.recv(1, socket.MSG_PEEK)
            scope = {'client': sock.getpeername(), 'server': sock.getsockname(), 'state': {
                local_origin._KEY: local_origin._Connection(table, sock),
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
