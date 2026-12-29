"""Public liveness must not queue behind ordinary UI work or a stalled home."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import socket
import threading
from types import SimpleNamespace

import anyio
import httpx
import pytest

from config import paths
from storage import lock
from tests.test_bound_network_position import HOST, LAN, LAN_PEER, _bind, _unbound
from vibe import device_listener_readiness as proof, runtime, ui_server


@pytest.fixture
def bound(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    # A tunnel-enabled bind checks the peer against the actual interface mask.
    lan = SimpleNamespace(family=socket.AF_INET, address='192.168.2.3', netmask='255.255.255.0')
    monkeypatch.setattr(ui_server.psutil, 'net_if_addrs', lambda: {'fixture': [lan]})
    config = _bind(_unbound())
    config.remote_access.vibe_cloud.enabled = True
    config.remote_access.vibe_cloud.public_url = 'https://alex.avibe.bot'
    config.save()
    return config


def client(origin=HOST, *, direct=False):
    async def app(scope, receive, send):
        if direct:
            scope[ui_server.DIRECT_INGRESS_SCOPE_KEY] = {'peer': 'fixture'}
        await ui_server.app(scope, receive, send)

    peer = LAN_PEER['REMOTE_ADDR'] if origin == LAN else '127.0.0.1'
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 1234)), base_url=origin)


@pytest.mark.parametrize('road', ['local', 'lan', 'public', 'direct', 'listener'])
async def test_busy_default_pool(bound, monkeypatch, road):
    origin = {'lan': LAN, 'public': 'https://alex.avibe.bot', 'direct': 'https://alex.avibe.bot'}.get(road, HOST)
    headers = {}
    if road == 'listener':
        monkeypatch.setattr(ui_server, '_DEVICE_LISTENER', 'a' * 32)
        headers[proof.CHALLENGE] = 'b' * 32

        ipc = proof.internal_client
        endpoint = ipc.control_ipc.ControlIpcClientEndpoint('unix')
        monkeypatch.setattr(ipc, '_resolve_generation', lambda path: (endpoint, None))
        identity = {'ok': True, 'service': 'vibe-remote-internal', 'version': 1, 'device_staged_generation': 'c' * 32}
        async def controller(request):
            # A busy Controller can still answer well within the ticket deadline.
            await asyncio.sleep(.2)
            return httpx.Response(200, json=identity)

        transport = httpx.MockTransport(controller)
        monkeypatch.setattr(ipc, '_async_transport', lambda endpoint: transport)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait, 5)
    try:
        async with client(origin, direct=road == 'direct') as http:
            if road == 'local':
                assert (await asyncio.wait_for(http.get('/api/session'), 1)).status_code == 200
            limiter = anyio.to_thread.current_default_thread_limiter()
            monkeypatch.setattr(limiter, 'total_tokens', 1)
            async with limiter:
                response = await asyncio.wait_for(http.get('/health', headers=headers), .4)
            assert response.status_code == 200 and response.json() == {'status': 'ok'}
            if road == 'listener':
                assert response.headers[proof.LISTENER] == 'a' * 32 and response.headers[proof.ACK]
    finally:
        release.set()
        await busy
        if road == 'listener' and (holder := ipc._unary_clients.get(id(loop))):
            await holder.retire()


async def test_pipelined_status_keeps_nonrecovering_admission(bound, monkeypatch):
    # A server can schedule the next request from send(), before the previous
    # middleware unwinds. Separate clients alone never exercise that handoff.
    reads = []
    original = ui_server.position_snapshot

    def snapshot(*, recover=True):
        reads.append(recover)
        return original(recover=recover)

    monkeypatch.setattr(ui_server, 'position_snapshot', snapshot)
    async with client(LAN) as remote:
        pending = []

        async def pipeline(scope, receive, send):
            async def forward(message):
                if message['type'] == 'http.response.body' and not message.get('more_body'):
                    pending.append(asyncio.create_task(remote.get('/api/vault/agent/status')))
                await send(message)

            await ui_server.app(scope, receive, forward)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pipeline), base_url=HOST) as local:
            assert (await local.get('/health')).status_code == 200
        assert (await pending[0]).status_code == 503
        assert reads == [False]


async def test_stalled_proof_is_omitted(bound, monkeypatch):
    monkeypatch.setattr(ui_server, '_DEVICE_LISTENER', 'a' * 32)
    release = threading.Event()
    monkeypatch.setattr(proof.internal_client, '_resolve_generation', lambda path: release.wait(5))
    try:
        async with client() as http:
            response = await asyncio.wait_for(http.get('/health', headers={proof.CHALLENGE: 'b' * 32}), 1.2)
            assert response.json() == {'status': 'ok'} and proof.ACK not in response.headers
    finally:
        release.set()


async def test_stuck_phase_one_read_for_a_hundred_questions(bound, monkeypatch):
    release = threading.Event()
    reads = []

    def stalled(path):
        reads.append(threading.get_ident())
        release.wait(5)
        return 'free'

    monkeypatch.setattr(lock, 'migration_lock_state', stalled)
    try:
        async with client() as http:
            first = await asyncio.wait_for(http.get('/health'), .3)
            assert first.json() == {'status': 'ok'}
            replies = await asyncio.wait_for(asyncio.gather(*(http.get('/health') for _ in range(100))), 2)
            assert all(reply.json() == {'status': 'ok'} for reply in replies)
            assert len(reads) == 1 and reads[0] != threading.get_ident()
    finally:
        release.set()


async def test_live_phase_survives_an_unreadable_lock(bound, monkeypatch):
    async with client() as http:
        async def phase():
            return (await asyncio.wait_for(http.get('/health'), .3)).json().get('phase')

        assert await phase() is None
        with lock.MigrationFileLock(lock.migration_lock_path_for(paths.get_sqlite_state_path())):
            await asyncio.sleep(1.05)
            assert await phase() == 'database_migrating'
        with monkeypatch.context() as patch:
            patch.setattr(lock, 'migration_lock_state', lambda path: 'unknown')
            await asyncio.sleep(1.05)
            assert await phase() == 'database_migrating'
        await asyncio.sleep(1.05)
        assert await phase() is None
        monkeypatch.setattr(lock, 'migration_lock_state', lambda path: 'unknown')
        await asyncio.sleep(1.05)
        assert await phase() is None
        assert runtime.database_migration_in_progress()


async def test_stalled_admission_is_shared_but_never_reused(bound, monkeypatch):
    original = ui_server.position_snapshot
    release = threading.Event()
    reads = []

    def snapshot(**kwargs):
        reads.append(1)
        release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(ui_server, 'position_snapshot', snapshot)
    async with client(LAN) as http:
        try:
            replies = await asyncio.wait_for(asyncio.gather(*(http.get('/health') for _ in range(8))), 1.5)
            assert all(reply.status_code == 503 for reply in replies)
            assert len(reads) == 1
        finally:
            release.set()
        assert (await http.get('/health')).status_code == 200
        # A reset published between calls must override the last good read.
        paths.get_remote_binding_reset_path().touch()
        assert (await http.get('/health')).status_code == 503
        assert len(reads) >= 2
