"""A half character in replayed JSON must not prevent the next reply."""

import json

import httpx
import pytest

from core.agent_core.ai._common import StreamAssembler
from core.agent_core.ai.preview import preview_wire_request
from core.agent_core.ai.provider import Done, ModelEndpoint, ModelRequest
from core.agent_core.ai.registry import create_adapter
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from core.agent_core.tools.base import ToolSpec
from tests.agent_core.agent import test_compaction as compaction
from tests.agent_core.agent.test_loop import collect, make_agent
from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS
from tests.agent_core.ai.test_hosted_replay import _ANSWERED, _sse
from tests.agent_core.fakes import ORIGIN, InMemoryTranscriptStore, assistant, user
from tests.test_transcript_store_contract import SESSION, _SQLite

BROKEN = "a\ud83d b\udc00 c\ud83d\ude00 d😀 中文"
FIXED = "a� b� c😀 d😀 中文"
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("protocol", ["anthropic", "google", "openai_chat", "openai_responses"])
async def test_repairs_only_the_wire_including_nested_arguments_and_names(protocol):
    sent = []

    def reply(wire):
        sent.append(wire.content)
        events = _ANSWERED.get(protocol, ({"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]},
                                                          "finishReason": "STOP"}]},))
        return httpx.Response(200, text=_sse(protocol, events))

    def request(sample):
        name = "read" + sample
        call = ToolCallBlock("call" + sample, name, {"key" + sample: ["value" + sample]})
        messages = (user("words" + sample), assistant("said" + sample, calls=(call,)),
                    ToolResultMessage(call.id, name, (text("result" + sample),)), user(r"literal \ud83d"))
        endpoint = ModelEndpoint(protocol, "https://model.test/v1", "model-x", "token")
        tools = (ToolSpec(name, "description" + sample, {"type": "object", "properties": {}}),)
        return ModelRequest(endpoint, "system" + sample, messages, tools, 4096)

    broken = request(BROKEN)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        adapter = create_adapter(protocol, client=client)
        for item in (request(FIXED), broken):
            events = [event async for event in adapter.stream(item, CancelToken())]
            assert isinstance(events[-1], Done), events[-1]
    normal = (await preview_wire_request(request(FIXED))).wire
    expected = httpx.Request("POST", normal.url, headers=normal.headers, json=normal.body).content
    assert sent == [expected, expected] and (await preview_wire_request(broken)).body == expected
    assert all(prefix + FIXED in expected.decode() for prefix in
               ("words", "said", "key", "value", "result", "read", "description", "system"))
    assert r"literal \\ud83d" in expected.decode() and broken == request(BROKEN)


async def test_threshold_checkpoint_can_send_bad_old_text():
    bodies = []

    def reply(wire):
        bodies.append(wire.content.decode())
        answer = compaction.CHECKPOINT if len(bodies) == 1 else "ok"
        return httpx.Response(200, text=SUCCESS.replace('"ok"', json.dumps(answer)))

    store = InMemoryTranscriptStore()
    await store.consume_input("session", "old", user(BROKEN + compaction.tokens(9_000)))
    await store.append_response("session", assistant(), final=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        adapter = create_adapter("anthropic", client=client)
        events = await compaction.cross(compaction.make_agent(adapter, store=store, selection=compaction.ROOMY))
    assert events[-1].reason == "completed" and len(bodies) == 2
    assert "<context-checkpoint-request>" in bodies[0] and FIXED in bodies[0]
    assert any(row.kind == "compaction" and row.payload["mode"] == "normal" for row in await store.load("session"))


async def test_bad_stored_model_text_and_tool_data_do_not_mute_later_input():
    db = _SQLite(adapter=False)
    bodies = []

    def reply(wire):
        bodies.append(wire.content.decode())
        return httpx.Response(200, text=_sse("anthropic", _ANSWERED["anthropic"]))

    try:
        store = db.store
        await store.consume_input(SESSION, db.stored_input(SESSION), user("input \ud83d"))
        stream = StreamAssembler(origin=ORIGIN, protocol="anthropic")
        stream.tool_start(0, name="read", call_id="call")
        stream.tool_arguments(0, r'{"path":"value \ud83d"}')
        await store.append_response(SESSION, stream.finalize("tool_use"), final=False)
        await store.append_tool_result(SESSION, ToolResultMessage("call", "read", (text("tool \ud83d"),)), details={})
        before = [row.message for row in await store.load(SESSION)]
        assert before[0] == user("input \ud83d") and before[1].tool_calls[0].arguments["path"] == "value \ud83d"
        assert before[2].content[0].text == "tool \ud83d"
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            agent = make_agent(create_adapter("anthropic", client=client), store=store, session_id=SESSION)
            events = await collect(agent, row_id=db.stored_input(SESSION), value="next")
        assert events[-1].reason == "completed" and len(bodies) == 1
        assert all(value in bodies[0] for value in ("input �", "value �", "tool �", "next"))
        assert [row.message for row in await store.load(SESSION)][:3] == before
    finally:
        db.close()
