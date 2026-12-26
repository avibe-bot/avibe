"""Vibey must not turn a custom relay's private thoughts into assistant messages."""

import json
from dataclasses import replace

import httpx
import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.ai.responses_native import forget
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, ToolResultMessage, message_from_dict, message_to_dict
from core.handlers.model_hub.request import ModelHubRequest, without_opaque_history
from tests.agent_core.ai.test_provider_adapters import _request


@pytest.mark.asyncio
@pytest.mark.parametrize("vendor", ["custom", "openai", "xai"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("shape", ["array", "object", "delta", "summary", "encrypted", "mixed", "both", "unverified"])
async def test_relay_reasoning_on_full_history_retry(native, shape, vendor):
    base = _request("openai_responses", base_url="http://127.0.0.1/vibey/v1")
    endpoint = replace(base.endpoint, provider=vendor, via_hub=True, source_id="src_custom01",
                       source_identity="same", native_responses_grant="fixture" if native else None)
    session = "relay-retry"
    req = replace(base, endpoint=endpoint, thread_observation=ThreadObservation(session))
    served = {"provider": vendor, "api": "openai_responses", "model": endpoint.model_id, "source": endpoint.source_id}
    thought = {"type": "reasoning", "id": "rs_1"}
    part = {"type": "reasoning_text", "text": "private"}
    if shape in ("array", "object", "mixed", "both", "unverified"):
        thought["content"] = part if shape == "object" else [part]
        if shape == "mixed":
            thought["content"].append({"type": "summary_text", "text": "brief"})
    if shape in ("summary", "both"):
        thought["summary"] = [{"type": "summary_text", "text": "brief"}]
    elif shape == "encrypted":
        thought.update(encrypted_content="opaque", summary=[])
    call = {"type": "function_call", "name": "read", "id": "fc_1", "call_id": "call_1", "arguments": "{}"}
    frames = [{"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_1"}}]
    if shape in ("delta", "both", "mixed"):
        frames.append({"type": "response.reasoning_text.delta", "output_index": 0, "delta": "private"})
    frames.extend([{"type": "response.output_item.done", "output_index": 0, "item": thought},
                   {"type": "response.output_item.done", "output_index": 1, "item": call}])
    sent = []

    async def handle(packet):
        assert packet.url.path.endswith("/native") == native
        body = json.loads(packet.content)
        items = (body["request"] if native else body)["input"]
        sent.append(items)
        if shape != "encrypted" and ("private" in json.dumps(items) or any(i.get("type") == "reasoning" for i in items)):
            return httpx.Response(400, json={"error": {"message": "unexpected reasoning"}})
        rid = f"resp_{len(sent)}"
        events = list(frames) if len(sent) == 1 else []
        events.append({"type": "response.completed", "response": {"id": rid, "status": "completed",
                       "output": [thought, call] if len(sent) == 1 else []}})
        headers = {} if shape == "unverified" else {"x-avibe-served-hop": json.dumps(served), "x-avibe-source-kind": "relay_key"}
        if native:
            rows = [{"event": event} for event in events]
            rows.append({"disposition": "committed", "parent": {"association": "assoc", "response": rid}, "frame_bytes": 32})
            headers["content-type"] = "application/x-ndjson"
            return httpx.Response(200, headers=headers, content="".join(json.dumps(r) + "\n" for r in rows).encode())
        headers["content-type"] = "text/event-stream"
        return httpx.Response(200, headers=headers, content="".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = OpenAIResponsesAdapter(client, gateway=True)
            first = [e async for e in adapter.stream(req, CancelToken())][-1]
            if native and shape == "unverified":
                # A native commit requires verified provenance; it cannot supply an unverified transcript.
                assert isinstance(first, ProviderError) and first.kind == "invalid_request"
                assert len(sent) == 1
                return
            assert isinstance(first, Done), first
            saved = message_from_dict(message_to_dict(first.message))
            follow = replace(req, thread_observation=ThreadObservation(session, ordinary_retry=True),
                             messages=(*req.messages, saved, ToolResultMessage("call_1", "read", (TextBlock("ok"),))))
            last = [e async for e in adapter.stream(follow, CancelToken())][-1]
            assert isinstance(last, Done), last
    finally:
        forget(session)
    assert len(sent) == 2
    assert [i.get("type") for i in sent[-1][-2:]] == ["function_call", "function_call_output"]
    assert "private" not in json.dumps(sent[-1])
    if shape == "encrypted":
        assert thought in sent[-1]
    elif shape in ("summary", "mixed", "both"):
        assert "brief" in json.dumps(sent[-1])
    elif shape == "unverified":
        assert "private" not in json.dumps(message_to_dict(saved))
    else:
        assert "private" in json.dumps(message_to_dict(saved))
        assert len(sent[-1]) == 3


def test_vibey_failover_does_not_quote_typed_content_even_with_an_item_id():
    item = {"type": "reasoning", "id": "rs_1", "content": [{"type": "reasoning_text", "text": "private"}],
            "summary": [{"type": "summary_text", "text": "brief"}]}
    request = ModelHubRequest({"input": [item]}, protocol="openai_responses")
    assert without_opaque_history(request)["input"] == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "brief"}]},
    ]
