"""The existing successful-wire receipt scopes a payload-free first veto detail."""

from dataclasses import replace

import httpx
import pytest

from core.agent_core.ai.anthropic import AnthropicAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from tests.agent_core.ai import test_hosted_pause_turn as pause
from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS


@pytest.mark.parametrize(
    "source_kind,case,binding,detail",
    [
        ("subscription", "repeated_delta", "stream_lifecycle", "duplicate_message_delta"),
        ("subscription", "unclosed_block", "stream_lifecycle", "message_delta_before_block_stop"),
        ("subscription", "initial_content", "stream_lifecycle", "nonempty_message_start"),
        ("subscription", "unknown_then_delta", "stream_lifecycle", "unknown_event"),
        ("subscription", "truncated", "provider_error", None),
        ("subscription", "normal", "bound", None),
        ("relay_key", "repeated_delta", "stream_lifecycle", None),
    ],
)
async def test_subscription_create_records_only_the_first_lifecycle_veto(source_kind, case, binding, detail):
    obs = ThreadObservation(f"veto-fixture-{source_kind}-{case}")
    # A previous receipt cannot make the current wire look like a subscription send.
    wires = [{"source_kind": "subscription"}]
    req = replace(pause._request(), tools=(), thread_observation=obs, successful_wires=wires)
    start, rest = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_fixture","usage":{"input_tokens":22000}').split("\n\n", 1)
    delta = 'data: {"type":"message_delta","delta":{},"usage":{"output_tokens":1}}\n\n'
    if case in ("repeated_delta", "unknown_then_delta"):
        rest = rest.replace('data: {"type":"message_delta"', delta + 'data: {"type":"message_delta"', 1)
    if case == "unknown_then_delta":
        rest = 'event: private-fixture-extension\ndata: private-fixture-payload\n\n' + rest
    elif case == "initial_content":
        start = start.replace('"id":"msg_fixture"', '"id":"msg_fixture","content":[{"type":"text","text":"private-fixture-payload"}]')
    elif case == "unclosed_block":
        rest = rest.replace('data: {"type":"content_block_stop","index":0}\n\n', '')
    elif case == "truncated":
        rest = rest.replace('data: {"type":"message_stop"}\n\n', '')

    def reply(wire):
        return httpx.Response(200, headers={**pause._served(), "x-avibe-source-kind": source_kind}, text=start + "\n\n" + rest)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        events = [event async for event in AnthropicAdapter(client, gateway=True).stream(req, CancelToken())]
    assert isinstance(events[-1], ProviderError if case == "truncated" else Done)
    assert len(obs.attempts) == 1 and obs.attempts[0]["mode"] == "create"
    assert obs.attempts[0]["binding"] == binding
    if detail is None:
        assert "binding_detail" not in obs.attempts[0]
    else:
        assert obs.attempts[0]["binding_detail"] == detail
    assert "private-fixture" not in repr(obs.attempts)
