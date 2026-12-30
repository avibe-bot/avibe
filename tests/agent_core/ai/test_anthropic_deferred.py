"""Anthropic mixed parallel groups: append-only deferred completion (hosted-tools §4.3)."""

from dataclasses import replace
from itertools import product
import json

import httpx
import pytest

from core.agent_core.agent.loop import Agent
from core.agent_core.ai._common import PIN_MODEL_HEADER, PIN_SOURCE_HEADER, portable_endpoint
from core.agent_core.ai.hosted import anthropic_hosted_block
from core.agent_core.ai.provider import Done
from core.agent_core.messages import (
    AssistantMessage, HostedSummary, HostedToolBlock, TextBlock, ToolCallBlock,
    ToolResultMessage, UserMessage, message_from_dict, message_to_dict,
)
from core.handlers.model_hub.hosted_admission import hosted_content
from vibe.backend_model_catalog import hosted_tool_spec
from tests.agent_core.ai import test_hosted_replay as replay
from tests.agent_core.ai._wire import build_wire_request
from tests.agent_core.ai.test_search_history_recovery import PREFILL
from tests.agent_core.fakes import FakeJobHost, FakeTool, InMemoryTranscriptStore, input_row
from tests.agent_core.ai.test_hosted_pause_turn import (
    MODEL, SOURCE, RESULT, _request, _response, _served, _stream, _text,
)

USE = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "avibe release"}}
CLIENT = {"type": "tool_use", "id": "toolu_client", "name": "read", "input": {"path": "a"}}
OTHER = "src_other000001"
SHAPES = ["SC", "CS", "SSC", "FSSCC"]


def _blocks(shape):
    blocks = []
    for index, kind in enumerate(shape):
        if kind == "C":
            blocks.append({**CLIENT, "id": f"toolu_{index}"})
        else:
            use = {**USE, "id": f"srvtoolu_{index}"}
            blocks.append(use)
            if kind == "F":
                blocks.append({**RESULT, "tool_use_id": use["id"]})
    return blocks


def _sse(blocks, *, stop="tool_use", searches=0):
    return _response(*[[{"type": "content_block_start", "content_block": block}] for block in blocks],
                     stop_reason=stop, input_tokens=100, output_tokens=10, searches=searches)


async def _paused(shape="SC"):
    request = _request()
    _, events = await _stream(lambda _: httpx.Response(200, headers=_served(), text=_sse(_blocks(shape))), request)
    assert isinstance(events[-1], Done)
    message = events[-1].message
    results = tuple(ToolResultMessage(call.id, call.name, (TextBlock("contents"),)) for call in message.tool_calls)
    return replace(request, messages=(*request.messages, message, *results)), message


def _exchange(shape, step, pending):
    results = [{**RESULT, "tool_use_id": ident} for ident in pending]
    fresh = [{**item, "id": f"{item['id']}_{step}"} for item in _blocks(shape)]
    return _sse(results + fresh, searches=len(results)), [b["id"] for b in fresh if b["type"] == "server_tool_use"]


async def _append(request, body, row):
    _, events = await _stream(lambda _: httpx.Response(200, headers=_served(), text=body), request)
    assert isinstance(events[-1], Done)
    message = replace(events[-1].message, transcript_row_id=row, hosted_render_epoch=2)
    results = tuple(ToolResultMessage(c.id, c.name, (TextBlock("saved"),)) for c in message.tool_calls)
    return replace(request, messages=(*request.messages, message, *results)), message


@pytest.mark.parametrize("supported", [False, True])
@pytest.mark.parametrize("shapes", [p for n in (2, 3) for p in product(("C", "CS", "SC", "SCS"), repeat=n)])
async def test_portable_search_chains_keep_completed_pairs_and_bind_only_the_unfinished_group(shapes, supported):
    request = _request()
    route = replace(request.endpoint.hosted_tools["web_search"], replay=supported)
    request = replace(request, endpoint=replace(request.endpoint, hosted_tools={"web_search": route}))
    pending = []
    for i, shape in enumerate(shapes):
        body, pending = _exchange(shape, i, pending)
        request, last = await _append(request, body, f"row-{i}")
    portable = replace(request, endpoint=portable_endpoint(request.endpoint))
    messages = (await build_wire_request(portable, gateway=True)).body["messages"]
    assert len(messages) == 2 * len(shapes) + 1
    for i, shape in enumerate(shapes):
        calls, results = [m["content"] for m in messages[2 * i + 1:2 * i + 3]]
        expected = "C" if i == len(shapes) - 1 else shape
        assert [b.get("name") for b in calls] == ["read" if s == "C" else "web_search" for s in expected]
        assert sorted(b["id"] for b in calls) == sorted(b["tool_use_id"] for b in results)
        assert json.dumps(results).count("https://avibe.bot/r") == expected.count("S")
    # Bind the actual request, not its predecessor's version or the provider's call ids.
    for i in range(2):
        signed = {"type": "thinking", "thinking": "plan", "signature": f"sig-{i}"}
        body = _sse([signed, {**CLIENT, "id": f"another-{i}"}])
        portable, successor = await _append(portable, body, f"next-{i}")
        assert successor.hosted_render_omitted == ((last.transcript_row_id,) if pending and i == 0 else ())
        later = (await build_wire_request(portable, gateway=True)).body["messages"]
        assert json.dumps(later[:len(messages)]) == json.dumps(messages)
        messages = later
    if pending:
        # Independent, already-closed exchanges may regain native replay. Only the connected chain
        # must remain portable through its last omitted search.
        start = 1 + 2 * max((i + 1 for i, shape in enumerate(shapes) if shape == "C"), default=0)
        for source in (SOURCE, OTHER):
            ep = replace(request.endpoint, source_id=source, hosted_tools={"web_search": replace(route, replay=True)})
            again = await build_wire_request(replace(portable, endpoint=ep), gateway=True)
            assert again.body["messages"][start:] == messages[start:]


async def test_failed_portable_send_cannot_bind_a_search_or_change_a_previously_signed_prefix():
    request, _ = await _append(_request(), _sse(_blocks("CS")), "pending")
    portable = replace(request, endpoint=portable_endpoint(request.endpoint))
    sent, events = await _stream(lambda _: httpx.Response(400, json=replay._anthropic_refusal(PREFILL, via_gateway=True)), portable)
    assert not isinstance(events[-1], Done) and events[-1].partial is None
    # No successor was committed. Recompiling can retry natively or safely send the same portable request.
    native = await build_wire_request(request, gateway=True)
    assert native.body["messages"][1]["content"] == _blocks("CS")
    rebuilt = await build_wire_request(portable, gateway=True)
    assert rebuilt.body["messages"] == json.loads(sent[0].content)["messages"]
    assert rebuilt.body["messages"][1]["content"] == _blocks("C")
    # This partial is skipped on the wire but belongs to another Source, not to the native exchange.
    partial = replace(request.messages[1], content=(TextBlock("partial"),), stop_reason="error",
                      source_identity="elsewhere", transcript_row_id="cut", hosted_summary=None)
    resumed = replace(portable, messages=(*portable.messages, partial))
    signed = _sse([{"type": "thinking", "thinking": "plan", "signature": "old"}, {**CLIENT, "id": "next"}])
    resumed, bound = await _append(resumed, signed, "success")
    assert bound.hosted_render_omitted == ("pending",)
    assert (await build_wire_request(resumed, gateway=True)).body["messages"][:3] == rebuilt.body["messages"]
    # An existing epoch-2 signed answer without the exact predecessor's id still binds the old rendering.
    history, successor = await _append(request, signed, "old")
    assert not successor.hosted_render_omitted
    old = await build_wire_request(replace(history, endpoint=portable.endpoint), gateway=True)
    assert old.body["messages"][1]["content"][-1]["text"].endswith("(no result)")


async def test_portable_mixed_group_does_not_discard_results_errors_or_assistant_text():
    blocks = _blocks("CFFS")
    blocks[4]["content"] = {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}
    request, _ = await _append(_request(), _sse([*blocks, {"type": "text", "text": "checking"}]), "mixed")
    wire = await build_wire_request(replace(request, endpoint=portable_endpoint(request.endpoint)), gateway=True)
    call, result, error, own = wire.body["messages"][1]["content"]
    assert call == blocks[0] and "https://avibe.bot/r" in result["text"]
    assert "max_uses_exceeded" in error["text"] and own["text"] == "checking"


def _tools_bytes(wire):
    # Slice the HTTP body itself: serializing the parsed tools could hide byte changes.
    tools = wire.content.decode().split('"tools":', 1)[1].lstrip()
    _, end = json.JSONDecoder().raw_decode(tools)
    return tools[:end].encode()


@pytest.mark.parametrize("case", ["completed", "pending", "refused", "cut"])
async def test_chained_search_keeps_tools_until_real_handback_without_repeating_client_calls(case):
    """MH-HOSTED-VIBEY-006: native execution without permission to replay old searches."""
    first, pending = _exchange("SSC", 1, [])
    second, remaining = _exchange("C" if case == "completed" else "CS", 2, pending)
    refused = case in {"refused", "cut"}
    store = InMemoryTranscriptStore()
    read, search, sent = FakeTool("read"), replay._hosted_tool("web_search"), []

    def gateway(wire):
        sent.append(wire)
        number, body = len(sent), json.loads(wire.content)
        if number <= 2:
            return httpx.Response(200, headers=_served(), text=first if number == 1 else second)
        if case == "refused" and number == 3:
            return httpx.Response(409, json=replay._hosted_unsupported())
        if hosted_content(body, "anthropic", pinned=PIN_SOURCE_HEADER in wire.headers).replays or (case == "cut" and number == 3):
            return httpx.Response(409, json=replay._PIN_UNAVAILABLE)
        assistant, user = body["messages"][-2:]
        if assistant["content"][-1]["type"] == "text" and all(b["type"] == "tool_result" for b in user["content"]):
            return httpx.Response(400, json=replay._anthropic_refusal(PREFILL, via_gateway=True))
        if case == "cut" and number == 4:
            stream = _response(_text("partial"), stop_reason="end_turn", input_tokens=7, output_tokens=2)
            return httpx.Response(200, headers=_served(source=OTHER), text=stream.rsplit("data: ", 2)[0])
        if case == "refused" and number == 4:
            call = {**CLIENT, "id": "toolu_search", "name": "web_search", "input": {"query": "next"}}
            return httpx.Response(200, headers=_served(), text=_sse([call]))
        results = [{**RESULT, "tool_use_id": ident} for ident in remaining] if not refused else []
        if case == "completed":
            results = _blocks("F")  # A new native search after the deferred group completed.
        done = _sse([*results, {"type": "text", "text": "done"}], stop="end_turn", searches=int(bool(results)))
        return httpx.Response(200, headers=_served(), text=done)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        endpoint = replay._endpoint("anthropic", replay=False)
        spec = hosted_tool_spec("anthropic", "anthropic", MODEL, "web_search")
        native = replace(endpoint.hosted_tools["web_search"], declaration=spec.declaration)
        router = replay._Hops(client, (replace(endpoint, hosted_tools={"web_search": native}),))
        agent = Agent(
            session_id="session", models=router, tools=(search, read),
            hooks=(), store=store, jobs=FakeJobHost(), cwd="/test-owned",
        )
        row = input_row("input", "search")
        events = [event async for event in agent.run(row, turn_id="turn")]
        if case == "cut":
            assert events[-1].reason == "error"
            events = [event async for event in agent.resume(row, turn_id="turn")]
    assert events[-1].reason == "completed" and len(read.calls) == 2
    tools = _tools_bytes(sent[0])
    assert json.loads(tools)[0]["type"] == "web_search_20250305"
    assert all(PIN_SOURCE_HEADER in wire.headers for wire in sent[:3])
    if refused:
        assert PIN_SOURCE_HEADER not in sent[3].headers and "input_schema" in json.loads(_tools_bytes(sent[3]))[0]
        assert [args for args, _ in search.calls] == ([{"query": "next"}] if case == "refused" else [])
        assert len(sent) == 5
    else:
        assert [_tools_bytes(wire) for wire in sent] == [tools] * 3
        assert not search.calls
        final = store.rows["session"][-1].message
        assert [b.id for b in final.content if isinstance(b, HostedToolBlock)] == (remaining or ["srvtoolu_0"])
        blocks = json.loads(sent[2].content)["messages"][-2]["content"]
        assert [b["tool_use_id"] for b in blocks if b["type"] == "web_search_tool_result"] == pending
        assert [b["id"] for b in blocks if b["type"] == "server_tool_use"] == remaining


@pytest.mark.parametrize("shape", SHAPES)
async def test_mixed_pause_preserves_exact_assistant_and_result_only_user_group(shape):
    request, message = await _paused(shape)
    first = await build_wire_request(_request(), gateway=True)
    wire = await build_wire_request(request, gateway=True)
    assert wire.headers[PIN_SOURCE_HEADER] == SOURCE
    assert wire.headers[PIN_MODEL_HEADER] == MODEL
    assert wire.body["tools"] == first.body["tools"]
    assert wire.body["messages"][1] == {"role": "assistant", "content": _blocks(shape)}
    users = wire.body["messages"][2:]
    assert len(users) == 1
    assert users[0]["role"] == "user"
    assert [item["tool_use_id"] for item in users[0]["content"]] == [call.id for call in message.tool_calls]
    assert {item["type"] for item in users[0]["content"]} == {"tool_result"}
    assert "interrupted" not in json.dumps(wire.body)


@pytest.mark.parametrize("shape", SHAPES)
async def test_orphan_result_finishes_prior_call_without_repeating_use_and_keeps_usage_here(shape):
    request, paused = await _paused(shape)
    pending = [b for b in paused.content if isinstance(b, HostedToolBlock) and b.record.status == "pending"]
    result_items = [{**RESULT, "tool_use_id": b.id} for b in pending]
    _, events = await _stream(lambda _: httpx.Response(200, headers=_served(),
        text=_sse(result_items + [{"type": "text", "text": "found"}], stop="end_turn", searches=len(pending))), request)
    assert isinstance(events[-1], Done)
    completed = events[-1].message
    calls = [b for b in completed.content if isinstance(b, HostedToolBlock)]
    assert [b.id for b in calls] == [b.id for b in pending]
    for before, after, item in zip(pending, calls, result_items):
        assert after.action == before.action and after.record.status == "completed"
        assert after.native.payload == (item,)
        assert [source.url for source in after.record.sources] == ["https://avibe.bot/r"]
    assert not paused.hosted_summary.counts
    assert completed.hosted_summary.counts == {"web_search_requests": len(pending)}
    assert message_from_dict(message_to_dict(completed)) == completed


async def test_a_result_from_another_source_cannot_complete_the_previous_sources_call():
    request, _ = await _paused()
    request = replace(request, endpoint=replace(request.endpoint, source_id=OTHER))
    result = {**RESULT, "tool_use_id": "srvtoolu_0"}
    sent, events = await _stream(lambda _: httpx.Response(200, headers=_served(source=OTHER),
        text=_sse([result, {"type": "text", "text": "other"}], stop="end_turn", searches=1)), request)
    assert not any(isinstance(b, HostedToolBlock) for b in events[-1].message.content)
    assert "server_tool_use" not in json.dumps(json.loads(sent[0].content)["messages"])


@pytest.mark.parametrize("reported,served", [(0, True), (1, True), (0, False)])
async def test_deferred_completion_never_invents_a_charge_from_a_result_block(reported, served):
    request, _ = await _paused()
    result = {**RESULT, "tool_use_id": "srvtoolu_0"}
    _, events = await _stream(lambda _: httpx.Response(200, headers=_served(reported=served),
        text=_sse([result, {"type": "text", "text": "done"}], stop="end_turn", searches=reported)), request)
    message = events[-1].message
    if not served:
        assert message.content == (TextBlock("done"),) and message.hosted_summary is None
        assert message.hosted_call_unretained  # C-9: the result alone disqualifies its usage as an anchor.
    else:
        assert message.hosted_summary.counts == ({"web_search_requests": 1} if reported else {})
        assert message.hosted_summary.cost is None


async def test_deferred_result_then_pause_turn_keeps_the_native_exchange_without_replay_evidence():
    request, _ = await _paused()
    result = {**RESULT, "tool_use_id": "srvtoolu_0"}
    def answer(number):
        blocks = [result] if number == 1 else [{"type": "text", "text": "done"}]
        return httpx.Response(200, headers=_served(), text=_sse(blocks,
            stop="pause_turn" if number == 1 else "end_turn", searches=1 if number == 1 else 0))
    sent, events = await _stream(answer, request)
    assert len(sent) == 2 and isinstance(events[-1], Done)
    history = json.loads(sent[1].content)["messages"]
    assert history[1] == {"role": "assistant", "content": _blocks("SC")}
    assert history[3] == {"role": "assistant", "content": [result]}
    calls = [b for b in events[-1].message.content if isinstance(b, HostedToolBlock)]
    assert len(calls) == 1 and calls[0].native.payload == (result,)
    assert events[-1].message.hosted_summary.counts == {"web_search_requests": 1}


async def test_a_steer_waits_until_the_deferred_result_and_never_enters_the_tool_result_user_message():
    from core.agent_core.agent.loop import Agent
    from core.agent_core.tools.base import ToolResult
    from tests.agent_core.ai.test_hosted_replay import _Hops, _hosted_tool
    from tests.agent_core.fakes import FakeTool, FakeJobHost, InMemoryTranscriptStore, input_row

    sent = []
    def gateway(wire):
        sent.append(json.loads(wire.content))
        if len(sent) == 1:
            blocks, stop = _blocks("SC"), "tool_use"
        elif len(sent) == 2:
            blocks, stop = [{**RESULT, "tool_use_id": "srvtoolu_0"}, {"type": "text", "text": "found"}], "end_turn"
        else:
            blocks, stop = [{"type": "text", "text": "steer answered"}], "end_turn"
        return httpx.Response(200, headers=_served(), text=_sse(blocks, stop=stop, searches=1 if len(sent) == 2 else 0))

    async def read(arguments, ctx):
        assert await agent.steer(input_row("steer", "extra user input"))
        return ToolResult((TextBlock("contents"),))

    store = InMemoryTranscriptStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        agent = Agent(session_id="session", models=_Hops(client, (_request().endpoint,)),
                      tools=(_hosted_tool("web_search"), FakeTool("read", execute=read)), hooks=(),
                      store=store, jobs=FakeJobHost(), cwd="/test-owned")
        events = [e async for e in agent.run(input_row("input", "search"), turn_id="turn")]
    assert events[-1].reason == "completed" and len(sent) == 3
    assert {b["type"] for b in sent[1]["messages"][-1]["content"]} == {"tool_result"}
    assert sent[1]["tools"] == sent[0]["tools"]
    assert "extra user input" not in json.dumps(sent[1])
    assert "extra user input" in json.dumps(sent[2])


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("native_history", [True, False])
async def test_partial_deferred_failure_retries_the_open_exchange_and_pairs_only_the_valid_result(failures, native_history):
    """A failed result fragment is not a new provider turn or evidence that its group ended.

    Unlike a clean continuation, this cut previously forced every unfinished call
    portable and prevented the next parser from recognizing any deferred result.
    """
    from core.agent_core.ai.provider import ProviderError

    request, original = await _paused("SSC")
    result = {**RESULT, "tool_use_id": "srvtoolu_0"}
    original_client_id = next(call.id for call in original.tool_calls if call.name == "read")
    failed_client_block = {**CLIENT, "id": original_client_id}
    partial_wire = _sse([result, failed_client_block], stop=None, searches=1).removesuffix('data: {"type": "message_stop"}\n\n')
    _, failed = await _stream(lambda _: httpx.Response(200, headers=_served(), text=partial_wire), request)
    failure = failed[-1]
    assert isinstance(failure, ProviderError) and failure.continuable
    partial = replace(
        failure.partial,
        content=(*failure.partial.content, ToolCallBlock(original_client_id, "read", {"path": "a"})),
    )
    assert partial.stop_reason == "error"
    assert partial.hosted_summary.counts == {"web_search_requests": 1}
    first = await build_wire_request(request, gateway=True)
    retry_messages = list(request.messages)
    for _ in range(failures):
        retry_messages.extend((partial, ToolResultMessage(original_client_id, "read", (TextBlock("contents"),))))
    retry = replace(request, messages=tuple(retry_messages))
    resent = await build_wire_request(retry, gateway=True)
    assert resent.body["messages"] == first.body["messages"]
    assert resent.body["tools"] == first.body["tools"]
    assert resent.headers[PIN_SOURCE_HEADER] == SOURCE and resent.headers[PIN_MODEL_HEADER] == MODEL

    results = [{**RESULT, "tool_use_id": f"srvtoolu_{index}"} for index in (0, 1)]
    _, events = await _stream(lambda _: httpx.Response(200, headers=_served(),
        text=_sse([*results, {"type": "text", "text": "found both"}], stop="end_turn", searches=2)), retry)
    assert isinstance(events[-1], Done)
    completed = events[-1].message
    assert [b.id for b in completed.content if isinstance(b, HostedToolBlock)] == ["srvtoolu_0", "srvtoolu_1"]
    assert completed.hosted_summary.counts == {"web_search_requests": 2}
    assert not original.hosted_summary.counts
    assert partial.hosted_summary.counts == {"web_search_requests": 1}
    endpoint = replace(request.endpoint, hosted_tools={
        "web_search": replace(request.endpoint.hosted_tools["web_search"], replay=native_history),
    })
    history = await build_wire_request(replace(retry, endpoint=endpoint,
        messages=(*retry.messages, completed, UserMessage((TextBlock("next"),)))), gateway=True)
    body = history.body["messages"]
    assert "interrupted" not in json.dumps(body)
    blocks = [b for m in body if isinstance(m["content"], list) for b in m["content"]]
    if native_history:
        assert [b for b in blocks if b["type"] == "web_search_tool_result"] == results
        assert sum(b["type"] == "server_tool_use" for b in blocks) == 2
    else:
        assert sum(b["type"] == "tool_use" and b["name"] == "web_search" for b in blocks) == 2
        assert sum(b["type"] == "tool_result" for b in blocks) == 3


async def test_failed_attempt_does_not_suppress_a_reused_client_id_after_a_valid_response():
    from core.agent_core.hosted_continuations import effective_deferred_history

    request, paused = await _paused("SC")
    client_id = next(call.id for call in paused.tool_calls if call.name == "read")
    failed = replace(
        _completion(paused),
        content=(*_completion(paused).content, ToolCallBlock(client_id, "read", {"path": "a"})),
        stop_reason="error",
    )
    completed = replace(
        _completion(paused),
        content=(*_completion(paused).content, ToolCallBlock(client_id, "read", {"path": "a"})),
        stop_reason="tool_use",
    )
    failed_result = ToolResultMessage(client_id, "read", (TextBlock("failed"),))
    completed_result = ToolResultMessage(client_id, "read", (TextBlock("new-call-result"),))
    history = (*request.messages, failed, failed_result, completed, completed_result, UserMessage((TextBlock("next"),)))
    effective = effective_deferred_history(history)
    assert failed not in [message for _, message in effective]
    assert failed_result not in [message for _, message in effective]
    endpoint = replace(request.endpoint, hosted_tools={
        "web_search": replace(request.endpoint.hosted_tools["web_search"], replay=True),
    })
    wire = await build_wire_request(replace(request, endpoint=endpoint, messages=history), gateway=True)
    body = json.dumps(wire.body)
    assert "new-call-result" in body and "interrupted" not in body


@pytest.mark.parametrize("boundary", ["user", "aborted", "origin", "identity", "ordinary_tools"])
async def test_failed_deferred_attempt_does_not_cross_a_closed_or_different_exchange(boundary):
    from core.agent_core.ai.transform import in_flight_position

    request, paused = await _paused("SSC")
    partial = replace(_completion(paused), stop_reason="error")
    if boundary == "aborted":
        partial = replace(partial, stop_reason="aborted")
    elif boundary == "origin":
        partial = replace(partial, origin=replace(partial.origin, model="another-model"))
    elif boundary == "identity":
        partial = replace(partial, source_identity="sha256:another-account")
    elif boundary == "ordinary_tools":
        paused = replace(paused, content=paused.tool_calls, hosted_summary=None)
    history = (request.messages[0], paused, *request.messages[2:], partial)
    if boundary == "user":
        history = (*history, UserMessage((TextBlock("next"),)))
    assert in_flight_position(history) is None
    wire = await build_wire_request(replace(request, messages=history), gateway=True)
    assert "server_tool_use" not in json.dumps(wire.body["messages"])
    assert "web_search_tool_result" not in json.dumps(wire.body["messages"])
    assert PIN_MODEL_HEADER not in wire.headers


def _completion(paused):
    blocks = []
    for call in paused.content:
        if not isinstance(call, HostedToolBlock) or call.record.status != "pending":
            continue
        result = {**RESULT, "tool_use_id": call.id}
        completed = anthropic_hosted_block(call.native.payload[0], result, source_id=SOURCE)
        blocks.append(replace(completed, native=replace(completed.native, payload=(result,))))
    return AssistantMessage((*blocks, TextBlock("found")), paused.origin, "stop", hosted_summary=HostedSummary())


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("shape", SHAPES)
async def test_later_replay_pairs_once_but_preserves_native_response_boundaries(native, shape):
    request, paused = await _paused(shape)
    completed = _completion(paused)
    endpoint = replace(request.endpoint, hosted_tools={
        "web_search": replace(request.endpoint.hosted_tools["web_search"], replay=native),
    })
    request = replace(request, endpoint=endpoint, messages=(*request.messages, completed, UserMessage((TextBlock("next"),))))
    wire = await build_wire_request(request, gateway=True)
    history = wire.body["messages"]
    assert "interrupted" not in json.dumps(history)
    if native:
        assert history[1] == {"role": "assistant", "content": _blocks(shape)}
        assert history[3]["content"][0] == completed.content[0].native.payload[0]
        assert sum(b.get("type") == "server_tool_use" for m in history if isinstance(m["content"], list) for b in m["content"]) == len(shape) - shape.count("C")
    else:
        assert {b["type"] for b in history[1]["content"]} == {"tool_use"}
        assert [b["name"] for b in history[1]["content"]] == ["read" if kind == "C" else "web_search" for kind in shape]
        results = history[2]["content"]
        assert len(results) == len(shape) and all(b["type"] == "tool_result" for b in results)
        assert "https://avibe.bot/r" in json.dumps(results)
        assert history[3] == {"role": "assistant", "content": [{"type": "text", "text": "found"}]}


async def test_each_responses_cost_stays_on_a_card_that_ran_and_is_never_counted_again():
    from core.agent_core.messages import HostedCost
    from core.hosted_activity import native_activities
    request, paused = await _paused("FSC")
    paused = replace(paused, hosted_summary=HostedSummary(cost=HostedCost("list", usd=0.01)))
    completed = replace(_completion(paused), hosted_summary=HostedSummary(cost=HostedCost("list", usd=0.01)))
    first, second = native_activities(paused), native_activities(completed)
    assert len(first) == len(second) == 1
    assert first[0].cost.usd == 0.01
    assert second[0].cost.usd == 0.01
    assert sum(card.cost.usd for card in (*first, *second) if card.cost) == 0.02
    assert first[0].cost_calls == second[0].cost_calls == 1


@pytest.mark.parametrize("cut", ["prior-summarized", "completion-aborted"])
async def test_a_missing_or_unreplayable_half_never_leaves_an_orphan_native_fragment(cut):
    request, paused = await _paused()
    completed = _completion(paused)
    endpoint = replace(request.endpoint, hosted_tools={
        "web_search": replace(request.endpoint.hosted_tools["web_search"], replay=True),
    })
    if cut == "prior-summarized":
        history = (_request().messages[0], completed)
    else:
        history = (*request.messages, replace(completed, stop_reason="aborted"))
    wire = await build_wire_request(replace(request, endpoint=endpoint, messages=history), gateway=True)
    body = json.dumps(wire.body["messages"])
    assert "server_tool_use" not in body and "web_search_tool_result" not in body
    assert "https://avibe.bot/r" in body and "interrupted" not in body
