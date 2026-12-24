"""Ownership contract for the structural request copies."""

from dataclasses import fields, is_dataclass, replace
from types import UnionType
from typing import Any, Literal, Mapping, Optional, Union, get_args, get_origin, get_type_hints

import pytest

from core.agent_core.ai.provider import HostedToolRoute, ModelEndpoint
from core.agent_core.ai.transform import transform_messages
from core.agent_core.cloning import clone_endpoint, clone_messages, clone_tool_spec
from core.agent_core.messages import (
    AssistantMessage, HostedAction, HostedNative, HostedRecord, HostedResult, HostedSummary, HostedToolBlock,
    Message, ThinkingBlock, ToolCallBlock, ToolResultMessage, Usage, text,
)
from core.agent_core.tools.base import ToolSpec
from core.handlers.model_hub.native_refusal import NativeRefusal
from tests.agent_core.fakes import ENDPOINT, ORIGIN, user


def test_every_field_shared_by_the_cloner_is_deeply_immutable():
    # Follow the full type graph (including new content variants), not just fields used in today's fixtures.
    copied = {
        (ToolCallBlock, "arguments"): dict[str, Any],
        (HostedNative, "payload"): tuple[dict[str, Any], ...],
        (HostedSummary, "counts"): Mapping[str, int],
        (Usage, "cache_writes_by_ttl"): Optional[Mapping[str, int]],
        (ToolSpec, "input_schema"): Mapping[str, Any],
        (ModelEndpoint, "request_headers"): Mapping[str, str],
        (ModelEndpoint, "hosted_tools"): Mapping[str, HostedToolRoute],
        (HostedToolRoute, "declaration"): Optional[Mapping[str, Any]],
    }
    # Consume each exception once: a new path to e.g. Usage needs its own ownership review.

    def check(kind, path):
        if kind in (str, bool, int, float, type(None), NativeRefusal, Ellipsis) or get_origin(kind) is Literal:
            return
        if get_origin(kind) in (Union, UnionType, tuple, frozenset):
            for member in get_args(kind):
                check(member, path)
            return
        assert is_dataclass(kind) and kind.__dataclass_params__.frozen, f"review clone ownership: {path}: {kind}"
        hints = get_type_hints(kind)
        for field in fields(kind):
            key = kind, field.name
            if key in copied:
                assert hints[field.name] == copied.pop(key)
            else:
                check(hints[field.name], f"{kind.__name__}.{field.name}")

    for root in (Message, ModelEndpoint, HostedToolRoute, ToolSpec):
        check(root, str(root))
    assert not copied


def test_history_shares_immutable_values_but_owns_every_mutable_branch():
    call = ToolCallBlock("call", "echo", {"nested": [{"values": [1]}]})
    hosted = HostedToolBlock(
        "search", "web_search", HostedAction("search", queries=("q",)), HostedRecord("completed"),
        HostedNative("src_abcdefgh", ({"items": [{"values": [1]}]},)),
    )
    response = AssistantMessage(
        (text("answer"), ThinkingBlock("thought"), call, hosted), ORIGIN, "tool_use",
        usage=Usage(cache_write_tokens=3, cache_writes_by_ttl={"5m": 1}), hosted_summary=HostedSummary({"searches": 1}),
    )
    prompt = user("start")
    failed = HostedResult(HostedRecord("failed", error="unavailable"))
    result = ToolResultMessage("search", "web_search", (text("result"),), is_error=True, hosted=failed)
    first, owned, last = clone_messages((prompt, response, result))
    assert first is prompt and last is result and owned.origin is ORIGIN
    assert owned.content[0] is response.content[0] and owned.content[1] is response.content[1]
    assert owned.content[3].record is hosted.record
    owned.tool_calls[0].arguments["nested"][0]["values"].append(2)
    owned.content[3].native.payload[0]["items"][0]["values"].append(2)
    owned.hosted_summary.counts["searches"] = 2
    owned.usage.cache_writes_by_ttl["5m"] = 2
    assert call.arguments == {"nested": [{"values": [1]}]}
    assert hosted.native.payload == ({"items": [{"values": [1]}]},)
    assert response.hosted_summary.counts == {"searches": 1}
    assert response.usage.cache_writes_by_ttl == {"5m": 1}


def test_request_owns_schemas_headers_routes_and_nested_declarations():
    spec = ToolSpec("echo", "test", {"oneOf": [{"enum": [1]}], "extension": {1}})
    route = HostedToolRoute("native", True, {"type": "search", "options": [{"filters": [1]}]})
    endpoint = replace(ENDPOINT, request_headers={"X-Test": "base"}, hosted_tools={"web_search": route})
    schema = clone_tool_spec(spec).input_schema
    schema["oneOf"][0]["enum"].append(2)
    schema["extension"].add(2)  # non-JSON extension takes the deepcopy fallback
    owned = clone_endpoint(endpoint)
    owned.request_headers.clear()
    owned.hosted_tools.pop("web_search").declaration["options"][0]["filters"].append(2)
    assert spec.input_schema == {"oneOf": [{"enum": [1]}], "extension": {1}}
    assert endpoint.request_headers == {"X-Test": "base"}
    assert endpoint.hosted_tools["web_search"].declaration == {"type": "search", "options": [{"filters": [1]}]}


def test_unchanged_wire_call_still_detaches_and_validates_hook_edited_arguments():
    call = ToolCallBlock("call", "echo", {"nested": [1]}, native_id="native", signature="signature")
    history = (AssistantMessage((call,), ORIGIN, "tool_use"),)
    wire = transform_messages(history, ORIGIN)[0].tool_calls[0]
    assert wire == call
    wire.arguments["nested"].append(2)
    assert call.arguments == {"nested": [1]}
    call.arguments["nested"].append(float("nan"))
    with pytest.raises(ValueError, match="finite"):
        transform_messages(history, ORIGIN)
