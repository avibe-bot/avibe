"""Hosted-tool request building (``vibey-hosted-tools.md`` §3.5, §4.1), read on the wire.

``ModelRequest.tools`` is the one owner of what a request declares. A search tool's canonical spec is sent as the
overlay's declaration, verbatim and in its place, on a hop whose facts assume it runs natively, with its Responses
``include`` values, and that request is pinned to the hop's Source; anywhere else the spec is an ordinary function.
The tests read requests through ``build_wire_request``, which must be exactly what the adapter sends.
Scenario MH-HOSTED-VIBEY-001.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from core.agent_core.ai._common import PIN_SOURCE_HEADER
from core.agent_core.ai.provider import (
    Done,
    HostedToolRoute,
    ModelEndpoint,
    ModelRequest,
)
from core.agent_core.ai.registry import create_adapter
from tests.agent_core.ai._wire import build_wire_request
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.agent_core.tools.hosted import hosted_tool_spec

SOURCE = "src_hostedprobe1"
READ = ToolSpec("read", "Read a file.", {"type": "object", "properties": {"path": {"type": "string"}}})
BASH = ToolSpec("bash", "Run a command.", {"type": "object", "properties": {"command": {"type": "string"}}})
WEB = hosted_tool_spec("web_search")
X = hosted_tool_spec("x_search")
# The §4.1 declarations, as HopResolution carries them from the overlay.
ANTHROPIC_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 5}
OPENAI_SEARCH = {"type": "web_search"}
X_SEARCH = {"type": "x_search"}
SOURCES_INCLUDE = "web_search_call.action.sources"
PROVIDER = {"anthropic": "anthropic", "openai_responses": "openai", "openai_chat": "openai"}
STREAMS = {
    "anthropic": (
        'data: {"type":"message_start","message":{"usage":{}}}\n\n'
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
        'data: {"type":"content_block_stop","index":0}\n\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
        'data: {"type":"message_stop"}\n\n'
    ),
    "openai_responses": (
        'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1"}}\n\n'
        'data: {"type":"response.output_text.delta","output_index":0,"delta":"ok"}\n\n'
        'data: {"type":"response.completed","response":{"status":"completed","output":null}}\n\n'
    ),
    "openai_chat": (
        'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        "data: [DONE]\n\n"
    ),
}


def _native(declaration: dict[str, Any], include: tuple[str, ...] = ()) -> HostedToolRoute:
    return HostedToolRoute("native", False, declaration=declaration, include=include)


PROXY = HostedToolRoute("proxy", False)


def _request(
    protocol: str,
    hosted: dict[str, HostedToolRoute],
    *,
    tools: tuple[ToolSpec, ...] = (READ, BASH),
    effort: str | None = "high",
    source_id: str | None = SOURCE,
) -> ModelRequest:
    return ModelRequest(
        endpoint=ModelEndpoint(
            protocol,  # type: ignore[arg-type]
            "http://hub.invalid/vibey/v1",
            "claude-opus-5-5" if protocol == "anthropic" else "grok-4.6",
            "hub-token",
            request_headers={"x-avibe-turn": "turn-1"},
            provider=PROVIDER[protocol],
            source_id=source_id,
            hosted_tools=hosted,
        ),
        system="You are a coding agent.",
        messages=(UserMessage((TextBlock("search for 'Avibe local-first agent OS'"),)),),
        tools=tools,
        max_tokens=256,
        reasoning_effort=effort,
    )


def _function_names(protocol: str, entries: list[dict[str, Any]]) -> list[str]:
    if protocol == "openai_chat":
        return [entry["function"]["name"] for entry in entries]
    return [entry["name"] for entry in entries]


@pytest.mark.parametrize(
    ("protocol", "hosted", "tools", "declared", "include"),
    [
        ("anthropic", {"web_search": _native(ANTHROPIC_SEARCH)}, (WEB, READ, BASH), [ANTHROPIC_SEARCH], None),
        (
            "openai_responses",
            {"web_search": _native(OPENAI_SEARCH, (SOURCES_INCLUDE,))},
            (WEB, READ, BASH),
            [OPENAI_SEARCH],
            ["reasoning.encrypted_content", SOURCES_INCLUDE],
        ),
        # xAI: both search tools native, neither needing an include.
        (
            "openai_responses",
            {"web_search": _native(OPENAI_SEARCH), "x_search": _native(X_SEARCH)},
            (WEB, X, READ, BASH),
            [OPENAI_SEARCH, X_SEARCH],
            ["reasoning.encrypted_content"],
        ),
    ],
)
async def test_a_hosted_spec_on_a_native_route_is_sent_as_the_declaration_in_its_place_and_pinned(
    protocol: str,
    hosted: dict[str, HostedToolRoute],
    tools: tuple[ToolSpec, ...],
    declared: list[dict[str, Any]],
    include: list[str] | None,
) -> None:
    wire = await build_wire_request(_request(protocol, hosted, tools=tools), gateway=True)

    sent = wire.body["tools"]
    assert sent[: len(declared)] == declared
    assert _function_names(protocol, sent[len(declared) :]) == ["read", "bash"]
    assert wire.body.get("include") == include
    assert wire.headers[PIN_SOURCE_HEADER] == SOURCE
    if protocol == "anthropic":
        # The tools breakpoint stays on the last function tool; a server tool never carries it.
        assert [index for index, tool in enumerate(sent) if "cache_control" in tool] == [len(sent) - 1]


@pytest.mark.parametrize("protocol", ["anthropic", "openai_responses", "openai_chat"])
@pytest.mark.parametrize(
    ("hosted", "tools", "functions"),
    [
        ({}, (READ, BASH), ["read", "bash"]),
        # A proxied hosted tool is its canonical function.
        ({"web_search": PROXY}, (WEB, READ, BASH), ["web_search", "read", "bash"]),
        # The endpoint alone declares nothing: a native route for a tool the request does not carry sends nothing.
        ({"web_search": _native(OPENAI_SEARCH, (SOURCES_INCLUDE,))}, (READ, BASH), ["read", "bash"]),
    ],
    ids=["no-route", "proxy-route", "native-route-undeclared"],
)
async def test_without_a_declared_native_tool_every_tool_is_a_function_and_the_request_unpinned(
    protocol: str, hosted: dict[str, HostedToolRoute], tools: tuple[ToolSpec, ...], functions: list[str]
) -> None:
    wire = await build_wire_request(_request(protocol, hosted, tools=tools), gateway=True)

    assert _function_names(protocol, wire.body["tools"]) == functions
    assert PIN_SOURCE_HEADER not in wire.headers
    if protocol == "openai_responses":
        assert wire.body["include"] == ["reasoning.encrypted_content"]


@pytest.mark.parametrize(
    ("protocol", "hosted", "tools"),
    [
        ("anthropic", {"web_search": _native(ANTHROPIC_SEARCH)}, (WEB, READ, BASH)),
        ("openai_responses", {"web_search": _native(OPENAI_SEARCH, (SOURCES_INCLUDE,))}, (WEB, READ, BASH)),
        ("openai_chat", {"web_search": PROXY}, (WEB, READ, BASH)),
    ],
)
async def test_the_wire_builder_the_tests_read_is_exactly_the_request_the_adapter_sends(
    protocol: str, hosted: dict[str, HostedToolRoute], tools: tuple[ToolSpec, ...]
) -> None:
    request = _request(protocol, hosted, tools=tools)
    sent: list[httpx.Request] = []

    def gateway(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=STREAMS[protocol])

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        adapter = create_adapter(protocol, client=client, gateway=True)  # type: ignore[arg-type]
        events = [event async for event in adapter.stream(request, CancelToken())]
    built = await build_wire_request(request, gateway=True)

    assert isinstance(events[-1], Done)
    (wire,) = sent
    assert str(wire.url) == built.url
    assert {key: wire.headers[key] for key in built.headers} == built.headers
    assert json.loads(wire.content) == built.body


async def test_a_native_declaration_is_never_sent_unpinned() -> None:
    """Unpinned, the gateway could fail a native declaration over to a hop that does not run the tool."""

    request = _request("anthropic", {"web_search": _native(ANTHROPIC_SEARCH)}, tools=(WEB, READ), source_id=None)

    with pytest.raises(ValueError, match="pinned"):
        await build_wire_request(request, gateway=True)


@pytest.mark.parametrize("protocol", ["anthropic", "openai_responses", "openai_chat"])
async def test_the_request_body_is_encoded_off_the_loop_into_the_same_bytes(protocol: str) -> None:
    """A large context's JSON encode took up to ~50 ms on the controller loop.
    It now runs on a worker thread and must produce exactly the bytes an
    on-loop ``build_request`` would: what reaches the model may not change."""
    import threading

    hosted = {"web_search": PROXY} if protocol == "openai_chat" else (
        {"web_search": _native(ANTHROPIC_SEARCH)} if protocol == "anthropic"
        else {"web_search": _native(OPENAI_SEARCH, (SOURCES_INCLUDE,))}
    )
    request = _request(protocol, hosted, tools=(WEB, READ, BASH))
    sent: list[httpx.Request] = []
    built_on: list[int] = []
    loop_thread = threading.get_ident()

    def gateway(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=STREAMS[protocol])

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        original = client.build_request

        def build_request(*args, **kwargs):
            built_on.append(threading.get_ident())
            return original(*args, **kwargs)

        client.build_request = build_request  # type: ignore[method-assign]
        adapter = create_adapter(protocol, client=client, gateway=True)  # type: ignore[arg-type]
        events = [event async for event in adapter.stream(request, CancelToken())]
        built = await build_wire_request(request, gateway=True)
        on_loop = original("POST", built.url, json=built.body, headers=built.headers)

    assert isinstance(events[-1], Done)
    (wire,) = sent
    assert built_on and loop_thread not in built_on
    assert wire.content == on_loop.content


async def test_a_stop_during_the_off_loop_encode_sends_nothing_and_ends_aborted() -> None:
    import threading

    request = _request("openai_chat", {"web_search": PROXY}, tools=(WEB, READ, BASH))
    sent: list[httpx.Request] = []
    entered, release = threading.Event(), threading.Event()

    def gateway(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=STREAMS["openai_chat"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        original = client.build_request

        def build_request(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return original(*args, **kwargs)

        client.build_request = build_request  # type: ignore[method-assign]
        adapter = create_adapter("openai_chat", client=client, gateway=True)  # type: ignore[arg-type]
        token = CancelToken()

        async def collect():
            return [event async for event in adapter.stream(request, token)]

        streaming = asyncio.create_task(collect())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            token.cancel()
            events = await asyncio.wait_for(streaming, 5)  # Stop does not wait for the encode
        finally:
            release.set()

    assert sent == []
    assert getattr(events[-1], "kind", None) == "aborted"


async def test_a_stop_right_after_the_encode_completes_records_and_sends_nothing(monkeypatch, tmp_path) -> None:
    from core.agent_core.ai import _common, request_artifacts

    request = _request("openai_chat", {"web_search": PROXY}, tools=(WEB, READ, BASH))
    sent: list[httpx.Request] = []
    store = request_artifacts.RequestArtifactStore(tmp_path / "requests")
    token = CancelToken()
    original_await = _common._await_network
    calls = 0

    async def await_then_stop(awaitable, cancel, **kwargs):
        nonlocal calls
        calls += 1
        result = await original_await(awaitable, cancel, **kwargs)
        if calls == 1:
            token.cancel()  # Stop lands after the encode won, before anything is recorded
        return result

    monkeypatch.setattr(_common, "_await_network", await_then_stop)

    def gateway(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=STREAMS["openai_chat"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        adapter = create_adapter("openai_chat", client=client, gateway=True)  # type: ignore[arg-type]
        with request_artifacts.capture_model_requests(store):
            events = [event async for event in adapter.stream(request, token)]

    await asyncio.get_running_loop().run_in_executor(request_artifacts._worker(), lambda: None)
    assert sent == [] and not store.root.exists()
    assert getattr(events[-1], "kind", None) == "aborted"
