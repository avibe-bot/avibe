"""Local origin at the UI listener, including reuse and WebSocket upgrades."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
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
from storage.importer import ensure_sqlite_state
from tests.fixtures.device_serving_origin import joined_origin_scans
from tests.ui_server_test_helpers import _mock_interface, _save_config, remote_session_cookie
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


async def _client_pid(process: asyncio.subprocess.Process) -> int:
    pid = int(await asyncio.wait_for(process.stdout.readline(), 5))
    assert pid > 0
    return pid


@asynccontextmanager
async def _client_process(**env):
    # A separate client process can outlive several UI listeners.
    program = '''
import http.client, json, os, sys
print(os.getpid(), flush=True)
held = None
for line in sys.stdin:
    port, headers, keep, method, path, body = json.loads(line)
    conn = (held if keep else None) or http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    conn.request(method, path, body=body, headers=headers)
    reply = conn.getresponse()
    print(json.dumps([reply.status, reply.read().decode()]), flush=True)
    if keep:
        assert conn.sock is not None
        conn.auto_open = False
        held = conn
    else:
        conn.close()
'''
    process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', program, env={**os.environ, **env},
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def ask(client, headers=None, *, keep=False, method='GET', path='/api/session', body=None):
        process.stdin.write((json.dumps([client.base_url.port, headers or {}, keep, method, path, body]) + '\n').encode())
        await process.stdin.drain()
        status, body = json.loads(await asyncio.wait_for(process.stdout.readline(), 12))
        return httpx.Response(status, content=body)

    try:
        yield await _client_pid(process), ask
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


def test_connector_caller_across_service_restart(tmp_path, request):
    """A connector that outlived its service is still distinct from the person at the computer."""
    def observe(generation):
        result = subprocess.run(
            [sys.executable, '-m', 'tests.fixtures.connector_service', str(tmp_path), generation],
            cwd=Path(__file__).resolve().parents[1],
            env={**runtime.independent_process_env(None), 'AVIBE_HOME': str(tmp_path)},
            check=True, stdout=subprocess.PIPE, timeout=30,
        )
        service, peer, fields = json.loads(result.stdout)
        caller = local_caller.Caller(*fields)
        observed = caller._replace(session='present') if caller.session else caller
        request.node.user_properties.append((generation, repr(observed)))
        return service, peer, caller

    old, peer, before = observe('first')
    new, same_peer, after = observe('replacement')
    assert old != new and same_peer == peer
    assert before.agent == 'started by Avibe'
    assert after.agent == "Avibe's connector"


class _Program:
    """What ``_is_connector`` reads of a process."""

    def __init__(self, pid, started, program):
        self.pid, self._started, self._program = pid, started, program

    def create_time(self):
        return self._started

    def exe(self):
        if isinstance(self._program, Exception):
            raise self._program
        return str(self._program)


@pytest.mark.parametrize('damage', ['none', 'torn', 'removed', 'rewritten'])
def test_speed_drain_is_remote_to_a_fresh_listener_and_caller(bound, monkeypatch, damage):
    # Use no real connector and no executable fallback: the OS denies exe().
    from types import SimpleNamespace

    client = ('127.0.0.1', 32901)
    server = ('127.0.0.1', 32902)
    programs = {}
    for pid in (11, 12, 13):
        program = _Program(pid, float(pid), psutil.AccessDenied(pid))
        program.net_connections = lambda kind: [SimpleNamespace(laddr=client, raddr=server)]
        program.is_running = lambda: True
        programs[pid] = program
    monkeypatch.setattr(local_origin, '_process', programs.__getitem__)
    monkeypatch.setattr(psutil, 'pids', lambda: [])
    monkeypatch.setattr(runtime, 'process_create_time', lambda pid: programs[pid].create_time())
    slots = {k: {'pid': pid, 'started_at': float(pid)} for k, pid in [('active', 11), ('candidate', 12), ('draining', 13)]}
    slots['draining']['speed_drain'] = True
    remote_access._publish_handoff(slots)
    path = remote_access._state_path()
    if damage == 'torn':
        path.write_bytes(b'{')
    elif damage == 'removed':
        path.unlink()
    elif damage == 'rewritten':
        runtime.write_json(path, {'active': slots['active']})
    table = local_origin._Connectors()
    candidates, _ = table._refresh()
    for pid in ((11, 12, 13) if damage == 'none' else (13,)):
        peer = programs[pid]
        assert peer in candidates
        assert table.local(None, client, server) is local_origin._Origin.CONNECTOR
        assert local_caller._is_connector([peer])
    assert not local_origin._Origin.CONNECTOR.permits


@pytest.mark.parametrize('source', ['state', 'active', 'candidate', 'leaving'])
@pytest.mark.parametrize('payload', [None, b'valid', b'{', b'[]', b'{}', b'null', b'{"speed_drain":true,"pid":"bad"}',
                                     b'', b'0', b'-1', b'true', b'unreadable'])
def test_connector_record_contract_across_readers(bound, monkeypatch, source, payload):
    # A partial inventory may prove a connector, never a local peer or a successful stop.
    from vibe import install_generations
    path = dict(state=remote_access._state_path, active=remote_access._pid_path,
                candidate=remote_access._candidate_pid_path, leaving=remote_access._speed_owner_path)[source]()
    path.parent.mkdir(exist_ok=True, parents=True)
    assert path.parent == paths.get_runtime_dir()
    pid = 4242
    program = _Program(pid, 1000., '/managed/cloudflared')
    program._proc = program
    alive = {pid}
    monkeypatch.setattr(psutil, 'pids', lambda: [])
    monkeypatch.setattr(local_origin, '_process', lambda p: program)
    monkeypatch.setattr(local_origin._Binaries, 'matches', lambda self, name: name == os.path.normcase(program.exe()) and payload == b'valid')
    monkeypatch.setattr(remote_access, '_cloudflared_pid_state', lambda p: 'cloudflared' if p in alive else 'dead')
    monkeypatch.setattr(remote_access, '_recorded_connector_pid_is_newer', lambda *a: False)
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    monkeypatch.setattr(runtime, 'stop_pid', lambda p, **kw: alive.remove(p) is None)
    if payload == b'valid':
        if source in ('state', 'leaving'):
            runtime.write_json(path, {'pid': pid, 'started_at': 1000., 'speed_drain': True})
        else:
            path.write_text(str(pid))
    elif payload == b'unreadable':
        path.mkdir()
    elif payload is not None:
        path.write_bytes(payload)
    table = local_origin._Connectors()
    candidates, result = table._refresh()
    presence = remote_access.status(bound)['connector_presence']
    if payload is None:
        assert not candidates and not install_generations._connector_pids() and presence == 'stopped'
        assert not local_caller._is_connector([program]) and remote_access.stop_connector()['ok']
    elif payload == b'valid':
        assert program in candidates and local_caller._is_connector([program])
        assert install_generations._connector_pids() == {pid} and presence == 'running'
        assert remote_access.stop_connector()['ok'] and not alive
    else:
        assert result is local_origin._Origin.UNAVAILABLE and not result.settled
        with pytest.raises(local_caller.CallerGone):
            local_caller._is_connector([program])
        with pytest.raises(ValueError):
            install_generations._connector_pids()
        assert presence == 'unknown'
        assert not remote_access._reconcile_orphan_candidate_when_free()
        remote_access._reconcile_connector_lifecycle()
        for stop in (remote_access.stop_connector, lambda: remote_access.stop(bound)):
            answer = stop()
            assert not answer['ok'] and not answer['stopped'] and answer['error'] == 'cloudflared_process_unknown'
            assert path.is_dir() if payload == b'unreadable' else path.read_bytes() == payload
        assert alive == {pid}


def test_connector_is_known_by_its_record_or_its_program(bound, tmp_path, monkeypatch):
    state, browser = remote_access._state_path(), tmp_path / 'Applications' / 'Safari'
    managed = paths.get_runtime_dir() / 'cloudflared' / '2026.12.0' / 'cloudflared'
    configured = tmp_path / 'tools' / 'cloudflared'

    def known(*programs):
        return local_caller._is_connector(list(programs))

    # By its record: the number with its start. A parent counts as the process itself does.
    state.write_text(json.dumps({'schema_version': 2, 'active': {'pid': 4242, 'started_at': 1000.0}}))
    assert known(_Program(4242, 1001.5, browser))
    assert known(_Program(7, 50.0, browser), _Program(4242, 999.0, browser))
    # A number that is somebody else's by now counts for nothing: he is the person at his computer.
    assert not known(_Program(4242, 5000.0, browser))
    assert not known(_Program(4243, 1000.0, browser))
    # Two at the time of an exchange, and one that is being let go: each counts.
    state.write_text(json.dumps({'schema_version': 2, 'active': {'pid': 11, 'started_at': 100.0},
                                 'candidate': {'pid': 12, 'started_at': 200.0}, 'draining': {'pid': 13, 'started_at': 300.0}}))
    assert all(known(_Program(pid, started, browser)) for pid, started in ((11, 100.0), (12, 200.0), (13, 300.0)))
    assert not known(_Program(11, 200.0, browser))
    # No start written, or no record to read: by its program file, Avibe's own copy or the one the record names.
    for unreadable in ('{', '[]', json.dumps({'schema_version': 2, 'active': {'pid': 21}})):
        state.write_text(unreadable)
        assert known(_Program(21, 1.0, managed))
        assert known(_Program(21, 1.0, remote_access._legacy_cloudflared_path()))
        for other in (browser, tmp_path / 'other' / 'cloudflared'):
            if unreadable in ('{', '[]'):
                with pytest.raises(local_caller.CallerGone):
                    known(_Program(21, 1.0, other))
            else:
                assert not known(_Program(21, 1.0, other))
    state.unlink()
    assert known(_Program(21, 1.0, managed)) and not known(_Program(21, 1.0, configured))
    state.write_text(json.dumps({'schema_version': 2, 'binary_path': str(configured)}))
    assert known(_Program(21, 1.0, configured))
    # With no record, only a marker, which names a number and no start: the program the settings name is the connector's too.
    state.unlink()
    remote_access._pid_path().write_text('21')
    assert not known(_Program(21, 1.0, configured))
    bound.remote_access.vibe_cloud.cloudflared_path = str(configured)
    bound.save()
    assert known(_Program(21, 1.0, configured)) and not known(_Program(21, 1.0, browser))
    # A program that does not let us look is not taken for the connector; its record still counts.
    assert not known(_Program(21, 1.0, psutil.AccessDenied(21)))
    state.write_text(json.dumps({'schema_version': 2, 'active': {'pid': 21, 'started_at': 1.0}}))
    assert known(_Program(21, 1.0, psutil.AccessDenied(21)))


@pytest.mark.parametrize('blind', [False, True], ids=['seen at the listener', 'listener cannot look'])
async def test_connector_after_a_restart_does_not_answer_for_a_waiting_device(connector, monkeypatch, blind):
    """After the service was replaced the connector has no parent of Avibe's. It is refused where it arrives; and where that
    look finds nothing, where only the person answers. A browser at the computer is not refused there."""
    # As after a restart: nothing here descends from the service, and nobody in this test is an Agent's program.
    monkeypatch.setattr(local_caller, '_roots', set)
    monkeypatch.setattr(local_caller, '_session', lambda process: None)
    monkeypatch.setattr(local_caller, '_leader_is_ours', lambda pid, roots: False)
    monkeypatch.setattr(local_caller, '_kept_with_ours', lambda process, roots: False)
    if blind:
        # The listener's look at this connection ends without an answer, which never refuses by itself.
        monkeypatch.setattr(local_origin._Connection, '_run', AsyncMock(return_value=local_origin._Origin.UNAVAILABLE))
    await asyncio.to_thread(ensure_sqlite_state)
    answer = dict(method='POST', path='/api/devices/waiting/none', body=json.dumps({'yes': True}),
                  headers={'Content-Type': 'application/json'})
    async with _client_process() as (person, at_the_computer):
        monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), person, *_connector_pids()])
        async with _listener() as client:
            answer['headers'] |= {'Origin': str(client.base_url).rstrip('/'), 'Cookie': 'vibe_csrf_token=test',
                                  'X-Vibe-CSRF-Token': 'test'}
            listed = await connector(client, path='/api/devices/waiting')
            pressed = await connector(client, **answer)
            if blind:
                assert listed.status_code == 200
                assert (pressed.status_code, pressed.json()) == (403, {'error': 'device_access_forbidden'})
            else:
                _nonlocal(listed)
                _nonlocal(pressed)
            his = await at_the_computer(client, **answer)
            assert (his.status_code, his.json()) == (200, {'state': 'gone'})


def _connector_pids():
    state = json.loads(remote_access._state_path().read_text())
    return [record['pid'] for record in (state.get('active'), state.get('candidate')) if record]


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


async def test_signed_direct_session_and_events_skip_local_origin(bound, tmp_path, monkeypatch, lookups):
    from tests import test_direct_ingress as direct

    _record()
    cookie = remote_session_cookie(bound, 'reader@example.test', 'reader', role='member', access_source='email')
    session = f'{remote_access.SESSION_COOKIE_NAME}={cookie}'
    headers = {'Host': direct.HOSTNAME, 'Cookie': session, 'CF-Connecting-IP': '192.0.2.1', 'X-Forwarded-Proto': 'https'}
    async with _listener() as client:
        public = await client.get('/api/session', headers=headers)
        assert public.status_code == 200 and public.json()['authenticated']
        assert public.json()['sub'] == 'reader' and public.json()['instance_role'] == 'member'

    # The direct listener has no UI origin table. Count even attempted checks before socket enumeration.
    check, allowed = AsyncMock(wraps=local_origin.check), Mock(wraps=local_origin.allowed)
    monkeypatch.setattr(local_origin, 'check', check)
    monkeypatch.setattr(local_origin, 'allowed', allowed)
    marked = []

    async def observe(scope, receive, send):
        if scope.get(ui.DIRECT_INGRESS_SCOPE_KEY) is not None:
            marked.append(scope['type'])
        await ui.app(scope, receive, send)

    async with direct._running(observe, tmp_path) as harness:
        request = direct._request('/api/session', direct.HOSTNAME, f'Cookie: {session}')
        status, _, body = await asyncio.to_thread(direct._through_ingress, harness, request)
        assert status == 200 and body == public.content
        tls = direct._client_context(harness.certificate.cafile)
        status, sock = await asyncio.to_thread(direct._connect, harness.transport_port)
        assert status == 200
        async with connect(f'wss://{direct.HOSTNAME}/api/events', sock=sock, ssl=tls, server_hostname=direct.HOSTNAME,
                           proxy=None, origin=f'https://{direct.HOSTNAME}', additional_headers={'Cookie': session}) as ws:
            assert await asyncio.wait_for(ws.recv(), 5) == ': stream connected\n\n'
            assert '"via":"direct"' in await asyncio.wait_for(ws.recv(), 5)
    assert marked == ['http', 'websocket']
    assert check.call_count == allowed.call_count == 0
    assert not lookups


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


@pytest.mark.parametrize('transport', ['http', 'websocket'])
@pytest.mark.parametrize(('route', 'peer', 'inspection', 'admitted'), [
    ('proxy', '192.168.2.8', 'connector', False),
    ('proxy', '192.168.2.8', 'ordinary', True),
    ('proxy', '192.168.2.9', 'separate', True),
    ('bound-proxy', '192.168.2.8', 'connector', False),
    ('bound-proxy', '192.168.2.8', 'ordinary', True),
    ('proxy', '::ffff:192.168.2.8', 'connector', False),
    ('proxy', 'fe80::8', 'connector', False),
    ('setup', '192.168.2.3', 'connector', False),
    ('setup', '192.168.2.8', 'connector', False),
    ('setup', '192.168.2.8', 'ordinary', True),
    ('setup', '192.168.2.9', 'separate', True),
    ('setup', '192.168.2.8', 'unavailable', True),
    ('setup', '192.168.2.8', 'retry', False),
    ('setup', '192.168.2.8', 'interfaces-unavailable', True),
    ('setup', '192.168.2.8', 'interfaces-retry', False),
    ('forwarded-setup', '192.168.2.8', 'connector', False),
    ('forwarded-setup', '192.168.2.9', 'separate', True),
    ('wildcard', '192.168.2.8', 'connector', False),
    ('docker', '192.168.2.8', 'connector', False),
    ('docker', '192.168.2.9', 'separate', True),
    ('no-grant', '192.168.2.8', 'unused', False),
])
async def test_interface_origin(monkeypatch, transport, route, peer, inspection, admitted):
    config = V2Config.default()
    host = '192.168.2.3'
    config.ui.setup_host = '*' if route == 'wildcard' else host
    if route == 'bound-proxy':
        cloud = config.remote_access.vibe_cloud
        cloud.instance_id, cloud.backend_url = 'fixture', 'https://backend.test'
        monkeypatch.setattr(cloud, 'has_credential', lambda name: name == 'instance_secret')
    monkeypatch.setattr(ui, 'position_snapshot', lambda **kw: (config, ui.binding_state(config)))
    monkeypatch.setattr(ui, '_is_containerized_runtime', lambda: False)
    monkeypatch.setattr(ui, '_docker_default_gateway_addresses', lambda: set())
    monkeypatch.delenv('VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS', raising=False)
    headers = {}
    if route in ('proxy', 'bound-proxy', 'forwarded-setup'):
        monkeypatch.setenv(ui.TRUSTED_PROXY_IPS_ENV, '192.168.2.0/24,fe80::8')
        monkeypatch.setenv(ui.TRUSTED_PUBLIC_ORIGINS_ENV, 'https://desk.example.test')
        headers = {'x-forwarded-host': host if route == 'forwarded-setup' else 'desk.example.test',
                   'x-forwarded-proto': 'https', 'x-forwarded-for': '192.168.2.8' if peer == '192.168.2.9' else '192.168.2.9'}
        host = 'localhost'
    if route in ('docker', 'no-grant'):
        host = 'localhost'
    if route == 'docker':
        monkeypatch.setenv('VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS', '1')
        monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_BIND_HOST', host)
        monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_PEER_IPS', peer)

    client = (peer, 50123)
    server = ('fe80::3' if peer == 'fe80::8' else '192.168.2.3', 5123)
    interfaces = [SimpleNamespace(family=socket.AF_INET, address=ip, netmask='255.255.255.0')
                  for ip in ('192.168.2.3', '192.168.2.8')]
    interfaces.append(SimpleNamespace(family=socket.AF_INET6, address='fe80::8%en0'))
    enumerated, inspected = [], []

    def addresses():
        enumerated.append(threading.get_ident())
        if inspection == 'interfaces-unavailable':
            raise PermissionError()
        if inspection == 'interfaces-retry':
            raise OSError(errno.EMFILE, 'test')
        return {'en0': interfaces}

    def rows(kind):
        inspected.append(threading.get_ident())
        if inspection == 'unavailable':
            raise psutil.AccessDenied()
        if inspection == 'retry':
            raise OSError(errno.EMFILE, 'test')
        if inspection == 'ordinary':
            return []
        address = peer.removeprefix('::ffff:') + ('%en0' if peer == 'fe80::8' else '')
        return [SimpleNamespace(laddr=(address, client[1]), raddr=server)]

    monkeypatch.setattr(psutil, 'net_if_addrs', addresses)
    process = SimpleNamespace(pid=42, net_connections=rows, is_running=lambda: True)
    table = local_origin._Connectors()
    monkeypatch.setattr(table, '_refresh', lambda: ((process,), local_origin._Origin.LOCAL))
    monkeypatch.setattr(local_origin, '_process', lambda pid: process)
    monkeypatch.setattr(local_origin, '_connected', lambda sock: True)
    monkeypatch.setattr(local_origin, '_unread', lambda sock: 0)
    connection = local_origin._Connection(table, None)
    decisions = []

    async def observe(scope, receive, send):
        conn = ui.HTTPConnection(scope)
        decisions.append(ui._websocket_is_local_request(conn, config))
        if transport == 'http':
            with ui.app.test_request_context('/') as req:
                req._request.scope.update(scope)
                decisions.append(ui._is_local_request(config))
                assert not ui._is_direct_loopback_connection()
                if 'setup' in route or route == 'wildcard':
                    decisions.append(ui._is_setup_host_request(config))

    with ui.app.test_request_context('/api/session', base_url='http://' + host, headers=headers) as req:
        scope = dict(req._request.scope, type=transport, client=client, server=server,
                     state={local_origin._KEY: connection})
        send = AsyncMock()
        await ui._SetupNetworkMiddleware(observe)(scope, AsyncMock(), send)
    if route == 'bound-proxy' and not admitted:
        assert not decisions
        refusal = send.await_args_list[0].args[0]
        assert refusal.get('status') == 503 if transport == 'http' else refusal.get('code') == 1008
    else:
        assert decisions and all(value is admitted for value in decisions)
    assert len(inspected) == int(inspection in ('connector', 'ordinary', 'retry', 'unavailable'))
    assert threading.get_ident() not in inspected + enumerated
    if peer == server[0] or inspection == 'unused':
        assert not enumerated
    if inspection.endswith(('unavailable', 'retry')):
        assert connection.lookup is None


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
import os, socket, sys
port, size, closed = map(int, sys.argv[1:])
print(os.getpid(), flush=True)
if sys.stdin.readline().strip() != 'start':
    sys.exit(0)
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
            pid = await _client_pid(child)
            if recorded:
                _record(pid)
            child.stdin.write(b'start\n')
            assert await asyncio.wait_for(child.stdout.readline(), 5) in (b'ready\n', b'ready\r\n')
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
    peer = stack.enter_context(socket.create_connection(server.getsockname()[:2], timeout=2))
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
    from config import connector_records
    paths_open = connector_records.open_snapshot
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

    monkeypatch.setattr(connector_records, 'open_snapshot', open_file)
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


async def test_clock_steps_keep_connector_and_local_opens_settled(connector, monkeypatch, lookups):
    scans = Mock(wraps=psutil.pids)
    monkeypatch.setattr(psutil, 'pids', scans)
    original = psutil.Process.create_time
    connections = []

    async def observe(scope, receive, send):
        connections.append(scope['state'][local_origin._KEY])
        await ui.app(scope, receive, send)

    async with _listener(observe) as client, httpx.AsyncClient(base_url=client.base_url, trust_env=False) as held:
        _nonlocal(await connector(client, keep=True))
        await _settled(connections[0].table)
        assert scans.call_count == 1
        before = await held.get('/api/session')
        assert before.json()['author_id'] == 'local'
        assert connections[-1].lookup.result() is local_origin._Origin.LOCAL
        for step in (15, -15, 7200, -7200):
            monkeypatch.setattr(psutil.Process, 'create_time', lambda process, delta=step: original(process) + delta)
            lookups.clear()
            same = await held.get('/api/session')
            assert same.extensions['network_stream'] is before.extensions['network_stream']
            assert same.json()['author_id'] == 'local' and not lookups
            replies = await asyncio.gather(*(client.get('/api/session', headers={'Connection': 'close'})
                                             for _ in range(3)))
            assert all(r.status_code == 200 and r.json()['author_id'] == 'local' for r in replies)
            _nonlocal(await connector(client, keep=True))
            _nonlocal(await connector(client))
            assert scans.call_count == 1 and len(lookups) == 4


async def test_repeated_hint_preserves_recorded_start(bound):
    _record()
    state = json.loads(remote_access._state_path().read_text())
    state.update(candidate={'pid': os.getpid(), 'started_at': True}, draining={'pid': os.getpid()})
    remote_access._state_path().write_text(json.dumps(state))
    async with _listener() as client:
        _nonlocal(await client.get('/api/session'))


async def test_replaced_identity_rechecks_record_and_scan(bound, monkeypatch):
    _record()
    scans = Mock(wraps=psutil.pids)
    monkeypatch.setattr(psutil, 'pids', scans)
    table = local_origin._Connectors()
    await _settled(table)
    original = psutil.Process._get_ident
    monkeypatch.setattr(psutil.Process, '_get_ident', lambda p: (p.pid, original(p)[1] + 1))
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        assert not await local_origin.check(scope)
        await _settled(table)
        assert scans.call_count == 2
        assert not await local_origin.check({**scope, 'state': {local_origin._KEY: scope['state'][local_origin._KEY]}})


@pytest.mark.skipif(os.name != 'posix', reason='POSIX unreaped child')
@pytest.mark.parametrize('initial', [True, False], ids=['already-exited', 'exit-after-publication'])
async def test_unreaped_connector_does_not_repeat_discovery(bound, monkeypatch, initial):
    table = local_origin._Connectors()
    publish = Mock(wraps=table._publish)
    scans = Mock(wraps=table._scan)
    monkeypatch.setattr(table, '_publish', publish)
    monkeypatch.setattr(table, '_scan', scans)
    with subprocess.Popen([sys.executable, '-I', '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE) as child:
        process = psutil.Process(child.pid)
        _record(child.pid)
        monkeypatch.setattr(psutil, 'pids', lambda: [child.pid])
        if not initial:
            await _settled(table)
            assert process in table._known
        child.stdin.close()

        async def exited():
            while process.status() != psutil.STATUS_ZOMBIE:
                await asyncio.sleep(.01)

        await asyncio.wait_for(exited(), 5)
        with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
            if not initial:
                assert await local_origin.check(_accepted(stack, server, table))
            await _settled(table)
            assert not table._known
            for _ in range(3):
                scope = _accepted(stack, server, table)
                assert await local_origin.check(scope)
                assert scope['state'][local_origin._KEY].lookup.result() is local_origin._Origin.LOCAL
            assert process.status() == psutil.STATUS_ZOMBIE
            assert publish.call_count == scans.call_count == (1 if initial else 2)


async def test_two_workers_reconsider_same_lifetime_once(bound, monkeypatch):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    publish = Mock(wraps=table._publish)
    scans = Mock(wraps=table._scan)
    monkeypatch.setattr(table, '_publish', publish)
    monkeypatch.setattr(table, '_scan', scans)
    both = threading.Barrier(2, timeout=3)

    def disappeared(process, kind):
        both.wait()
        raise psutil.NoSuchProcess(process.pid)

    monkeypatch.setattr(psutil.Process, 'net_connections', disappeared)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scopes = [_accepted(stack, server, table) for _ in range(2)]
        assert all(await asyncio.gather(*(local_origin.check(scope) for scope in scopes)))
        await _settled(table)
        assert publish.call_count == scans.call_count == 1
        assert not table._known
        follow = _accepted(stack, server, table)
        assert await local_origin.check(follow)
        assert follow['state'][local_origin._KEY].lookup.result() is local_origin._Origin.LOCAL


async def test_process_gone_after_socket_match_is_not_settled(bound, monkeypatch):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    monkeypatch.setattr(psutil.Process, 'is_running', lambda process: False)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        assert not await local_origin.check(scope)
        assert scope['state'][local_origin._KEY].lookup is None


async def test_origin_dependencies_ready_before_lookup(bound, monkeypatch):
    import builtins

    _record()
    table = local_origin._Connectors()
    await _settled(table)
    original = builtins.__import__

    def exhausted(name, globals=None, *args, **kwargs):
        if globals is vars(local_origin):
            raise ImportError(f'dlopen failed with errno={errno.EMFILE}')
        return original(name, globals, *args, **kwargs)

    holder = Mock(wraps=local_caller._at_the_other_end)
    monkeypatch.setattr(local_caller, '_at_the_other_end', holder)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        peer = stack.enter_context(socket.create_connection(server.getsockname(), timeout=2))
        sock = stack.enter_context(server.accept()[0])
        sock.settimeout(2)
        peer.sendall(b'x')
        assert sock.recv(1, socket.MSG_PEEK) == b'x'
        monkeypatch.setattr(builtins, '__import__', exhausted)
        assert not await local_origin.check(scope)
        assert scope['state'][local_origin._KEY].lookup is not None
        # A miss with pending bytes goes through both socket reads and holder resolution.
        monkeypatch.setattr(next(iter(table._known)), 'net_connections', lambda kind: [])
        result = await asyncio.to_thread(table.local, sock, sock.getpeername(), sock.getsockname())
        holder.assert_called_once()
        assert result is local_origin._Origin.CONNECTOR


async def test_missing_origin_dependency_at_install_keeps_serving(bound, monkeypatch, caplog):
    prepare = Mock(side_effect=ImportError('private-details'))
    monkeypatch.setattr(local_origin, '_prepare', prepare)
    tables = []

    async def observe(scope, receive, send):
        tables.append(scope['state'][local_origin._KEY].table)
        await ui.app(scope, receive, send)

    async with _listener(observe) as client:
        for _ in range(3):
            assert (await client.get('/api/session')).json()['author_id'] == 'local'
    assert prepare.call_count == 1 and tables[0]._counts['prepare_failed'] == 3
    assert 'reason=ImportError' in caplog.text and 'private-details' not in caplog.text
    assert caplog.messages.count('Local origin inspection off until next start: ImportError') == 1


@pytest.mark.parametrize('part', ['socket', 'caller', 'home', 'settings'])
async def test_optional_origin_dependency_preserves_recorded_connector(bound, monkeypatch, caplog, part):
    _record()
    monkeypatch.setattr(local_origin, f'_prepare_{part}', Mock(side_effect=ImportError('unavailable')))
    async with _listener() as client:
        _nonlocal(await client.get('/api/session'))
    assert 'reason=ImportError' in caplog.text and 'off until next start' not in caplog.text


@pytest.mark.parametrize('failure', [OSError(errno.EMFILE, 'test'), MemoryError(),
                                     ImportError(f'dlopen failed (errno={errno.EMFILE})'),
                                     RuntimeError("can't start new thread")])
async def test_preparation_retries_pressure_on_next_lookup(bound, monkeypatch, caplog, failure):
    _record()
    prepare = local_origin._prepare
    attempts = []

    def transient():
        attempts.append(1)
        if len(attempts) <= 2:
            raise failure
        prepare()

    monkeypatch.setattr(local_origin, '_prepare', transient)
    table = local_origin._Connectors()
    table.start()
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table)
        conn = scope['state'][local_origin._KEY]
        assert not await local_origin.check(scope)
        assert len(attempts) == 2 and conn.lookup is None
        assert not await local_origin.check({**scope, 'state': {local_origin._KEY: conn}})
        assert len(attempts) == 3 and conn.lookup.result() is local_origin._Origin.CONNECTOR
    assert 'off until next start' not in caplog.text


def test_origin_install_and_native_socket_reads(bound):
    table = local_origin._Connectors()
    assert table._ready and not table._missing
    with socket.create_server(('127.0.0.1', 0)) as server, socket.create_connection(server.getsockname()) as peer:
        with server.accept()[0] as sock:
            sock.settimeout(2)
            assert local_origin._connected(sock) and local_origin._unread(sock) == 0
            peer.sendall(b'x')
            assert sock.recv(1, socket.MSG_PEEK) == b'x'
            assert local_origin._unread(sock) == 1


@pytest.mark.parametrize(('read', 'error', 'retry'), [('_connected', 10054, True), ('_unread', 10057, True),
                                                       ('_connected', 10055, True), ('_unread', 10042, False)])
def test_winsock_saved_error(monkeypatch, read, error, retry):
    import ctypes

    def os_error(value):
        exc = OSError()
        exc.winerror = value
        return exc

    load = Mock(return_value=SimpleNamespace(WSAIoctl=Mock(return_value=-1), ioctlsocket=Mock(return_value=-1)))
    ffi = Mock(wraps=ctypes, WinDLL=load, get_last_error=lambda: error, WinError=os_error)
    ffi.c_ulong = ctypes.c_ulong
    api = local_origin._bind_winsock(ffi)
    load.assert_called_once_with('ws2_32', use_last_error=True)
    monkeypatch.setattr(local_origin, '_winsock', api, raising=False)
    monkeypatch.setattr(local_origin, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(local_origin, 'ctypes', ffi, raising=False)
    with pytest.raises(OSError) as caught:
        getattr(local_origin, read)(SimpleNamespace(fileno=lambda: 7))
    assert caught.value.winerror == error
    assert (local_origin._failure(caught.value, socket_read=True) is local_origin._Origin.RETRY) is retry


@pytest.mark.parametrize('source', ['file', 'tree'])
async def test_executable_file_identity_across_spellings(bound, monkeypatch, tmp_path, source):
    if source == 'tree':
        directory = paths.get_runtime_dir() / 'cloudflared'
        directory.mkdir()
        alias = directory.with_name('CloudFlared')
        if not alias.exists():
            alias.symlink_to(directory, target_is_directory=True)
        binary = alias / 'previous' / 'cloudflared'
        binary.parent.mkdir()
    else:
        configured = tmp_path / 'Connector'
        configured.touch()
        binary = tmp_path / 'connector'
        if not binary.exists():
            binary.hardlink_to(configured)
        bound.remote_access.vibe_cloud.cloudflared_path = str(configured)
        bound.save()
    binary.touch()
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(binary))
    table = local_origin._Connectors()
    await _settled(table)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert not await local_origin.check(_accepted(stack, server, table))


async def test_slow_executable_only_holds_its_own_folder_read(bound, monkeypatch, tmp_path):
    from core.folder_health import read_folder_sync

    head = tmp_path / 'one' / 'cloudflared'
    other = tmp_path / 'two' / 'other'
    slow = tmp_path / 'three' / 'cloudflared'
    for path in (head, other, slow):
        path.parent.mkdir()
        path.touch()
    remote_access._state_path().write_text(json.dumps({'binary_path': str(head)}))
    entered, release = threading.Event(), threading.Event()
    original = local_origin._file_id
    reads = []

    def identity(path):
        reads.append(path)
        if path == os.path.normcase(slow):
            entered.set()
            release.wait(5)
        return original(path)

    monkeypatch.setattr(local_origin, '_file_id', identity)
    async with _client_process() as (second, _), _client_process() as (third, _):
        names = {os.getpid(): str(head), second: str(other), third: str(slow)}
        monkeypatch.setattr(psutil, 'pids', lambda: list(names))
        monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: names[process.pid])
        table = local_origin._Connectors()
        try:
            await _settled(table)
            assert entered.is_set() and not release.is_set()
            assert {p.pid for p in table._known} == {os.getpid()}
            assert await asyncio.to_thread(read_folder_sync, os.path.normcase(head), head.is_file, timeout=.5)
            assert os.path.normcase(other) not in reads
            assert table._scan_result is local_origin._Origin.UNAVAILABLE
        finally:
            release.set()


@pytest.mark.parametrize('candidate', [False, True])
async def test_pid_file_identifies_executable_before_scan(bound, monkeypatch, candidate):
    binary = remote_access._legacy_cloudflared_path()
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(binary))
    monkeypatch.setattr(psutil, 'pids', lambda: [])
    table = local_origin._Connectors()
    await _settled(table)
    path = remote_access._candidate_pid_path() if candidate else remote_access._pid_path()
    path.write_text(str(os.getpid()))
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert not await local_origin.check(_accepted(stack, server, table))


@pytest.mark.parametrize('retry', [False, True], ids=['generation-changed', 'retry-scan'])
async def test_process_scan_repeated_when_needed(bound, monkeypatch, tmp_path, retry):
    started, release = threading.Event(), threading.Event()
    binary = tmp_path / 'tool'
    binary.touch()
    attempts = []

    def processes():
        attempts.append(1)
        if len(attempts) == 1:
            if retry:
                raise OSError(errno.EMFILE, 'test')
            started.set()
            release.wait(5)
        return [os.getpid()]

    monkeypatch.setattr(psutil, 'pids', processes)
    monkeypatch.setattr(type(psutil.Process()._proc), 'exe', lambda process: str(binary))
    table = local_origin._Connectors()
    if retry:
        remote_access._state_path().write_text(json.dumps({'binary_path': str(binary)}))
        await _settled(table)
    else:
        try:
            await asyncio.to_thread(table._refresh)
            assert await asyncio.to_thread(started.wait, 2)
            remote_access._state_path().write_text(json.dumps({'binary_path': str(binary)}))
            await asyncio.to_thread(table._refresh)
        finally:
            release.set()
    await _settled(table)
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        assert not await local_origin.check(_accepted(stack, server, table))
        assert len(attempts) == 2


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


async def test_unrecorded_half_close_uses_accepted_socket(bound):
    table = local_origin._Connectors()
    await _settled(table)
    with socket.create_server(('127.0.0.1', 0)) as server, socket.create_connection(server.getsockname()) as peer:
        with server.accept()[0] as sock:
            sock.settimeout(1)
            peer.shutdown(socket.SHUT_WR)
            assert sock.recv(1) == b''
            verdict = await asyncio.to_thread(table.local, sock, sock.getpeername(), sock.getsockname())
            assert verdict is local_origin._Origin.RETRY


async def test_gone_peer_gets_health_body_without_device_headers(ready_listener, monkeypatch):
    remote_access._state_path().unlink()
    monkeypatch.setattr(ui, '_DEVICE_LISTENER', 'c' * 32)
    table = local_origin._Connectors()
    await _settled(table)
    sent = []

    async def capture(message):
        sent.append(message)

    # The request is already buffered when its peer leaves. Deliver it to the app even on EOF.
    with ExitStack() as stack, socket.create_server(('127.0.0.1', 0)) as server:
        scope = _accepted(stack, server, table, finished=True)
        sock = scope['state'][local_origin._KEY].sock
        sock.settimeout(1)
        assert sock.recv(32) == b'queued' and sock.recv(1) == b''
        scope.update(path='/health', scheme='http', http_version='1.1', query_string=b'',
                     headers=[(b'host', b'localhost'), (proof.CHALLENGE.lower().encode(), b'd' * 32)])
        await ui.app(scope, AsyncMock(return_value={'type': 'http.request', 'body': b''}), capture)
    headers = httpx.Headers(sent[0]['headers'])
    assert sent[0]['status'] == 200 and json.loads(sent[1]['body']) == {'status': 'ok'}
    assert proof.ACK not in headers and proof.LISTENER not in headers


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


async def test_mail_action_checks_origin_before_caller(bound, monkeypatch):
    caller = Mock(side_effect=local_caller.CallerGone)
    monkeypatch.setattr(local_caller, 'local_caller', caller)
    async with _listener() as client:
        headers = {'Origin': str(client.base_url).rstrip('/'), 'Connection': 'close',
                   'Cookie': 'vibe_csrf_token=test', 'X-Vibe-CSRF-Token': 'test'}
        path = '/api/mail/friends/add'
        assert (await client.post(path, headers=headers, json={})).json() == {'error': 'later'}
        _record()
        _nonlocal(await client.post(path, headers=headers, json={}))
        assert caller.call_count == 1


@pytest.mark.parametrize('mapped', [False, True], ids=['ipv6-loopback', 'ipv4-mapped'])
async def test_connector_loopback_address_forms(bound, mapped):
    _record()
    table = local_origin._Connectors()
    await _settled(table)
    address, family = (('127.0.0.1', 0), socket.AF_INET) if mapped else (('::1', 0), socket.AF_INET6)
    with ExitStack() as stack, socket.create_server(address, family=family) as server:
        scope = _accepted(stack, server, table)
        if mapped:
            for key in ('client', 'server'):
                scope[key] = ('::ffff:127.0.0.1', scope[key][1])
        assert not await local_origin.check(scope)
        assert scope['state'][local_origin._KEY].lookup.result() is local_origin._Origin.CONNECTOR


async def test_docker_bridge_origin_never_looks_up_processes(bound, monkeypatch, lookups):
    _record()
    _mock_interface(monkeypatch, '172.17.0.2', 24, 'eth0')
    monkeypatch.setenv('VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS', '1')
    monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_BIND_HOST', '127.0.0.1')
    monkeypatch.setenv('VIBE_REMOTE_DOCKER_LOOPBACK_PEER_IPS', '172.17.0.1')

    async def bridge(scope, receive, send):
        await ui.app({**scope, 'client': ('172.17.0.1', scope['client'][1])}, receive, send)

    async with _listener(bridge) as client:
        response = await client.get('/api/session')
        assert response.status_code == 200 and not response.json()['remote']
        assert not lookups


@pytest.mark.parametrize('path', ['/api/events', '/api/terminal/test', '/show/test/__vite_hmr'])
async def test_connector_websocket_routes_use_local_origin(bound, path, lookups):
    _record()
    connections = []

    async def observe(scope, receive, send):
        connections.append(scope['state'][local_origin._KEY])
        await ui.app(scope, receive, send)

    async with _listener(observe) as client:
        origin = str(client.base_url).rstrip('/')
        with pytest.raises(InvalidStatus) as refused:
            async with connect(f'ws://127.0.0.1:{client.base_url.port}{path}', origin=origin, proxy=None):
                pytest.fail('upgrade accepted')
        assert refused.value.response.status_code == 403
        assert len(lookups) == 1 and connections[0].lookup.result() is local_origin._Origin.CONNECTOR


async def test_http_then_websocket_reuses_origin(bound, lookups):
    import http.client

    _record()

    def exchange(port):
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            client.request('GET', '/api/session')
            reply = client.getresponse()
            assert reply.status == 503 and json.loads(reply.read())['error'] == 'remote_access_host_mismatch'
            client.auto_open = False
            client.request('GET', '/api/events', headers={
                'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Origin': f'http://127.0.0.1:{port}',
                'Sec-WebSocket-Key': 'dGhlIHNhbXBsZSBub25jZQ==', 'Sec-WebSocket-Version': '13',
            })
            assert client.getresponse().status == 403
        finally:
            client.close()

    async with _listener() as client:
        await asyncio.to_thread(exchange, client.base_url.port)
    assert len(lookups) == 1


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
