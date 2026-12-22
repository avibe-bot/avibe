"""Detach request-owned data without rebuilding immutable canonical history."""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from typing import Sequence

from core.agent_core.ai.provider import ModelEndpoint
from core.agent_core.messages import (
    AssistantContent, AssistantMessage, HostedToolBlock, Message, ToolCallBlock, clone_json,
)
from core.agent_core.tools.base import ToolSpec


def _clone_block(block: AssistantContent) -> AssistantContent:
    # These two constructors validate and copy external data. For a snapshot of an existing block,
    # shallow-copy the frozen shell and detach just the JSON on that private copy.
    if isinstance(block, ToolCallBlock):
        call = copy(block)
        object.__setattr__(call, "arguments", clone_json(block.arguments, {}))
        return call
    if isinstance(block, HostedToolBlock):
        native = copy(block.native)
        memo = {}
        object.__setattr__(native, "payload", tuple(clone_json(item, memo) for item in native.payload))
        return replace(block, native=native)
    return block


def clone_message(message: Message) -> Message:
    """Only assistant messages have mutable descendants in the canonical graph."""
    if not isinstance(message, AssistantMessage):
        return message
    usage = message.usage
    if usage is not None and usage.cache_writes_by_ttl is not None:
        usage = replace(usage, cache_writes_by_ttl=dict(usage.cache_writes_by_ttl))
    summary = message.hosted_summary
    if summary is not None:
        summary = replace(summary)  # HostedSummary.__post_init__ owns a fresh counts dict.
    elif usage is message.usage and not any(isinstance(block, ToolCallBlock) for block in message.content):
        return message
    return replace(message, content=tuple(map(_clone_block, message.content)), usage=usage, hosted_summary=summary)


def clone_messages(messages: Sequence[Message]) -> tuple[Message, ...]:
    return tuple(map(clone_message, messages))


def clone_tool_spec(spec: ToolSpec) -> ToolSpec:
    return replace(spec, input_schema=clone_json(spec.input_schema, {}))


def clone_endpoint(endpoint: ModelEndpoint) -> ModelEndpoint:
    routes = {
        name: replace(route, declaration=clone_json(route.declaration, {})) if route.declaration is not None else route
        for name, route in endpoint.hosted_tools.items()
    }
    return replace(endpoint, request_headers=dict(endpoint.request_headers), hosted_tools=routes)
