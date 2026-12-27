"""Vibey Chat history is finalized against the admitted Source, not the launch vendor."""

import json

import httpx
import pytest

from core.agent_core.ai.openai_chat import OpenAIChatAdapter, tool_reasoning_history
from core.agent_core.ai.provider import Done, ModelRequest
from core.agent_core.cancel import CancelToken
from core.agent_core.harness.context import render_summary
from core.agent_core.messages import (
    AssistantMessage, Origin, TextBlock, ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage,
)
from core.agent_core.tools.base import ToolSpec
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.request import ModelHubRequest
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import selection_from_hop
from tests.test_model_hub_l3 import InvokeHandle, LiveInvokeHandle, _outcome, _source
from vibe.model_hub_runtime.api_key_vendors import api_key_vendor_catalog
from tests.test_model_hub_vibey_consumer import _body, _vibey_service


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor", ["deepseek", "kimi"])
@pytest.mark.parametrize("old,effort", [
    (Origin("anthropic", "anthropic", "claude"), "high"), (Origin("openai", "openai_responses", "gpt"), "high"),
    (Origin("gemini", "google", "gemini"), "high"), (Origin("anthropic", "anthropic", "claude"), None),
    (None, "high"), (None, None), (None, "none"),
])
async def test_thinking_chat_tool_history_after_switch_or_failover(tmp_path, vendor, old, effort):
    target = _source("src_target0001", "Target", vendor=vendor, protocol="openai_chat")
    sources = [target]
    if old is None:
        sources.insert(0, _source("src_primary01", "Primary", vendor="custom", protocol="openai_chat"))
    service = _vibey_service(tmp_path, sources)
    attempts = []

    async def upstream(source_id, model_id, request, stream, origin, *, on_admitted=None):
        if on_admitted:
            on_admitted()
        attempts.append(request)
        if source_id != target.id:
            return InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error"))
        if effort != "none" and any(m.get("tool_calls") and not m.get("reasoning_content") for m in request["messages"]):
            return InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, source_id=source_id, status=400,
                                         code="invalid_request_error", message="reasoning_content required"))
        return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=source_id), (_body("openai_chat", True),))

    service.adapter.invoke = upstream
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:fixture", turn_id="tool-history")
        endpoint = selection_from_hop(hop).endpoint
        checkpoint = render_summary(checkpoint="Earlier work", files_read=(), files_read_omitted=False,
                                    files_modified=(), files_modified_omitted=False, shown=1, earlier_record=None)
        previous = old or Origin(endpoint.provider, endpoint.protocol, endpoint.model_id)
        identity = "old" if old else endpoint.source_identity
        messages = (
            UserMessage((TextBlock(checkpoint),)),
            AssistantMessage((ThinkingBlock("private plain", signature="reasoning_content"), TextBlock("starting")),
                             previous, "stop", source_identity=identity),
            UserMessage((TextBlock("continue"),)),
            AssistantMessage((ThinkingBlock("private tool", signature="reasoning_content"), ToolCallBlock("call_1", "read")),
                             previous, "tool_use", source_identity=identity),
            ToolResultMessage("call_1", "read", (TextBlock("done"),)),
            AssistantMessage((ToolCallBlock("call_2", "read"),), previous, "tool_use", source_identity=identity),
            ToolResultMessage("call_2", "read", (TextBlock("more"),)),
        )
        request = ModelRequest(endpoint, "system", messages, (ToolSpec("read", "Read", {"type": "object"}),), 128, effort)
        async with httpx.AsyncClient(trust_env=False) as client:
            adapter = OpenAIChatAdapter(client, gateway=True)
            events = [event async for event in adapter.stream(request, CancelToken())]
        assert isinstance(events[-1], Done), events[-1]
        assert len(attempts) == (1 if old else 2)
        if not old:
            assert [m.get("reasoning_content") for m in attempts[0]["messages"] if m["role"] == "assistant"] == [
                "private plain", "private tool", None,
            ]
        sent = attempts[-1]["messages"]
        assert "private" not in json.dumps(sent)
        assert sent[1]["content"] == checkpoint
        assert sent[2] == {"role": "assistant", "content": "starting", **({} if old else {"reasoning_content": " "})}
        assert attempts[-1].get("reasoning_effort") == effort
        assert sent[-4]["reasoning_content"] == " "
        assert sent[-4]["tool_calls"][0]["id"] == sent[-3]["tool_call_id"] == "call_1"
        assert sent[-2]["tool_calls"][0]["id"] == sent[-1]["tool_call_id"] == "call_2"
        if effort == "none":
            assert "reasoning_content" not in sent[-2]
        else:
            assert sent[-2]["reasoning_content"] == " "
    finally:
        await gateway.close()


@pytest.mark.parametrize("settings,route", [
    ({}, None), ({"reasoning_effort": "none"}, None), ({"reasoning_effort": "off"}, None),
    ({"reasoning_effort": "disabled"}, None), ({"reasoning_effort": "0"}, None),
    ({"reasoning_effort": "false"}, None), ({"reasoning_effort": "high"}, None),
    ({"thinking": {"type": "disabled"}}, None), ({}, "off"),
])
def test_only_missing_tool_reasoning_is_filled_and_retries_keep_the_original_body(settings, route):
    call = {"role": "assistant", "tool_calls": [{"id": "one"}, {"id": "two"}]}
    own = {**call, "reasoning_content": "  own thought  "}
    payload = ModelHubRequest({"messages": [call, own], **settings}, protocol="openai_chat", routing_effort=route)
    original = json.dumps(payload)
    result = tool_reasoning_history(payload, other_account=False)
    if not route and settings in ({}, {"reasoning_effort": "high"}):
        assert result == [{**call, "reasoning_content": " "}, own]
    else:
        assert result is None
    assert json.dumps(payload) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor,root", [
    ("deepseek", "https://relay.example/v1"), ("kimi", "https://api.moonshot.cn/relay"),
    ("custom", "https://api.deepseek.com"), ("zhipuai", None),
    ("deepseek", "https://api.deepseek.com/v1"), ("kimi", "https://api.moonshot.cn/v1"),
])
async def test_chat_compatibility_is_scoped_to_the_official_key_endpoint(tmp_path, vendor, root):
    import aiohttp

    assert {v.id for v in api_key_vendor_catalog() if v.chat_tool_reasoning_required} == {"deepseek", "kimi"}
    source = _source("src_primary01", "Target", vendor=vendor, protocol="openai_chat")
    source.base_url = root
    service = _vibey_service(tmp_path, [source], handles=[LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (b"{}",))])
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:fixture", turn_id="tool-endpoint")
        row = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
               "function": {"name": "read", "arguments": "{}"}}]}
        messages = [row, {"role": "tool", "tool_call_id": "call_1", "content": "done"}]
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.post(
                hop["base_url"] + "/chat/completions",
                headers={"Authorization": "Bearer " + hop["token"], **hop["request_headers"]},
                json={"model": hop["runtime_model"], "messages": messages, "reasoning_effort": "high"},
            ) as response:
                assert response.status == 200
        if (vendor, root) in (("deepseek", "https://api.deepseek.com/v1"), ("kimi", "https://api.moonshot.cn/v1")):
            row["reasoning_content"] = " "
        assert json.dumps(service.adapter.requests[0]["messages"]) == json.dumps(messages)
    finally:
        await gateway.close()
