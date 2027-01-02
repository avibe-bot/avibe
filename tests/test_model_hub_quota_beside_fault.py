"""Claude Code asks for the answer and for a title at once. One is refused for the quota, the other breaks off: the quota stays the cause."""

from __future__ import annotations

import asyncio

from aiohttp import web
import pytest

from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("breaks", ["last", "first"])
async def test_a_request_that_breaks_off_beside_a_used_up_quota_does_not_hide_it(tmp_path, breaks):
    service, _clock, models = configured_service(tmp_path)
    arrived, asked, turn = asyncio.Event(), [], {"refused": asyncio.Event(), "broken": asyncio.Event()}

    async def respond(request):
        asked.append(await request.json())
        number = len(asked)
        if number == 2:
            arrived.set()
        await arrived.wait()
        if number == 1:
            if breaks == "first":
                await turn["broken"].wait()
                await asyncio.sleep(0.2)
            turn["refused"].set()
        if number == 2:
            if breaks == "last":
                await turn["refused"].wait()
                await asyncio.sleep(0.2)
            turn["broken"].set()
            # What the engine says of a relay that closes the connection without an answer.
            return web.json_response({"error": {
                "message": 'Post "https://relay.example/v1/responses": EOF', "type": "server_error", "code": "internal_server_error",
            }}, status=500)
        return web.json_response(
            {"type": "error", "error": {"type": "usage_limit_reached", "message": "used up", "resets_in_seconds": 30}}, status=429)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "claude", models["claude"]) as (gateway, client, url, headers):
            async def ask(words):
                async with client.post(url, headers=headers, json={
                    "model": "shared-model", "max_tokens": 9, "messages": [{"role": "user", "content": words}],
                }) as response:
                    return response.status, await response.text()

            answers = await asyncio.wait_for(asyncio.gather(ask("answer"), ask("title")), 30)
            assert [status for status, _ in answers] == [424, 424] and all("quota used up" in text for _, text in answers)
            cut = gateway.correlation.quota_cut_facts("turn_lifecycle", backend="claude")
            # It waits for the quota, and names the time at which it goes on. The provider is not away.
            assert cut is not None and not cut.away and cut.reset_at is not None


async def test_a_request_that_breaks_off_alone_waits_for_its_provider_and_for_no_quota(tmp_path):
    service, _clock, models = configured_service(tmp_path)

    async def respond(_request):
        return web.json_response({"error": {
            "message": 'Post "https://relay.example/v1/responses": EOF', "type": "server_error", "code": "internal_server_error",
        }}, status=500)

    service.recovery.window_seconds = 20
    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "claude", models["claude"]) as (gateway, client, url, headers):
            body = {"model": "shared-model", "max_tokens": 9, "messages": [{"role": "user", "content": "hi"}]}
            async with client.post(url, headers=headers, json=body) as response:
                await response.read()
            assert response.status != 200 and gateway.correlation.quota_cut_facts("turn_lifecycle", backend="claude").away
