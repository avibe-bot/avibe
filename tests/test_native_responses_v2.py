"""The opted-in Hub requires v2 before any create; not a test of the engine's provider writer."""

import json
from uuid import UUID

import aiohttp
import pytest
from websockets.asyncio.client import ClientConnection

from tests import test_native_responses_gateway as gw
from tests.test_vibey_agent import engine  # noqa: F401


@pytest.mark.parametrize('fault', ['v1-only', 'bare-ready', 'wrong-type', 'cap-case', 'cap-list', 'version',
                                   'version-type', 'generation', 'model', 'bool-epoch', 'extra', 'duplicate'])
async def test_required_v2_refuses_without_a_single_create(engine, tmp_path, monkeypatch, fault):
    def render(frame):
        if fault == 'bare-ready':
            return json.dumps({k: v for k, v in frame.items() if k not in {'capability', 'engine_version'}})
        if fault == 'duplicate':
            return '{"capability":"wrong",' + json.dumps(frame)[1:]
        patch = {'wrong-type': {'type': 'native.event'}, 'cap-case': {'capability': 'responses.native.V2'},
                 'cap-list': {'capability': ['responses.native.v2']}, 'version': {'engine_version': gw.ENGINE_VERSION+'0'},
                 'version-type': {'engine_version': 1}, 'generation': {'generation': 'not-a-uuid'},
                 'model': {'model': 'other/route'}, 'bool-epoch': {'registration_epoch': True}, 'extra': {'observation': {}}}
        return json.dumps({**frame, **patch.get(fault, {})})

    reads = []
    original_recv = ClientConnection.recv

    async def observed_recv(sock, *args, **kwargs):
        reads.append(sock.subprotocol)
        return await original_recv(sock, *args, **kwargs)

    monkeypatch.setattr(ClientConnection, 'recv', observed_recv)
    protocol = 'responses.native.v1' if fault == 'v1-only' else 'responses.native.v2'
    async with gw.fixture_hub(tmp_path, monkeypatch, protocol=protocol, ready_frame=render) as hub, aiohttp.ClientSession() as client:
        hop = await gw.launch(hub, gw.claim(engine, 'session_v2', 'turn_v2'))
        gw.accept(engine, 'turn_v2')
        result, = await gw.exchange(client, hop)
        gw.assert_http_handback(result)  # Pre-write only. No v1 retry or other model write by the negotiator.
        assert reads == ([] if fault == 'v1-only' else ['responses.native.v2'])
        assert hub.offers == [('responses.native.v2',)] and not hub.frames and not hub.gateway._native.pool._entries


async def test_v2_seed_then_delta_uses_local_correlation_and_peer_byte_receipt(engine, tmp_path, monkeypatch):
    async with gw.fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await gw.launch(hub, gw.claim(engine, 'session_v2', 'turn_v2'))
        gw.accept(engine, 'turn_v2')
        seed = (await gw.exchange(client, hop))[-1]
        assert seed['disposition'] == 'committed'
        delta = (await gw.exchange(client, hop, seed['parent'], items=('next',)))[-1]
        assert delta['disposition'] == 'committed' and hub.offers == [('responses.native.v2',)]
        first, second = hub.frames
        assert 'previous_response_id' not in first and second['previous_response_id'] == seed['parent']['response']
        assert second['input'] == ['next'] and first['event_id'] != second['event_id']
        for local, result in zip(hub.frames, (seed, delta), strict=True):
            assert str(UUID(local['event_id'])) == local['event_id']
            def size(frame):
                return len(json.dumps(frame, separators=(',', ':'), ensure_ascii=False).encode())
            assert 0 < result['frame_bytes'] == size({k: v for k, v in local.items() if k != 'event_id'}) < size(local)


@pytest.mark.parametrize('version', [None, '', '   '])
async def test_unnameable_managed_version_cannot_send_native(engine, tmp_path, monkeypatch, version):
    async with gw.fixture_hub(tmp_path, monkeypatch) as hub:
        hub.supervisor._generation.runtime_version = version
        selected = await gw.resolved_launch(hub, gw.claim(engine, 'session_v2', 'turn_v2'))
        assert selected.native_responses_grant is None and not hub.offers and not hub.frames


@pytest.mark.parametrize('when', ['after-grant', 'after-ready', 'before-commit'])
async def test_managed_version_is_pinned_through_the_write_and_commit(engine, tmp_path, monkeypatch, when):
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with gw.fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await gw.launch(hub, gw.claim(engine, 'session_v2', 'turn_v2'))
        gw.accept(engine, 'turn_v2')
        def replace_running_version():
            # Isolate just the independently observed managed version; keep worker/config, model and socket identical.
            hub.supervisor._generation.runtime_version = gw.ENGINE_VERSION + '.different'
        if when == 'after-grant':
            replace_running_version()
        elif when == 'after-ready':
            negotiate = wire.negotiate
            async def rotated(*args):
                ready = await negotiate(*args)
                replace_running_version()
                return ready
            monkeypatch.setattr(wire, 'negotiate', rotated)
        else:
            observe = wire.observe
            async def rotated(work, event, ready, parent, emit, check, **more):
                async def checked():
                    replace_running_version()
                    await check()
                return await observe(work, event, ready, parent, emit, checked, **more)
            monkeypatch.setattr(wire, 'observe', rotated)
        outcome = (await gw.exchange(client, hop))[-1]
        if when == 'before-commit':
            # The answer is whole and is kept. Nothing may build on it.
            assert outcome['disposition'] == 'committed' and outcome['reusable'] is False and len(hub.frames) == 1
        else:
            gw.assert_http_handback(outcome)
            assert not hub.frames
        assert len(hub.offers) == (0 if when == 'after-grant' else 1) and not hub.gateway._native.pool._entries
