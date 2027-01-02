"""Stream and failure wire behavior Vibey receives through the gateway and the pinned CPA.

Each case drives the real gateway, router, adapter and engine against a
loopback upstream that misbehaves in one specific way. The assertions pin what
Avibe relies on; ``tmp_path / "evidence.json"`` records the full observation,
including Model Hub's own outcome for the Turn, so two engines can be compared.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from urllib.parse import quote

import aiohttp
from aiohttp import web
import httpx
import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ModelRequest
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, ToolCallBlock, ToolResultMessage, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.retry import quota_reset_evidence
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import selection_from_hop
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_google import _server, _sse
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe.model_hub_runtime import supervisor as engine_supervisor


pytestmark = pytest.mark.e2e_model_hub

MODEL = "fixture-model"
PROTOCOLS = ("openai_chat", "openai_responses", "anthropic", "google")
_FRONTEND_PATH = {
    "anthropic": "/v1/messages",
    "openai_responses": "/v1/responses",
    "openai_chat": "/v1/chat/completions",
}
_TURN = "wire"


def _partial_frames(protocol: str) -> list[bytes]:
    """Output that a healthy stream would continue; no terminal frame."""
    if protocol == "openai_chat":
        return [_sse({"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1700000000,
                      "model": MODEL, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "partial"},
                                                   "finish_reason": None}]})]
    if protocol == "openai_responses":
        return [
            b"event: response.created\n" + _sse({"type": "response.created", "sequence_number": 0, "response": {
                "id": "resp_fixture", "object": "response", "status": "in_progress", "model": MODEL, "output": []}}),
            b"event: response.output_item.added\n" + _sse({
                "type": "response.output_item.added", "sequence_number": 1, "output_index": 0,
                "item": {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "in_progress",
                         "content": []}}),
            b"event: response.output_text.delta\n" + _sse({
                "type": "response.output_text.delta", "sequence_number": 2, "item_id": "msg_fixture",
                "output_index": 0, "content_index": 0, "delta": "partial"}),
        ]
    if protocol == "anthropic":
        return [
            b"event: message_start\n" + _sse({"type": "message_start", "message": {
                "id": "msg_fixture", "type": "message", "role": "assistant", "model": MODEL, "content": [],
                "stop_reason": None, "usage": {"input_tokens": 3, "output_tokens": 0}}}),
            b"event: content_block_start\n" + _sse({"type": "content_block_start", "index": 0,
                                                    "content_block": {"type": "text", "text": ""}}),
            b"event: content_block_delta\n" + _sse({"type": "content_block_delta", "index": 0,
                                                    "delta": {"type": "text_delta", "text": "partial"}}),
        ]
    return [_sse({"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "partial"}]}}],
                  "modelVersion": MODEL})]


_CHAT_FINISH = _sse({"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1700000000,
                     "model": MODEL, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
_CHAT_USAGE = _sse({"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1700000000,
                    "model": MODEL, "choices": [],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})
# OpenAI's reasoning ciphertext is Fernet-shaped; xAI's carries no envelope, only opaque base64.
_ENCRYPTED = "g" + "A" * 97
_XAI_ENCRYPTED = base64.b64encode(bytes(range(7, 199))).decode()


def _responses_reasoning_tool_frames(encrypted: str = _ENCRYPTED) -> list[bytes]:
    events = [
        {"type": "response.created", "response": {"id": "resp_rt", "object": "response", "status": "in_progress",
                                                  "model": MODEL, "output": []}},
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"id": "rs_1", "type": "reasoning", "summary": []}},
        {"type": "response.reasoning_summary_part.added", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "part": {"type": "summary_text", "text": ""}},
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "delta": "Checking the "},
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "delta": "weather tool."},
        {"type": "response.reasoning_summary_text.done", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "text": "Checking the weather tool."},
        {"type": "response.reasoning_summary_part.done", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "part": {"type": "summary_text", "text": "Checking the weather tool."}},
        {"type": "response.output_item.done", "output_index": 0,
         "item": {"id": "rs_1", "type": "reasoning", "encrypted_content": encrypted,
                  "summary": [{"type": "summary_text", "text": "Checking the weather tool."}]}},
        {"type": "response.output_item.added", "output_index": 1,
         "item": {"id": "fc_1", "type": "function_call", "status": "in_progress", "call_id": "call_fixture",
                  "name": "weather", "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1,
         "delta": "{\"city\":"},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1,
         "delta": "\"上海\"}"},
        {"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 1,
         "arguments": "{\"city\":\"上海\"}"},
        {"type": "response.output_item.done", "output_index": 1,
         "item": {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "call_fixture",
                  "name": "weather", "arguments": "{\"city\":\"上海\"}"}},
        {"type": "response.completed", "response": {
            "id": "resp_rt", "object": "response", "status": "completed", "model": MODEL, "output": [],
            "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}}},
    ]
    return [
        f"event: {event['type']}\n".encode() + _sse({**event, "sequence_number": index})
        for index, event in enumerate(events)
    ]


def _frontend_request(protocol: str, hop: dict, *, stream: bool, extra: dict | None = None) -> tuple[str, dict]:
    base = hop["base_url"].rsplit("/", 1)[0]
    prompt = "wire fixture"
    if protocol == "google":
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        return (f'{base}/v1beta/models/{quote(hop["runtime_model"], safe="")}:{method}',
                {"contents": [{"role": "user", "parts": [{"text": prompt}]}], **(extra or {})})
    body = {"model": hop["runtime_model"], "stream": stream}
    if protocol == "openai_responses":
        body.update(input=prompt, max_output_tokens=64)
    else:
        body.update(messages=[{"role": "user", "content": prompt}], max_tokens=64)
    body.update(extra or {})
    return base + _FRONTEND_PATH[protocol], body


class _Harness:
    def __init__(self, service, router, adapter, hop, requests) -> None:
        self.service = service
        self.router = router
        self.adapter = adapter
        self.hop = hop
        # Requests per Source, in route order.
        self.requests = requests

    async def outcome(self) -> dict:
        """Model Hub's own verdict on the Turn, and the state it left on each Source."""
        completion = self.router.settle_turn(_TURN, settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-10-11T09:00:00Z")
        if completion:
            await completion
        record = self.service.provenance.get(_TURN) or {}
        served = record.get("served") or {}
        return {
            "provenance_outcome": record.get("outcome"),
            "served_source": served.get("source_id"),
            "failed_attempts": [
                {key: attempt.get(key) for key in ("source_id", "reason", "http_status", "stream_started")}
                for attempt in record.get("failed_attempts") or []
            ],
            "terminal_error": {key: (record.get("terminal_error") or {}).get(key)
                               for key in ("source_id", "reason", "http_status", "stream_started")},
            "sources": {source.id: [source.state.status, source.state.detail_key]
                        for source in self.service.store.load().sources},
        }


@asynccontextmanager
async def _through_engine(
    tmp_path, monkeypatch, protocol: str, *handlers, model_id: str = MODEL, efforts=(), vendor: str = "custom",
):
    """A route of one Source per handler, in order, all speaking ``protocol`` and serving ``model_id``."""
    requests: list[list[dict]] = [[] for _ in handlers]

    def recording(index, handler):
        async def respond(request):
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001 - the fixture records whatever arrived
                body = None
            requests[index].append({"path": request.path, "body": body, "at": time.monotonic(),
                                    "encoding": request.headers.get("Content-Encoding")})
            return await handler(request, body)

        return respond

    with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
        async with AsyncExitStack() as stack:
            sources = []
            for index, handler in enumerate(handlers):
                root = await stack.enter_async_context(_server(recording(index, handler)))
                source = _source(f"src_wire{index:04d}", f"Wire fixture {index}", vendor=vendor,
                                 protocol=protocol, model_id=model_id)
                source.models[0].reasoning_efforts = list(efforts)
                source.base_url = root + ("/v1" if protocol == "openai_responses" else "")
                source.credential_ref = adapter.state_store.store_api_key(
                    f"sk-synthetic-wire-{index}", vendor=vendor, protocol=protocol, base_url=source.base_url,
                )
                sources.append(source)
            config = _vibey_service(tmp_path, sources).store.config
            service = service_for(tmp_path, MemoryModelHubStore(config), adapter)
            await service.runtime_start()
            gateway = ModelHubTurnGateway(service)
            router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
            try:
                hop = await router.resolve_hop("menu-alias", process_scope="vibey:wire", turn_id=_TURN)
                yield _Harness(service, router, adapter, hop, requests)
            finally:
                await gateway.close()


async def _post(url: str, hop: dict, body: dict, *, timeout: float = 150) -> dict:
    started = time.monotonic()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as client:
        headers = {"Authorization": f'Bearer {hop["token"]}', **hop["request_headers"]}
        async with client.post(url, headers=headers, json=body) as response:
            transport_error = None
            try:
                raw = await response.read()
            except aiohttp.ClientPayloadError as exc:
                raw = b""
                transport_error = type(exc).__name__
            return {
                "status": response.status,
                "content_type": response.headers.get("Content-Type", "").split(";")[0],
                "raw": raw.decode("utf-8", errors="replace"),
                "transport_error": transport_error,
                "seconds": round(time.monotonic() - started, 3),
            }


def _frames(raw: str) -> list[str]:
    return [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]


def _json_frames(raw: str) -> list[dict]:
    parsed = []
    for frame in _frames(raw):
        try:
            parsed.append(json.loads(frame))
        except json.JSONDecodeError:
            continue
    return parsed


def _record(tmp_path, payload) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    (tmp_path / "evidence.json").write_text(text, encoding="utf-8")
    # One line per case, so a run's captured output compares across engines.
    print(f"EVIDENCE {os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]} {text}")


async def _stream(request, frames: list[bytes], *, close: str = "eof") -> web.StreamResponse:
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    for frame in frames:
        await response.write(frame)
    if close == "abort":
        request.transport.close()
    else:
        await response.write_eof()
    return response


def _upstream_error(status: int, body_kind: str):
    async def handler(request, body):
        if body_kind == "text":
            return web.Response(status=status, text="upstream timeout\n", content_type="text/plain")
        if body_kind == "html":
            return web.Response(status=status, text=f"<html>{status}</html>", content_type="text/html")
        return web.json_response({"error": {"message": "fixture timeout", "type": "server_error",
                                            "code": "upstream_timeout"}}, status=status)

    return handler


async def _healthy(protocol: str, *, read: int = 3):
    """One that answers, and reports that it ``read`` so many tokens."""
    async def handler(request, body):
        frames = list(_partial_frames(protocol))
        if protocol == "openai_chat":
            frames += [_CHAT_FINISH, _CHAT_USAGE]
        elif protocol == "openai_responses":
            frames.append(b"event: response.completed\n" + _sse({"type": "response.completed", "sequence_number": 3,
                          "response": {"id": "resp_fixture", "object": "response", "status": "completed",
                                       "model": MODEL, "output": [],
                                       "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}}))
        elif protocol == "anthropic":
            frames += [b"event: content_block_stop\n" + _sse({"type": "content_block_stop", "index": 0}),
                       b"event: message_delta\n" + _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                                         "usage": {"output_tokens": 1}}),
                       b"event: message_stop\n" + _sse({"type": "message_stop"})]
        else:
            frames.append(_sse({"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "."}]},
                                                "finishReason": "STOP"}], "modelVersion": MODEL,
                                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                                                  "totalTokenCount": 4}}))
        for name in (b"input_tokens", b"prompt_tokens", b"promptTokenCount"):
            frames = [frame.replace(b'"%s": 3' % name, b'"%s": %d' % (name, read)) for frame in frames]
        return await _stream(request, frames)

    return handler


@pytest.mark.parametrize(("protocol", "status", "body_kind"), [
    *[(protocol, 408, "text") for protocol in PROTOCOLS],
    ("openai_chat", 408, "json"),
    ("openai_chat", 502, "html"),
])
async def test_upstream_http_error_on_a_single_source_route(tmp_path, monkeypatch, protocol, status, body_kind) -> None:
    """What the consumer gets, and when, after a pre-stream upstream error on the only Source."""
    async with _through_engine(tmp_path, monkeypatch, protocol, _upstream_error(status, body_kind)) as harness:
        url, body = _frontend_request(protocol, harness.hop, stream=True)
        observed = await _post(url, harness.hop, body)
        outcome = await harness.outcome()
    calls = harness.requests[0]
    _record(tmp_path, {"protocol": protocol, "upstream": [status, body_kind], "observed": observed,
                       "outcome": outcome, "upstream_calls": len(calls),
                       "call_offsets": [round(call["at"] - calls[0]["at"], 1) for call in calls]})
    assert observed["status"] >= 400, observed
    # The engine runs with zero retries: every upstream call is one Model Hub attempt.
    assert len(calls) == max(1, len(outcome["failed_attempts"])), (calls, outcome)
    assert outcome["provenance_outcome"] != "served", outcome


async def test_pre_stream_408_with_a_second_hop(tmp_path, monkeypatch) -> None:
    """A plain-text 408 from the first hop either surfaces or moves the Turn to the next hop."""
    protocol = "openai_chat"
    async with _through_engine(tmp_path, monkeypatch, protocol, _upstream_error(408, "text"),
                               await _healthy(protocol)) as harness:
        url, body = _frontend_request(protocol, harness.hop, stream=True)
        observed = await _post(url, harness.hop, body)
        outcome = await harness.outcome()
    _record(tmp_path, {"observed": observed, "outcome": outcome,
                       "upstream_calls": [len(calls) for calls in harness.requests]})
    # v7.3.16 typed a text 408 as invalid_request_error, so Avibe surfaced a
    # 400 and never tried the next hop. v8 types it server_error.
    assert observed["status"] == 200, observed
    assert outcome["served_source"] == "src_wire0001", outcome
    assert [len(calls) for calls in harness.requests] == [1, 1]


async def test_responses_stream_with_zero_bytes_is_a_failed_turn(tmp_path, monkeypatch) -> None:
    async def handler(request, body):
        return await _stream(request, [])

    async with _through_engine(tmp_path, monkeypatch, "openai_responses", handler) as harness:
        url, body = _frontend_request("openai_responses", harness.hop, stream=True)
        observed = await _post(url, harness.hop, body)
        outcome = await harness.outcome()
    _record(tmp_path, {"observed": observed, "outcome": outcome})
    assert observed["status"] >= 400, observed
    assert outcome["provenance_outcome"] != "served", outcome


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_upstream_drop_mid_stream_is_not_a_clean_completion(tmp_path, monkeypatch, protocol) -> None:
    healthy = await _healthy(protocol)
    calls = 0

    async def handler(request, body):
        nonlocal calls
        calls += 1
        if calls > 1:
            return await healthy(request, body)
        return await _stream(request, _partial_frames(protocol), close="abort")

    async with _through_engine(tmp_path, monkeypatch, protocol, handler) as harness:
        url, body = _frontend_request(protocol, harness.hop, stream=True)
        observed = await _post(url, harness.hop, body)
        outcome = await harness.outcome()
        harness.hop = await harness.router.resolve_hop("menu-alias", process_scope="vibey:wire", turn_id=_TURN + "-2")
        url, body = _frontend_request(protocol, harness.hop, stream=True)
        following = await _post(url, harness.hop, body)
    _record(tmp_path, {"protocol": protocol, "observed": observed, "tail": _frames(observed["raw"])[-3:],
                       "outcome": outcome,
                       "next_request": {key: following[key] for key in ("status", "seconds", "transport_error")}})
    assert "partial" in observed["raw"]
    assert outcome["provenance_outcome"] != "served", outcome
    # One lost connection never rests the Source, so the next request goes out at once.
    assert following["status"] == 200 and following["seconds"] < 10, following
    if protocol == "openai_responses":
        # The in-stream shape of an incomplete Codex Responses stream (the
        # astra-style drop) is what Vibey's retry policy keys on.
        terminal = _json_frames(observed["raw"])[-1]
        assert terminal == {
            "type": "error",
            "error": {
                "code": "request_timeout",
                "message": "stream error: stream disconnected before completion: "
                           "stream closed before response.completed",
                "param": None,
                "type": "server_error",
            },
            "sequence_number": 3,
        }, terminal


@pytest.mark.parametrize("ending", ["done_marker", "eof", "finish_then_eof"])
async def test_chat_stream_terminal_depends_on_finish_reason(tmp_path, monkeypatch, ending) -> None:
    """A Chat stream is complete only when a chunk carried ``finish_reason``.

    The second request, sent at once to the same single-Source route with a
    healthy upstream, shows what an incomplete stream costs the next Turn.
    """
    frames = list(_partial_frames("openai_chat"))
    if ending == "done_marker":
        frames.append(b"data: [DONE]\n\n")
    elif ending == "finish_then_eof":
        frames += [_CHAT_FINISH, _CHAT_USAGE]
    healthy = await _healthy("openai_chat")
    calls = 0

    async def handler(request, body):
        nonlocal calls
        calls += 1
        return await (_stream(request, frames) if calls == 1 else healthy(request, body))

    async with _through_engine(tmp_path, monkeypatch, "openai_chat", handler) as harness:
        url, body = _frontend_request("openai_chat", harness.hop, stream=True)
        observed = await _post(url, harness.hop, body)
        outcome = await harness.outcome()
        harness.hop = await harness.router.resolve_hop("menu-alias", process_scope="vibey:wire", turn_id=_TURN + "-2")
        url, body = _frontend_request("openai_chat", harness.hop, stream=True)
        following = await _post(url, harness.hop, body)
    tail = _frames(observed["raw"])
    _record(tmp_path, {"ending": ending, "observed": observed, "tail": tail[-3:], "outcome": outcome,
                       "next_request": {key: following[key] for key in ("status", "seconds", "transport_error")}
                       | {"tail": _frames(following["raw"])[-2:]}})
    if ending == "finish_then_eof":
        assert tail[-1] == "[DONE]", tail
        assert outcome["provenance_outcome"] == "served", outcome
    else:
        assert "[DONE]" not in tail, tail
        assert any("error" in frame for frame in _json_frames(observed["raw"])), tail
        assert outcome["provenance_outcome"] != "served", outcome
    assert following["status"] == 200 and following["seconds"] < 10, following


@pytest.mark.parametrize(("vendor", "encrypted"), [("custom", _ENCRYPTED), ("xai", _XAI_ENCRYPTED)],
                         ids=["fernet", "xai"])
async def test_responses_stream_with_reasoning_and_tool_call(tmp_path, monkeypatch, vendor, encrypted) -> None:
    """MH-HOSTED-GATEWAY-008: reasoning summaries and a tool call pass through in order; the replay keeps its
    items, and a reasoning item reaches the Source that issued it with its ciphertext and id, xAI's included."""
    async def handler(request, body):
        return await _stream(request, _responses_reasoning_tool_frames(encrypted))

    replay = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "weather in 上海?"}]},
        {"type": "reasoning", "id": "rs_1", "status": "completed", "encrypted_content": encrypted,
         "summary": [{"type": "summary_text", "text": "Checking the weather tool."}]},
        {"type": "function_call", "id": "fc_1", "status": "completed", "call_id": "call_fixture",
         "name": "weather", "arguments": "{\"city\":\"上海\"}"},
        {"type": "function_call_output", "call_id": "call_fixture", "output": "{\"temperature\":21}"},
    ]
    tools = [{"type": "function", "name": "weather", "description": "fixture",
              "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}]
    async with _through_engine(tmp_path, monkeypatch, "openai_responses", handler, vendor=vendor) as harness:
        url, body = _frontend_request("openai_responses", harness.hop, stream=True, extra={
            "tools": tools, "reasoning": {"effort": "high", "summary": "auto"},
            "include": ["reasoning.encrypted_content"],
        })
        first = await _post(url, harness.hop, body)
        second = await _post(url, harness.hop, {**body, "input": replay})
        outcome = await harness.outcome()
    events = _json_frames(first["raw"])
    types = [event.get("type") for event in events]
    completed = next((event for event in events if event.get("type") == "response.completed"), {})
    replayed = harness.requests[0][-1]["body"]["input"]
    _record(tmp_path, {"first_status": first["status"], "event_types": types,
                       "completed_output": completed.get("response", {}).get("output"),
                       "second_status": second["status"], "replayed_input_upstream": replayed,
                       "outcome": outcome})
    assert first["status"] == 200, first
    assert types[0] == "response.created" and types[-1] == "response.completed", types
    assert types.count("response.reasoning_summary_text.delta") == 2, types
    assert types.count("response.function_call_arguments.delta") == 2, types
    assert types.index("response.reasoning_summary_text.done") < types.index("response.output_item.added", 2)
    assert [item["type"] for item in completed["response"]["output"]] == ["reasoning", "function_call"]
    assert second["status"] == 200, second
    reasoning, call = replayed[1], replayed[2]
    assert reasoning["id"] == "rs_1" and reasoning["encrypted_content"] == encrypted, reasoning
    assert call["call_id"] == "call_fixture" and call["arguments"] == "{\"city\":\"上海\"}", call


async def test_a_relay_gets_a_models_clear_thoughts_back_in_a_tool_loop(tmp_path, monkeypatch) -> None:
    """MH-HOSTED-GATEWAY-008: a relay on Responses may refuse a tool step without the model's own thoughts.

    DeepSeek and GLM return them as clear ``reasoning_text`` and want each one back unchanged beside its call.
    Vibey sends them to the relay that returned them, and the engine passes them on as they are.
    """
    seen: list[list[dict]] = []

    async def handler(request, body):
        items = body["input"]
        seen.append(items)
        calls = [i for i, item in enumerate(items) if item.get("type") == "function_call"]
        for step, index in enumerate(calls, 1):
            thought = items[index - 1]
            if thought.get("type") != "reasoning" or thought.get("content") != [
                {"type": "reasoning_text", "text": f"thought {step}"}
            ]:
                return web.json_response({"error": {"type": "invalid_request_error",
                                                    "message": "reasoning content must be passed back"}}, status=400)
        step = len(calls) + 1
        output = [{"id": f"rs_{step}", "type": "reasoning", "summary": [],
                   "content": [{"type": "reasoning_text", "text": f"thought {step}"}]}]
        output.append(
            {"id": f"fc_{step}", "type": "function_call", "status": "completed", "call_id": f"call_{step}",
             "name": "weather", "arguments": "{}"}
            if step < 3 else
            {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": "21 degrees", "annotations": []}]}
        )
        response = {"id": f"resp_{step}", "object": "response", "model": "deepseek-v4", "output": []}
        events = [{"type": "response.created", "response": {**response, "status": "in_progress"}}]
        for index, item in enumerate(output):
            events += [{"type": "response.output_item.added", "output_index": index, "item": item},
                       {"type": "response.output_item.done", "output_index": index, "item": item}]
        events.append({"type": "response.completed", "response": {
            **response, "status": "completed", "output": output,
            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}})
        return await _stream(request, [f"event: {e['type']}\n".encode() + _sse(e) for e in events])

    async with _through_engine(tmp_path, monkeypatch, "openai_responses", handler, model_id="deepseek-v4") as harness:
        request = ModelRequest(
            selection_from_hop(harness.hop).endpoint, "system", (UserMessage((TextBlock("weather?"),)),),
            (ToolSpec("weather", "fixture", {"type": "object", "properties": {}}),), 128,
        )
        answers = []
        async with httpx.AsyncClient(trust_env=False) as client:
            adapter = OpenAIResponsesAdapter(client, gateway=True)
            for _ in range(3):
                events = [event async for event in adapter.stream(request, CancelToken())]
                assert isinstance(events[-1], Done), events[-1]
                answers.append(events[-1].message)
                results = tuple(ToolResultMessage(block.id, block.name, (TextBlock("21"),))
                                for block in answers[-1].content if isinstance(block, ToolCallBlock))
                request = replace(request, messages=(*request.messages, answers[-1], *results))
    _record(tmp_path, {"inputs": [[item.get("type") or item.get("role") for item in items] for items in seen]})
    assert len(seen) == 3
    assert [block.text for block in answers[-1].content if isinstance(block, TextBlock)] == ["21 degrees"]
    # A thought never turns into something the assistant said.
    assert not [item for items in seen for item in items if item.get("role") == "assistant" and "thought" in json.dumps(item)]


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_consumer_cancel_closes_upstream_and_keeps_the_source(tmp_path, monkeypatch, protocol) -> None:
    """MH-RETRY-HTTP2-001: stop after visible output, while the upstream is still streaming."""
    text_started = asyncio.Event()
    upstream_closed: asyncio.Future = asyncio.get_running_loop().create_future()
    healthy = await _healthy(protocol)
    calls = 0

    async def handler(request, body):
        nonlocal calls
        calls += 1
        if calls > 1:
            return await healthy(request, body)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        frames = _partial_frames(protocol)
        try:
            for frame in frames[:-1]:
                await response.write(frame)
            if protocol == "openai_responses":
                # Only creation and message metadata so far. Give premature headers time to arrive.
                await asyncio.sleep(1.5)
            text_started.set()
            await response.write(frames[-1])
            for _ in range(150):
                await asyncio.sleep(0.2)
                await response.write(frames[-1])
        except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
            if not upstream_closed.done():
                upstream_closed.set_result(time.monotonic())
            raise
        return response

    async with _through_engine(tmp_path, monkeypatch, protocol, handler) as harness:
        url, body = _frontend_request(protocol, harness.hop, stream=True)
        headers = {"Authorization": f'Bearer {harness.hop["token"]}', **harness.hop["request_headers"]}
        async with aiohttp.ClientSession() as client:
            async with client.post(url, headers=headers, json=body) as response:
                assert response.status == 200
                if protocol == "openai_responses":
                    assert text_started.is_set(), "Responses committed headers for the private prelude"
                assert (await response.content.readuntil(b"partial")).endswith(b"partial")
                assert not upstream_closed.done()
                cancelled_at = time.monotonic()
        try:
            lag = round(await asyncio.wait_for(asyncio.shield(upstream_closed), timeout=10) - cancelled_at, 3)
        except asyncio.TimeoutError:
            lag = None
        again = await _post(url, harness.hop, body)
        state = harness.service.store.load().sources[0].state_for(MODEL).status
    _record(tmp_path, {"protocol": protocol, "upstream_close_lag_seconds": lag, "next_status": again["status"],
                       "source_status_after": state})
    assert lag is not None and 0 <= lag < 2, lag
    assert calls == 2  # The cancelled request and the health check, never a replay.
    assert again["status"] == 200, again
    assert state != "cooldown", state


async def test_engine_stop_ends_open_streams_without_a_forced_kill(tmp_path, monkeypatch) -> None:
    """Stopping the engine (service shutdown, runtime disable) must not need SIGKILL while a stream is open."""
    signals: list[int] = []
    original = engine_supervisor.signal_process_tree

    def recording(process, sig, *args, **kwargs):
        signals.append(int(sig))
        return original(process, sig, *args, **kwargs)

    monkeypatch.setattr(engine_supervisor, "signal_process_tree", recording)

    async def handler(request, body):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        frames = _partial_frames("openai_chat")
        try:
            for _ in range(300):
                await response.write(frames[-1])
                await asyncio.sleep(0.2)
        except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
            raise
        return response

    async with _through_engine(tmp_path, monkeypatch, "openai_chat", handler) as harness:
        connection = harness.adapter.supervisor.client_if_running().connection
        url = connection.base_url + "/v1/chat/completions"
        body = {"model": f'{harness.adapter.state_store.list_sources()[0].prefix}/{MODEL}', "stream": True,
                "messages": [{"role": "user", "content": "x"}]}
        async with aiohttp.ClientSession() as client:
            async with client.post(url, headers={"Authorization": f"Bearer {connection.gateway_token}"},
                                   json=body) as response:
                assert response.status == 200, await response.text()
                await response.content.readuntil(b"partial")
                started = time.monotonic()
                await asyncio.to_thread(harness.adapter.supervisor.stop)
                stop_seconds = round(time.monotonic() - started, 3)
                try:
                    await asyncio.wait_for(response.content.read(), timeout=5)
                    stream_end = "eof"
                except aiohttp.ClientPayloadError:
                    stream_end = "payload_error"
                except asyncio.TimeoutError:
                    stream_end = "still_open"
    _record(tmp_path, {"signals": signals, "stop_seconds": stop_seconds, "stream_end": stream_end})
    assert signals == [int(signal.SIGTERM)], signals
    assert stream_end != "still_open"


@pytest.mark.parametrize(("model_id", "thinking"), [
    # Claude 4.5 takes a token budget, and refuses adaptive thinking.
    ("claude-sonnet-4-5", {"type": "enabled", "budget_tokens": 4000}),
    # Claude 4.6 and later take adaptive thinking; the engine maps a budget to it.
    ("claude-sonnet-4-6", {"type": "adaptive"}),
])
async def test_budget_thinking_reaches_a_claude_model_as_the_kind_it_takes(tmp_path, monkeypatch, model_id, thinking):
    """#2737: the pinned engine rewrote budget thinking for a Claude 4.5 model into adaptive thinking."""

    async def answer(_request, _body):
        return web.json_response({
            "id": "msg_wire", "type": "message", "role": "assistant", "model": model_id,
            "content": [{"type": "text", "text": "."}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 1},
        })

    async with _through_engine(
        tmp_path, monkeypatch, "anthropic", answer, model_id=model_id, efforts=("low", "medium", "high", "max"),
    ) as harness:
        url, body = _frontend_request("anthropic", harness.hop, stream=False, extra={
            "max_tokens": 8000, "thinking": {"type": "enabled", "budget_tokens": 4000},
        })
        observed = await _post(url, harness.hop, body)
    assert observed["status"] == 200, observed
    (sent,) = harness.requests[0]
    assert sent["body"]["thinking"] == thinking
    assert ("output_config" in sent["body"]) is (thinking["type"] == "adaptive")


_LONG = "what was said before, and some of it again. " * 3000


def _long(protocol: str) -> dict:
    """The one message of ``_frontend_request``, as long as a conversation that goes whole."""
    if protocol == "google":
        return {"contents": [{"role": "user", "parts": [{"text": _LONG}]}]}
    return {"input": _LONG} if protocol == "openai_responses" else {"messages": [{"role": "user", "content": _LONG}]}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_large_request_to_a_relay_goes_compressed_and_arrives_whole(tmp_path, monkeypatch, protocol) -> None:
    """MH-GZIP-001: and a small one stays as it is."""
    async with _through_engine(tmp_path, monkeypatch, protocol, await _healthy(protocol, read=30_000)) as harness:
        seen = []
        for extra in (_long(protocol), {}, _long(protocol)):
            url, body = _frontend_request(protocol, harness.hop, stream=True, extra=extra)
            seen.append(await _post(url, harness.hop, body))
    calls = harness.requests[0]
    _record(tmp_path, {"protocol": protocol, "encodings": [call["encoding"] for call in calls]})
    assert [observed["status"] for observed in seen] == [200, 200, 200], seen
    assert [call["encoding"] for call in calls] == ["gzip", None, "gzip"]
    assert _LONG in json.dumps(calls[0]["body"]) and _LONG in json.dumps(calls[2]["body"])


@pytest.mark.parametrize("refusal", [400, 415])
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_relay_that_takes_no_compressed_request_serves_as_before(tmp_path, monkeypatch, protocol, refusal) -> None:
    """MH-GZIP-002: nobody notices, and it is not asked again."""
    healthy = await _healthy(protocol, read=30_000)

    async def handler(request, body):
        if request.headers.get("Content-Encoding"):
            return web.json_response({"error": {"message": "invalid character", "type": "invalid_request_error"}}, status=refusal)
        return await healthy(request, body)

    async with _through_engine(tmp_path, monkeypatch, protocol, handler) as harness:
        seen = []
        for _ in range(3):
            url, body = _frontend_request(protocol, harness.hop, stream=True, extra=_long(protocol))
            seen.append(await _post(url, harness.hop, body))
        outcome = await harness.outcome()
    calls = harness.requests[0]
    _record(tmp_path, {"protocol": protocol, "encodings": [call["encoding"] for call in calls], "outcome": outcome})
    assert [observed["status"] for observed in seen] == [200, 200, 200], seen
    assert [call["encoding"] for call in calls] == ["gzip", None, None, None]
    assert outcome["failed_attempts"] == []


def _in_one_piece(protocol: str, read: int) -> dict:
    """The answer of ``_healthy`` to a request that asks for no stream."""
    return {
        "anthropic": {"id": "msg_fixture", "type": "message", "role": "assistant", "model": MODEL,
                      "content": [{"type": "text", "text": "."}], "stop_reason": "end_turn",
                      "usage": {"input_tokens": read, "output_tokens": 1}},
        "openai_chat": {"id": "chatcmpl-fixture", "object": "chat.completion", "created": 1700000000, "model": MODEL,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "."}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": read, "completion_tokens": 1, "total_tokens": read + 1}},
        "openai_responses": {"id": "resp_fixture", "object": "response", "status": "completed", "model": MODEL,
                             "output": [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                                         "content": [{"type": "output_text", "text": ".", "annotations": []}]}],
                             "usage": {"input_tokens": read, "output_tokens": 1, "total_tokens": read + 1}},
        "google": {"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "."}]},
                                   "finishReason": "STOP"}], "modelVersion": MODEL,
                   "usageMetadata": {"promptTokenCount": read, "candidatesTokenCount": 1, "totalTokenCount": read + 1}},
    }[protocol]


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "whole"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_relay_that_answers_without_having_read_gets_plain_ones_from_the_next_request_on(
    tmp_path, monkeypatch, protocol, stream,
) -> None:
    """MH-GZIP-003: its answer looks like any other; only the tokens it reports tell."""

    async def handler(request, body):
        read = 12 if request.headers.get("Content-Encoding") else 30_000
        if body.get("stream") or "stream" in request.path:
            return await (await _healthy(protocol, read=read))(request, body)
        return web.json_response(_in_one_piece(protocol, read))

    async with _through_engine(tmp_path, monkeypatch, protocol, handler) as harness:
        seen = []
        for _ in range(3):
            url, body = _frontend_request(protocol, harness.hop, stream=stream, extra=_long(protocol))
            seen.append(await _post(url, harness.hop, body))
        outcome = await harness.outcome()
    calls = harness.requests[0]
    _record(tmp_path, {"protocol": protocol, "stream": stream, "encodings": [call["encoding"] for call in calls],
                       "outcome": outcome, "seconds": [observed["seconds"] for observed in seen]})
    assert [observed["status"] for observed in seen] == [200, 200, 200], seen
    assert [call["encoding"] for call in calls] == ["gzip", None, None]
    assert _LONG in json.dumps(calls[1]["body"]) and _LONG in json.dumps(calls[2]["body"])
    assert outcome["failed_attempts"] == []


@pytest.mark.parametrize("frontend", ["anthropic", "openai_responses"])
async def test_every_program_hears_when_a_used_up_subscription_returns(tmp_path, monkeypatch, frontend) -> None:
    """MH-RETRY-ADVICE-008: Claude Code on an OpenAI-type Source too, whose error the engine rewrites."""

    async def handler(request, body):
        return web.json_response({"error": {
            "type": "usage_limit_reached", "message": "The usage limit has been reached", "plan_type": "plus",
            "resets_at": int(time.time()) + 5400, "resets_in_seconds": 5400}}, status=429)

    async with _through_engine(tmp_path, monkeypatch, "openai_responses", handler) as harness:
        client = harness.adapter.supervisor.client()
        source = harness.adapter.state_store.get_source("src_wire0000")
        words = {"anthropic": {"max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]},
                 "openai_responses": {"input": "hello"}}[frontend]
        handle = await client.invoke(source, MODEL, words, stream=True, request_protocol=frontend)
        outcome = await handle.outcome()
        await handle.close_stream()
    decision = classify_outcome(outcome)
    reset = quota_reset_evidence(decision, outcome)
    assert decision.reason == "quota_exhausted" and reset is not None, outcome
    assert (reset - outcome.response_received_at).total_seconds() == pytest.approx(5400, abs=5)
