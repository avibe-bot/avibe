"""Performance and safety contracts for loopback client reuse and stat-cached pairing origin."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
import secrets
import threading

import pytest

from config.v2_config import V2Config
from vibe import device_listener_readiness as proof


@asynccontextmanager
async def _keepalive_health_server(handler):
    """Serve HTTP/1.1 keep-alive /health responses and count accepted TCP connections."""
    stats = {'connections': 0, 'requests': 0}
    active_writers: set[asyncio.StreamWriter] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        stats['connections'] += 1
        active_writers.add(writer)
        try:
            while True:
                try:
                    raw = await reader.readuntil(b'\r\n\r\n')
                except asyncio.IncompleteReadError:
                    break
                stats['requests'] += 1
                lines = raw.decode('ascii').split('\r\n')
                assert lines[0] == 'GET /health HTTP/1.1'
                fields = dict(line.split(': ', 1) for line in lines[1:] if line)
                assert not {'authorization', 'cookie'} & {h.lower() for h in fields}
                response = await handler(fields, stats['requests'])
                if response is None:
                    # Simulate peer closing an idle keep-alive socket without replying.
                    break
                status_line, headers, body = response
                header_lines = [
                    f'{status_line}\r\n'.encode('ascii'),
                    b'Content-Type: application/json\r\n',
                    f'Content-Length: {len(body)}\r\n'.encode('ascii'),
                ]
                for key, value in headers.items():
                    val_bytes = value if isinstance(value, bytes) else value.encode('latin-1')
                    header_lines.append(key.encode('ascii') + b': ' + val_bytes + b'\r\n')
                header_lines.append(b'\r\n')
                writer.write(b''.join(header_lines) + body)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            active_writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, stats
    finally:
        for writer in list(active_writers):
            writer.close()
        server.close()
        await server.wait_closed()


def _write_config(home, *, host: str = '127.0.0.1', port: int) -> V2Config:
    config = V2Config.default()
    config.ui.setup_host = host
    config.ui.setup_port = port
    config.save()
    return config


@pytest.mark.asyncio
async def test_fresh_challenge_per_ticket_and_rejects_replay_wrong_ack_or_drift(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)

    generation = secrets.token_hex(16)
    listener = secrets.token_hex(16)
    challenges: list[str] = []
    mode = 'normal'
    saved_ack: dict[str, str] = {}

    async def identity():
        return {'device_staged_generation': generation}

    monkeypatch.setattr(proof.internal_client, 'health_identity', identity)

    async def handle(fields: dict[str, str], _req_no: int):
        nonlocal generation, saved_ack
        challenge = fields[proof.CHALLENGE]
        challenges.append(challenge)
        ack = await proof.acknowledgement(listener, challenge)
        if mode == 'normal':
            saved_ack = dict(ack)
        elif mode == 'replay':
            ack = dict(saved_ack)
        elif mode == 'wrong_ack':
            ack = {**ack, proof.ACK: '0' * 64}
        elif mode == 'non_ascii_ack':
            ack = {**ack, proof.ACK: b'\xff' * 64}
        elif mode == 'generation_drift':
            generation = secrets.token_hex(16)
        elif mode == 'origin_drift':
            _write_config(tmp_path / 'home', port=port + 1)
        # Emit Set-Cookie on every response to verify the reused client never stores or echoes cookies.
        headers = {**ack, 'Set-Cookie': 'vibe_csrf=stateless-probe-check; Path=/; HttpOnly'}
        return 'HTTP/1.1 200 OK', headers, b'{"status":"ok"}'

    async with _keepalive_health_server(handle) as (port, stats):
        _write_config(tmp_path / 'home', port=port)
        expected_origin = f'http://127.0.0.1:{port}'
        loop = asyncio.get_running_loop()
        for _ in range(4):
            result = await proof.ticket(listener=listener)
            assert result == (generation, listener, expected_origin)
        assert len(challenges) == 4
        assert len(set(challenges)) == 4
        assert stats['connections'] == 1
        assert len(proof._CLIENTS[id(loop)][1].client.cookies) == 0

        mode = 'replay'
        assert await proof.ticket(listener=listener) is False

        mode = 'wrong_ack'
        assert await proof.ticket(listener=listener) is False

        mode = 'non_ascii_ack'
        assert await proof.ticket(listener=listener) is False

        mode = 'generation_drift'
        assert await proof.ticket(listener=listener) is None

        mode = 'origin_drift'
        assert await proof.ticket(listener=listener) is None

        assert len(set(challenges)) == len(challenges)


@pytest.mark.asyncio
async def test_reuses_loop_client_and_handles_multiple_event_loops_without_closed_loop_error(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)

    generation = secrets.token_hex(16)
    listener = secrets.token_hex(16)

    async def identity():
        return {'device_staged_generation': generation}

    monkeypatch.setattr(proof.internal_client, 'health_identity', identity)

    async def handle(fields: dict[str, str], _req_no: int):
        ack = await proof.acknowledgement(listener, fields[proof.CHALLENGE])
        return 'HTTP/1.1 200 OK', ack, b'{"status":"ok"}'

    async with _keepalive_health_server(handle) as (port, stats):
        _write_config(tmp_path / 'home', port=port)
        expected_origin = f'http://127.0.0.1:{port}'
        loop = asyncio.get_running_loop()
        assert await proof.ticket(listener=listener) == (generation, listener, expected_origin)
        first_client = proof._CLIENTS[id(loop)][1].client

        for _ in range(3):
            assert await proof.ticket(listener=listener) == (generation, listener, expected_origin)
        assert proof._CLIENTS[id(loop)][1].client is first_client
        assert stats['connections'] == 1

        # Two distinct asyncio.run() loops must neither fail with "Event loop is closed"
        # nor retain closed loops once subsequent calls run.
        loop_results: list[tuple[object, int]] = []

        def run_isolated_loop() -> None:
            async def probe() -> tuple[object, int]:
                res = await proof.ticket(listener=listener)
                return res, id(asyncio.get_running_loop())

            loop_results.append(asyncio.run(probe()))

        for _ in range(2):
            worker = threading.Thread(target=run_isolated_loop)
            worker.start()
            while worker.is_alive():
                await asyncio.sleep(0.01)
            worker.join()

        assert loop_results[0][0] == (generation, listener, expected_origin)
        assert loop_results[1][0] == (generation, listener, expected_origin)
        assert loop_results[0][1] not in proof._CLIENTS

        # Next call on the live loop prunes the remaining closed worker loop entry.
        assert await proof.ticket(listener=listener) == (generation, listener, expected_origin)
        assert loop_results[1][1] not in proof._CLIENTS
        assert not any(
            (ref() is None or ref().is_closed())
            for ref, _ in list(proof._CLIENTS.values())
        )


@pytest.mark.asyncio
async def test_stale_pooled_connection_retries_once_with_fresh_challenge(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)

    generation = secrets.token_hex(16)
    listener = secrets.token_hex(16)
    seen_challenges: list[str] = []
    drop_next_request = False

    async def identity():
        return {'device_staged_generation': generation}

    monkeypatch.setattr(proof.internal_client, 'health_identity', identity)

    async def handle(fields: dict[str, str], _req_no: int):
        nonlocal drop_next_request
        seen_challenges.append(fields[proof.CHALLENGE])
        if drop_next_request:
            drop_next_request = False
            return None
        ack = await proof.acknowledgement(listener, fields[proof.CHALLENGE])
        return 'HTTP/1.1 200 OK', ack, b'{"status":"ok"}'

    async with _keepalive_health_server(handle) as (port, stats):
        _write_config(tmp_path / 'home', port=port)
        expected_origin = f'http://127.0.0.1:{port}'
        loop = asyncio.get_running_loop()

        # First call warms the pooled keep-alive connection.
        assert await proof.ticket(listener=listener) == (generation, listener, expected_origin)
        initial_client = proof._CLIENTS[id(loop)][1].client
        assert stats['connections'] == 1

        # Peer drops the pooled keep-alive socket right as the second probe arrives.
        drop_next_request = True
        assert await proof.ticket(listener=listener) == (generation, listener, expected_origin)

        # Retry used a brand-new challenge and replaced the stale client.
        assert len(seen_challenges) == 3
        assert len(set(seen_challenges)) == 3
        replaced_client = proof._CLIENTS[id(loop)][1].client
        assert replaced_client is not initial_client
        assert initial_client.is_closed
        assert stats['connections'] == 2

        # A brand-new client on a fresh event loop that has never completed a request must NOT retry.
        seen_challenges.clear()
        drop_next_request = True
        fresh_result: list[object] = []

        def run_fresh_loop() -> None:
            fresh_result.append(asyncio.run(proof.ticket(listener=listener)))

        worker = threading.Thread(target=run_fresh_loop)
        worker.start()
        while worker.is_alive():
            await asyncio.sleep(0.01)
        worker.join()

        assert fresh_result == [None]
        assert len(seen_challenges) == 1


@pytest.mark.asyncio
async def test_monkeypatching_origin_and_async_client_bypasses_caches(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)
    _write_config(tmp_path / 'home', port=15123)

    generation = secrets.token_hex(16)
    listener = secrets.token_hex(16)

    async def identity():
        return {'device_staged_generation': generation}

    monkeypatch.setattr(proof.internal_client, 'health_identity', identity)

    # Prime the real origin cache first so we verify monkeypatches bypass an already-warm cache.
    assert await proof._origin_service() == 'http://127.0.0.1:15123'

    # 1. Monkeypatching proof.origin_service_for_pairing bypasses the stat cache.
    current_origin = 'http://127.0.0.1:19001'
    with monkeypatch.context() as mp:
        mp.setattr(proof, 'origin_service_for_pairing', lambda: current_origin)
        assert await proof._origin_service() == 'http://127.0.0.1:19001'
        current_origin = 'http://127.0.0.1:19002'
        assert await proof._origin_service() == 'http://127.0.0.1:19002'

    # 2. Monkeypatching V2Config.load also bypasses the stat cache.
    with monkeypatch.context() as mp:
        custom = V2Config.default()
        custom.ui.setup_host = '127.0.0.1'
        custom.ui.setup_port = 19003
        mp.setattr(proof.V2Config, 'load', classmethod(lambda cls: custom))
        assert await proof._origin_service() == 'http://127.0.0.1:19003'

    # 3. Monkeypatching proof.httpx.AsyncClient bypasses the cached loopback client.
    created_clients: list[dict[str, object]] = []

    class FakeReply:
        def __init__(self, headers: dict[str, str]):
            self.status_code = 200
            self.headers = headers

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            created_clients.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        @asynccontextmanager
        async def stream(self, method: str, url: str, headers: dict[str, str]):
            assert method == 'GET'
            assert url == 'http://127.0.0.1:15123/health'
            ack = await proof.acknowledgement(listener, headers[proof.CHALLENGE])
            yield FakeReply(ack)

    monkeypatch.setattr(proof.httpx, 'AsyncClient', FakeAsyncClient)
    result = await proof.ticket(listener=listener)
    assert result == (generation, listener, 'http://127.0.0.1:15123')
    assert created_clients == [{'trust_env': False, 'timeout': 1, 'follow_redirects': False}]


@pytest.mark.asyncio
async def test_stat_cache_hits_and_invalidates_on_config_edit_and_env_override(tmp_path, monkeypatch):
    home1 = tmp_path / 'home1'
    home2 = tmp_path / 'home2'
    monkeypatch.setenv('AVIBE_HOME', str(home1))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)
    _write_config(home1, port=16100)

    # Clear cache before counting reads.
    with proof._ORIGIN_CACHE_LOCK:
        proof._ORIGIN_CACHE = None

    read_calls = 0
    real_read_revision = V2Config._read_revision.__func__

    @classmethod
    def counting_read_revision(cls, *args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return real_read_revision(cls, *args, **kwargs)

    monkeypatch.setattr(V2Config, '_read_revision', counting_read_revision)

    assert await proof._origin_service() == 'http://127.0.0.1:16100'
    assert read_calls == 1

    # Repeated calls with unchanged config & env hit the stat cache on POSIX.
    for _ in range(5):
        assert await proof._origin_service() == 'http://127.0.0.1:16100'
    if os.name == 'posix':
        assert read_calls == 1

    # Editing config.json invalidates the cache immediately.
    _write_config(home1, port=16200)
    assert await proof._origin_service() == 'http://127.0.0.1:16200'
    if os.name == 'posix':
        assert read_calls == 2

    # In-place file modification (same inode, changed size/mtime) also invalidates immediately.
    config_path = home1 / 'config' / 'config.json'
    config_path.write_text(
        config_path.read_text(encoding='utf-8').replace('16200', '16201'),
        encoding='utf-8',
    )
    os.utime(config_path, ns=(config_path.stat().st_atime_ns, config_path.stat().st_mtime_ns + 1_000_000))
    assert await proof._origin_service() == 'http://127.0.0.1:16201'
    if os.name == 'posix':
        assert read_calls == 3

    # VIBE_UI_PORT override invalidates immediately, and unsetting restores config port.
    monkeypatch.setenv('VIBE_UI_PORT', '17777')
    assert await proof._origin_service() == 'http://127.0.0.1:17777'
    monkeypatch.delenv('VIBE_UI_PORT')
    assert await proof._origin_service() == 'http://127.0.0.1:16201'

    # Switching HOME while AVIBE_HOME is explicit also invalidates the cache key so
    # source-checkout default-state guards cannot be bypassed by a stale entry.
    before_home_calls = read_calls
    monkeypatch.setenv('HOME', str(tmp_path / 'alt-home'))
    assert await proof._origin_service() == 'http://127.0.0.1:16201'
    if os.name == 'posix':
        assert read_calls == before_home_calls + 1

    # Switching AVIBE_HOME invalidates immediately.
    monkeypatch.setenv('AVIBE_HOME', str(home2))
    _write_config(home2, port=18888)
    assert await proof._origin_service() == 'http://127.0.0.1:18888'

    # Deleting config.json bypasses the cache and fails cleanly.
    (home2 / 'config' / 'config.json').unlink()
    with pytest.raises(FileNotFoundError):
        await proof._origin_service()


@pytest.mark.asyncio
async def test_localhost_origin_bypasses_stat_cache_for_dynamic_family_resolution(tmp_path, monkeypatch):
    """When ui.setup_host is 'localhost', origin resolution depends on dynamic loopback family
    lookup and must never be pinned in the stat cache; literal loopback IPs still hit the cache."""
    import socket

    home = tmp_path / 'home-localhost'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.delenv('VIBE_UI_PORT', raising=False)
    _write_config(home, host='localhost', port=19001)

    with proof._ORIGIN_CACHE_LOCK:
        proof._ORIGIN_CACHE = None

    resolver_mode = 'fail'

    def fake_getaddrinfo(host, port, *args, **kwargs):
        assert host == 'localhost'
        if resolver_mode == 'fail':
            raise socket.gaierror('temporary localhost lookup failure')
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('::1', 0, 0, 0))]

    # Keep _origin_cache_eligible() True so this exercises the real POSIX stat-cache path.
    monkeypatch.setattr(proof.socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(proof, '_DEFAULT_GETADDRINFO', fake_getaddrinfo)
    if os.name == 'posix':
        assert proof._origin_cache_eligible() is True

    # 1. Initial resolver failure falls back to IPv4 without pinning it in the stat cache.
    assert await proof._origin_service() == 'http://127.0.0.1:19001'

    # 2. Once localhost resolves as IPv6-only, the next lookup immediately sees [::1]:19001.
    resolver_mode = 'inet6'
    assert await proof._origin_service() == 'http://[::1]:19001'

    # 3. Bracketed/case-insensitive localhost spelling is also never cached.
    _write_config(home, host=' [LOCALHOST] ', port=19002)
    resolver_mode = 'fail'
    assert await proof._origin_service() == 'http://127.0.0.1:19002'
    resolver_mode = 'inet6'
    assert await proof._origin_service() == 'http://[::1]:19002'

    # 4. Literal loopback IP still hits the stat cache on POSIX.
    _write_config(home, host='127.0.0.1', port=19003)
    read_calls = 0
    real_read_revision = V2Config._read_revision.__func__

    @classmethod
    def counting_read_revision(cls, *args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return real_read_revision(cls, *args, **kwargs)

    monkeypatch.setattr(V2Config, '_read_revision', counting_read_revision)

    assert await proof._origin_service() == 'http://127.0.0.1:19003'
    for _ in range(3):
        assert await proof._origin_service() == 'http://127.0.0.1:19003'
    if os.name == 'posix':
        assert read_calls == 1


def test_prune_closed_clients_handles_reentrant_weakref_removal():
    """Cyclic GC triggering _remove_loop_entry under RLock must not raise RuntimeError."""

    class _FakeLoop:
        def __init__(self, closed: bool) -> None:
            self._closed = closed

        def is_closed(self) -> bool:
            return self._closed

    class _FakeClient:
        is_closed = False

    live_loop = _FakeLoop(closed=False)
    live_holder = proof._LoopClient(_FakeClient())
    victim_holder = proof._LoopClient(_FakeClient())
    trigger_holder = proof._LoopClient(_FakeClient())

    victim_id = -900001
    trigger_id = -900002
    live_id = -900003

    def victim_ref():
        return None

    def trigger_ref():
        # Simulate cyclic GC firing a weakref callback on the same thread during iteration.
        proof._remove_loop_entry(victim_id, victim_ref)
        return None

    def live_ref():
        return live_loop

    with proof._CLIENTS_LOCK:
        proof._CLIENTS[trigger_id] = (trigger_ref, trigger_holder)
        proof._CLIENTS[victim_id] = (victim_ref, victim_holder)
        proof._CLIENTS[live_id] = (live_ref, live_holder)
        try:
            proof._prune_closed_clients_locked()
            assert trigger_id not in proof._CLIENTS
            assert victim_id not in proof._CLIENTS
            assert proof._CLIENTS[live_id] == (live_ref, live_holder)
        finally:
            proof._CLIENTS.pop(trigger_id, None)
            proof._CLIENTS.pop(victim_id, None)
            proof._CLIENTS.pop(live_id, None)
