"""Behaviour at the adapter/gateway boundary; all recipients are synthetic."""

from dataclasses import replace
import json

import httpx
import pytest

from core.agent_core.ai import responses_native
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from tests.agent_core.ai.test_provider_adapters import _request
from tests.test_vibey_agent import engine  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize(("disposition", "handoff", "words"), [
    ("not_sent", True, "original user message"), ("not_sent", False, "original user message"),
    ("not_begun", True, "original user message"), ("not_begun", False, "original user message"),
    ("unknown", False, "original user message"), ("not_sent", True, "broken \ud83d pair \ud83d\ude00"),
])
async def test_seed_handback_sends_full_request_only_when_no_answer_began(disposition, handoff, words):
    base = _request(
        "openai_responses",
        base_url="http://127.0.0.1/vibey/v1",
        messages=(UserMessage((TextBlock(words),)),),
    )
    ep = replace(
        base.endpoint,
        via_hub=True,
        source_id="src_native001",
        source_identity="fixture-id",
        native_responses_grant="synthetic-grant",
        request_headers={"x-avibe-turn-id": "turn_same"},
    )
    req = replace(base, endpoint=ep, thread_observation=ThreadObservation("session_handback"))
    paths = []
    bodies = []

    async def handle(packet):
        paths.append(packet.url.path)
        bodies.append(json.loads(packet.content))
        assert packet.headers["content-type"] == "application/json"
        if words.startswith("broken"):
            assert "broken � pair 😀" in packet.content.decode()
        assert packet.headers["x-avibe-turn-id"] == "turn_same"
        if packet.url.path.endswith("/native"):
            assert packet.headers["x-avibe-responses-grant"] == "synthetic-grant"
            control = {"disposition": disposition}
            if disposition != "unknown":
                control["require_fresh_grant"] = True
                if handoff:
                    control["http_handback"] = "a" * 32
            return httpx.Response(
                200, headers={"content-type": "application/x-ndjson"}, content=json.dumps(control).encode() + b"\n"
            )
        assert "x-avibe-responses-grant" not in packet.headers
        assert packet.headers.get("x-avibe-responses-handback") == ("a" * 32 if handoff else None)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"type":"response.completed","response":{"id":"resp_full","status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":0}}}\n\n',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = OpenAIResponsesAdapter(client=client, gateway=True)
        result = [event async for event in adapter.stream(req, CancelToken())][-1]
    if handoff or disposition == "not_sent":  # Without an offer: the grant was stale.
        assert paths == ["/vibey/v1/responses/native", "/vibey/v1/responses"]
        assert bodies[1] == bodies[0]["request"] and "previous_response_id" not in bodies[1]
        assert isinstance(result, Done), result
        attempts = req.thread_observation.attempts
        assert [a.get("outcome") or a["reason"] for a in attempts] == [disposition, disposition]
    else:
        assert paths == ["/vibey/v1/responses/native"]
        assert isinstance(result, ProviderError)
        # This call sends nothing more: an answer may have begun. The Turn asks again, over HTTP.
        assert result.retryable and result.continuable and result.kind == "network"
        assert responses_native._parents.pop("session_handback", None) is responses_native._HTTP_NEXT


@pytest.mark.asyncio
async def test_native_header_and_byte_waits_follow_the_gateway_http_budget(monkeypatch):
    import asyncio
    from weakref import ref
    from core.agent_core.ai import openai_responses

    # The slow header wait must not keep the transformed history behind the rendered wire.
    prepare = openai_responses.prepare_messages
    transformed = []

    async def observe(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        # Distinguish the render-only object even if preparation can reuse the original input.
        message = replace(prepared.messages[0])
        transformed.append(ref(message))
        return replace(prepared, messages=(message,))

    monkeypatch.setattr(openai_responses, "prepare_messages", observe)
    base = _request("openai_responses", base_url="http://127.0.0.1/vibey/v1")
    ep = replace(
        base.endpoint,
        via_hub=True,
        source_id="src_clock",
        source_identity="clock-id",
        native_responses_grant="fixture-grant",
        request_headers={"x-avibe-turn-id": "turn_clock"},
    )
    obs = ThreadObservation("ses_clock")
    req = replace(base, endpoint=ep, thread_observation=obs)
    loop = asyncio.get_running_loop()
    clock, elapsed = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    reading, proceed = asyncio.Queue(), asyncio.Queue()

    class Delayed(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in (b'{"disposition":', b'"not_sent"}', b"\n"):
                reading.put_nowait("bytes")
                await proceed.get()
                yield part

    async def handle(packet):
        reading.put_nowait("headers")
        await proceed.get()
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, stream=Delayed())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        requests = []

        async def run():
            adapter = OpenAIResponsesAdapter(client=client, gateway=True)
            owned = replace(req)
            requests.append(ref(owned))
            stream = adapter.stream(owned, CancelToken())
            del owned
            return [e async for e in stream][-1]

        task = asyncio.create_task(run())
        try:
            for expected, gap in (("headers", 610), ("bytes", 180), ("bytes", 180), ("bytes", 180)):
                assert await asyncio.wait_for(reading.get(), 2) == expected
                assert len(transformed) == 1 and transformed[0]() is None
                assert requests[0]() is None
                elapsed += gap
                await asyncio.sleep(0)
                proceed.put_nowait(None)
            assert isinstance(await asyncio.wait_for(task, 2), ProviderError)
            assert [row["outcome"] for row in obs.attempts] == ["not_sent"]  # read the clean terminal, not a timeout
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_refusal", ["compete", "settled", "new-launch", "other-session", "input-changed"])
async def test_only_one_still_owned_full_post_may_consume_handback(engine, tmp_path, monkeypatch, after_refusal):
    import asyncio
    import threading

    import aiohttp
    from sqlalchemy import update

    from core.handlers.model_hub.adapter import RawOutcomeKind
    from storage import message_deliveries as deliveries
    from storage.models import messages
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from tests.test_native_responses_gateway import (
        accept,
        assert_http_handback,
        claim,
        exchange,
        fixture_hub,
        launch,
        settle,
    )

    async with fixture_hub(tmp_path, monkeypatch, mode="reject") as hub, aiohttp.ClientSession() as client:
        calls = []

        async def invoke(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            assert "x-avibe-responses-handback" not in request.headers
            assert "x-avibe-responses-grant" not in request.headers
            calls.append(list(request["input"]))
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), ())

        monkeypatch.setattr(hub.service.adapter, "invoke", invoke)
        session, turn = "ses_handback", "turn_handback"
        ctx = claim(engine, session, turn)
        hop = await launch(hub, ctx)
        accept(engine, turn)
        (refusal,) = await exchange(client, hop)
        marker = assert_http_handback(refusal)
        headers = {
            **hop["request_headers"],
            "Authorization": "Bearer " + hop["token"],
            "x-avibe-responses-handback": marker,
        }
        body = {"model": hop["runtime_model"], "input": ["whole history"], "store": False, "stream": True}

        async def post():
            async with client.post(hop["base_url"] + "/responses", headers=headers, json=body) as reply:
                await reply.read()
                return reply.status

        if after_refusal == "compete":
            native = hub.gateway._native
            witness = native._witness
            barrier = threading.Barrier(2, timeout=3)

            def both_admitted(w):
                current = witness(w)
                barrier.wait()
                return current

            monkeypatch.setattr(native, "_witness", both_admitted)
            assert sorted(await asyncio.gather(post(), post())) == [200, 409]
            assert calls == [body["input"]]
        elif after_refusal == "settled":
            await settle(engine, hub.controller.model_hub_runtime, turn)
        elif after_refusal == "new-launch":
            hub.gateway._native.resting.clear()  # A minute later.
            await launch(hub, ctx)
        elif after_refusal == "other-session":
            other = await launch(hub, claim(engine, "ses_other_handback", "turn_other_handback"))
            headers["Authorization"] = "Bearer " + other["token"]
        else:
            with engine.begin() as conn:
                msg = deliveries.get_delivery(conn, "dlv_" + turn)["message_id"]
                conn.execute(update(messages).where(messages.c.id == msg).values(author_id="different"))
        assert await post() == 409
        assert len(calls) == (after_refusal == "compete") and len(hub.frames) == 1
