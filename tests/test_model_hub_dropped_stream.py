"""A stream that closes without an ending is one lost connection, not a provider outage."""

import asyncio

from aiohttp import web
import pytest

from tests.test_model_hub_l3 import _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine
from tests.test_model_hub_runtime import _RESPONSES_STREAM_FAILURES
from tests.test_model_hub_streamed_overload import ending, event


CREATED = event({"type": "response.created", "response": {"id": "resp_1"}})
TEXT = event({"type": "response.output_text.delta", "delta": "Hello"})
WHOLE = TEXT + ending()
# What the engine makes of an upstream that closes before its terminal, in both shapes.
DROPS = {name: frame % 1 for name, frame in _RESPONSES_STREAM_FAILURES.items() if name.startswith("cpa-")}


async def ask(client, url, headers):
    async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}) as response:
        return response.status, await response.read()


def stream(body):
    return web.Response(body=body, content_type="text/event-stream")


@pytest.mark.parametrize("drop", sorted(DROPS))
async def test_a_dropped_answer_never_rests_its_source(tmp_path, drop):
    """MH-RETRY-DROP-001: however often it is cut, the next request goes out at once."""
    service, clock, models = configured_service(tmp_path)
    calls = 0

    async def respond(_request):
        nonlocal calls
        calls += 1
        return stream(TEXT + DROPS[drop] if calls <= 3 else WHOLE)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            for _ in range(3):
                assert await ask(client, url, headers) == (200, TEXT + DROPS[drop])
                assert service.store.load().sources[0].state_for("shared-model").status != "cooldown"
            assert await ask(client, url, headers) == (200, WHOLE)
    assert calls == 4 and clock.delays == []


async def test_a_dropped_answer_does_not_hold_the_other_chats(tmp_path):
    """MH-RETRY-DROP-001: one chat thinks on its second try; another asks the same Source meanwhile."""
    service, clock, models = configured_service(tmp_path)
    calls = 0
    thinking, release = asyncio.Event(), asyncio.Event()

    async def respond(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return stream(TEXT + DROPS["cpa-error"])
        if calls == 3:
            return stream(WHOLE)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(CREATED)
        thinking.set()
        await release.wait()
        await response.write(WHOLE)
        return response

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            await ask(client, url, headers)
            slow = asyncio.create_task(ask(client, url, headers))
            try:
                await asyncio.wait_for(thinking.wait(), 5)
                assert await asyncio.wait_for(ask(client, url, headers), 5) == (200, WHOLE)
                assert not slow.done()
            finally:
                release.set()
            assert await slow == (200, CREATED + WHOLE)
    assert calls == 3 and clock.delays == []


@pytest.mark.parametrize("backup", [False, True])
async def test_a_drop_before_output_waits_like_a_lost_connection(tmp_path, backup):
    """MH-RETRY-DROP-001: seconds instead of half a minute, longer only while nothing answers; a backup at once."""
    sources = [_source("src_exact001", "First")] + ([_source("src_spare001", "Backup")] if backup else [])
    service, clock, models = configured_service(tmp_path, sources=sources)
    calls = 0

    async def respond(_request):
        nonlocal calls
        calls += 1
        return stream(CREATED + DROPS["cpa-error"] if calls <= (1 if backup else 3) else WHOLE)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            assert await ask(client, url, headers) == (200, WHOLE)
    assert clock.delays == ([] if backup else [1, 2, 4])
