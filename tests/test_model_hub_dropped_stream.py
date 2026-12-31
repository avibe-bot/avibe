"""A stream that closes without an ending is one lost connection, not a provider outage."""

import asyncio
import json

from aiohttp import web
import pytest

from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.retry import RETRY_DELAYS
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine
from tests.test_model_hub_runtime import _RESPONSES_STREAM_FAILURES, _STREAM_OUTPUT, _stream_outcome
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


async def test_a_source_that_cuts_every_answer_gives_way_to_a_backup(tmp_path):
    """MH-RETRY-DROP-001: with another Source ready, the request after the cut goes there at once."""
    sources = [_source("src_exact001", "First"), _source("src_spare001", "Backup")]
    service, clock, models = configured_service(tmp_path, sources=sources)
    asked = []

    async def respond(request):
        asked.append((await request.json())["model"])  # The engine is asked for each Source by a name of its own.
        return stream(TEXT + DROPS["cpa-error"] if asked[-1] == asked[0] else WHOLE)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            answers = [(await ask(client, url, headers))[1] for _ in range(4)]
    assert answers == [TEXT + DROPS["cpa-error"], WHOLE, WHOLE, WHOLE] and clock.delays == []


@pytest.mark.parametrize("second", ["own-sign-in", "cuts-too"])
async def test_a_backup_that_cannot_answer_brings_no_wait_back(tmp_path, second):
    """MH-RETRY-DROP-001: a program's own sign-in is out of the Hub's reach; of two that cut, the last stands alone."""
    channel = "native_cli" if second == "own-sign-in" else "hub"
    sources = [_source("src_exact001", "First"), _source("src_spare001", "Second", channel=channel)]
    service, clock, models = configured_service(tmp_path, sources=sources)
    asked = []

    async def respond(request):
        asked.append((await request.json())["model"])
        return stream(TEXT + DROPS["cpa-error"])

    async with loopback_engine(tmp_path, service, respond):
        if channel == "native_cli":  # The loopback engine gave every Source a key; an own sign-in has none.
            config = service.store.load()
            config.sources[1].credential_ref = None
            service.store.save(config)
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            for _ in range(4):
                assert await ask(client, url, headers) == (200, TEXT + DROPS["cpa-error"])
    assert len(asked) == 4 and clock.delays == []
    assert len(set(asked)) == (1 if second == "own-sign-in" else 2)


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


@pytest.mark.parametrize("after_text", [False, True])
@pytest.mark.parametrize("error", [
    {"type": "overloaded_error", "code": "request_timeout"},
    {"type": "server_error", "code": "server_error"},
    {"type": "timeout_error", "code": "request_timeout"},
], ids=["overload", "server-error", "timeout-error"])
async def test_a_verdict_of_the_provider_keeps_its_rest(tmp_path, error, after_text):
    """MH-RETRY-DROP-001: the engine's code beside another class is no lost connection."""
    service, clock, models = configured_service(tmp_path)
    calls = 0
    refused = event({"type": "response.failed", "response": {"status": "failed", "error": {**error, "message": "x"}}})

    async def respond(_request):
        nonlocal calls
        calls += 1
        return stream((TEXT if after_text else CREATED) + refused if calls == 1 else WHOLE)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            for _ in range(2 if after_text else 1):
                last = await ask(client, url, headers)
            assert last == (200, WHOLE)
    assert calls == 2 and clock.delays == [30]


@pytest.mark.parametrize("status,delay", [(408, 1), (503, 30), (504, 30)])
async def test_a_refusal_with_the_code_follows_its_status(tmp_path, status, delay):
    """MH-RETRY-DROP-001: an upstream 408 is a lost connection; a 5xx is the server's own account."""
    service, clock, models = configured_service(tmp_path)
    calls = 0

    async def respond(_request):
        nonlocal calls
        calls += 1
        if calls > 1:
            return stream(WHOLE)
        return web.json_response(
            {"error": {"type": "server_error", "code": "request_timeout", "message": "x"}}, status=status)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (_, client, url, headers):
            assert await ask(client, url, headers) == (200, WHOLE)
    assert calls == 2 and clock.delays == [delay]


GOAWAY = 'http2: server sent GOAWAY and closed the connection; LastStreamID=357, ErrCode={}, debug="{}"'


def claude(message, kind="api_error"):
    return b"event: error\ndata: " + json.dumps(
        {"type": "error", "error": {"type": kind, "message": message}}).encode() + b"\n\n"


def chat(message, code="internal_server_error"):
    return b"data: " + json.dumps(
        {"error": {"message": message, "type": "server_error", "code": code}}).encode() + b"\n\n"


@pytest.mark.parametrize("after_output", [False, True], ids=["before-output", "after-output"])
@pytest.mark.parametrize("protocol,frame,dropped", [
    ("anthropic", claude("unexpected EOF"), True),
    ("anthropic", claude("http2: client connection lost"), True),
    ("anthropic", claude("stream error: stream ID 357; INTERNAL_ERROR; received from peer"), True),
    ("anthropic", claude(GOAWAY.format("NO_ERROR", "")), True),
    ("anthropic", claude("read tcp 10.0.0.2:52133->10.0.0.3:443: read: connection reset by peer"), True),
    ("openai_chat", chat("unexpected EOF"), True),
    ("openai_chat", chat("upstream stream closed before any chunk carried finish_reason"), True),
    # The provider's own words or class are its verdict.
    ("anthropic", claude("Internal server error"), False),
    ("anthropic", claude("Inference service unavailable: connection refused"), False),
    ("openai_chat", chat("Inference service unavailable: connection refused"), False),
    ("anthropic", claude(GOAWAY.format("ENHANCE_YOUR_CALM", "too_many_pings")), False),
    ("openai_chat", chat(GOAWAY.format("ENHANCE_YOUR_CALM", "too_many_pings")), False),
    ("anthropic", claude("unexpected EOF", "overloaded_error"), False),
    ("anthropic", claude("stream error: stream ID 5; ENHANCE_YOUR_CALM; received from peer"), False),
    ("openai_chat", chat("unexpected EOF", code="server_error"), False),
])
async def test_only_the_engines_own_report_is_a_lost_connection(monkeypatch, protocol, frame, dropped, after_output):
    """MH-RETRY-DROP-001: Claude and Chat streams, by the engine's class and the transport's own words."""
    outcome = await _stream_outcome(monkeypatch, protocol, [*([_STREAM_OUTPUT[protocol]] if after_output else []), frame])
    decision = classify_outcome(outcome)
    assert (outcome.dropped_stream, outcome.stream_started) == (dropped, after_output)
    assert (decision.reason, decision.retry_delays, decision.write_health) == (
        ("server_error", RETRY_DELAYS["network"], False) if dropped else ("server_error", None, True))


async def test_a_whole_answer_that_is_an_error_is_no_stream(tmp_path):
    """MH-RETRY-DROP-001: the provider's own JSON error keeps its rest, though its unknown code is not kept."""
    source = _source("src_exact001", "First", vendor="anthropic")
    service, clock, models = configured_service(tmp_path, sources=[source])
    calls = 0
    error = {"type": "api_error", "code": "vendor_backend_down", "message": "unexpected EOF"}

    async def respond(_request):
        nonlocal calls
        calls += 1
        return web.json_response({"type": "error", "error": error} if calls == 1 else {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "shared-model",
            "content": [{"type": "text", "text": "Hello"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "claude", models["claude"]) as (_, client, url, headers):
            async with client.post(url, headers=headers, json={"model": "shared-model", "messages": []}) as response:
                assert response.status == 200, await response.text()
    assert calls == 2 and clock.delays == [30]
