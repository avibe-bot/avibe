"""Transport controls for the serving-origin acknowledgement (not shipping startup evidence)."""

import asyncio
import secrets
from contextlib import asynccontextmanager

import pytest

from vibe import device_listener_readiness as proof


@pytest.mark.asyncio
async def test_only_the_current_responder_at_the_effective_origin_is_ready(monkeypatch):
    generation = secrets.token_hex(16)
    origin = None
    replacement = None
    old_reply = None

    async def identity():
        return {'device_staged_generation': generation}

    monkeypatch.setattr(proof.internal_client, 'health_identity', identity)
    monkeypatch.setattr(proof, 'origin_service_for_pairing', lambda: origin)

    @asynccontextmanager
    async def listen(listener, port=0):
        async def serve(reader, writer):
            nonlocal old_reply, generation, origin
            try:
                headers = (await reader.readuntil(b'\r\n\r\n')).decode('ascii').split('\r\n')
                assert headers[0] == 'GET /health HTTP/1.1'
                fields = dict(h.split(': ', 1) for h in headers[1:] if h)
                assert not {'authorization', 'cookie'} & {h.lower() for h in fields}
                ack = await proof.acknowledgement(listener, fields[proof.CHALLENGE]) if listener else {}
                if replacement == 'replay':
                    ack = old_reply
                elif replacement == 'restart':
                    generation = secrets.token_hex(16)
                elif replacement == 'move':
                    origin = other
                else:
                    old_reply = ack
                writer.write(('HTTP/1.1 200 OK\r\nContent-Length: 0\r\n' + ''.join(
                    f'{k}: {v}\r\n' for k, v in ack.items()) + '\r\n').encode('ascii'))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(serve, '127.0.0.1', port) as server:
            yield server.sockets[0].getsockname()[1]

    first, second = secrets.token_hex(16), secrets.token_hex(16)
    async with listen(first) as port, listen(second) as other_port:
        original, other = (f'http://127.0.0.1:{p}' for p in (port, other_port))
        origin = original
        assert await proof.ready(listener=first)
        assert not await proof.ready(listener=second)
        replacement = 'replay'
        assert not await proof.ready(listener=first)
        replacement = 'restart'
        assert not await proof.ready(listener=first)
        replacement = 'move'
        assert not await proof.ready(listener=first)
        replacement = None
        assert not await proof.ready(listener=first)
        assert await proof.ready(listener=second)
    origin = original
    assert not await proof.ready(listener=first)
    async with listen(None, port):  # released /health on the very same port
        assert not await proof.ready(listener=first)
    async with listen(second, port):
        assert not await proof.ready(listener=first)
        assert await proof.ready(listener=second)
