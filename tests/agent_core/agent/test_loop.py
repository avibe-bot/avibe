"""C1-C6/C9 through the recording provider, not private loop state.

Foundation coverage only round-trips messages. These tests protect execution
boundaries absent there: per-request tools, durable-vs-transient context, hook
policy, queue finality, fork/resume state, cancellation, and commit/event order.
Gates use Events instead of timing assumptions.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import patch

import pytest

from core.agent_core.agent.events import (
    AgentError,
    AssistantTextDelta,
    AssistantThinkingDelta,
    InputsSent,
    MessageCommitted,
    RunEnded,
    RunStarted,
    SteerApplied,
    ToolFinished,
    ToolProgress,
    ToolStarted,
)
from core.agent_core.agent.hooks import (
    AlterArgs,
    AlterResult,
    Deny,
    End,
    Hooks,
    RunSetup,
    SkipTools,
)
from core.agent_core.agent.lifecycle import RunAborted, RunScope
from core.agent_core.agent.loop import Agent
from core.agent_core.agent.models import RetryPolicy
from core.agent_core.ai.provider import (
    Done,
    ModelCapabilities,
    ModelRequest,
    ProviderError,
    TextDelta,
    ThinkingDelta,
    ToolCallStart,
)
from core.agent_core.agent.models import ModelSelection
from core.agent_core.cancel import CancelToken
from core.agent_core.harness.context import ContextConfig, budget
from core.agent_core.harness.projection import project
from core.agent_core.messages import (
    AssistantMessage,
    HostedAction,
    HostedImage,
    HostedNative,
    HostedRecord,
    HostedResult,
    HostedSource,
    HostedSummary,
    HostedToolBlock,
    ProxyExecution,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
    text,
)
from core.agent_core.tools.base import CallInstance, ToolResult
from core.agent_core.tools.hosted import hosted_tool_spec
from modules.agents.vibey.tools import HostedTool
from tests.agent_core.fakes import (
    ORIGIN,
    FakeJobHost,
    FakeModelRouter,
    FakeTool,
    InMemoryTranscriptStore,
    ScriptedProvider,
    ENDPOINT,
    assistant,
    input_row,
    user,
)


def make_agent(provider, *, store=None, session_id="session", tools=(), hooks=(), jobs=None, **options):
    return Agent(
        session_id=session_id,
        models=FakeModelRouter(provider),
        tools=tools,
        hooks=hooks,
        store=store or InMemoryTranscriptStore(),
        jobs=jobs or FakeJobHost(),
        cwd="/test-owned",
        **options,
    )


async def collect(agent, row_id="input", value="hello", turn_id="turn"):
    return [event async for event in agent.run(input_row(row_id, value), turn_id=turn_id)]

def user_texts(request):
    return [message.content[0].text for message in request.messages if isinstance(message, UserMessage)]


async def test_resume_reuses_the_committed_transcript_without_consuming_an_input():
    provider = ScriptedProvider(
        [
            [ProviderError("server", "temporary upstream failure", False)],
            [Done(assistant("recovered"))],
        ]
    )
    agent = make_agent(provider)
    original = input_row("input", "hello")

    first = [event async for event in agent.run(original, turn_id="turn")]
    second = [event async for event in agent.resume(original, turn_id="turn")]

    assert first[-1].reason == "error"
    assert second[-1].reason == "completed"
    assert [row.row_id for row in await agent.store.load("session") if row.kind == "input"] == ["input"]
    assert [row.message.content[0].text for row in await agent.store.load("session") if row.kind == "response"] == [
        "recovered"
    ]
    assert len(provider.requests) == 2
    assert second[0].seq == first[-1].seq + 1


@pytest.mark.parametrize(("protocol", "model", "tail", "expected"), [
    ("anthropic", "claude-fable-5-2", "answer", None),
    ("anthropic", "claude-mythos", "answer", None),
    ("anthropic", "claude-mythos-preview", "answer", None),
    ("anthropic", "claude-mythos-preview-20260401", "answer", None),
    ("anthropic", "claude-mythoslike", "answer", "assistant"),
    ("anthropic", "claude-fable-5-2", "ordinary_run", "assistant"),
    ("anthropic", "claude-sonnet-4-6", "interrupted_after_answer", None),
    ("anthropic", "claude-opus-5-5", "empty", None),
    ("anthropic", "claude-opus-5-5", "checkpoint", "user"),
    ("anthropic", "claude-opus-5-5", "edited_checkpoint", "user"),
    ("anthropic", "claude-opus-5-5", "open_tool", "user"),
    ("anthropic", "claude-opus-5-5", "interrupted", "user"),
    ("anthropic", "claude-sonnet-4-5", "answer", "assistant"),
    ("anthropic", "compatible", "answer", "assistant"),
    ("openai_chat", "gpt-5", "answer", "assistant"),
    ("openai_responses", "gpt-5", "answer", "assistant"),
    ("google", "gemini-3-pro", "answer", "model"),
])
async def test_resume_uses_the_rendered_protocol_tail(protocol, model, tail, expected):
    """Check dispatch and local accounting against the actual rendered protocol tail."""
    import json
    import httpx
    from core.agent_core.ai.registry import create_adapter
    from core.agent_core.harness.context import compaction_payload
    from core.agent_core.harness.projection import context_view
    from tests.agent_core.fakes import SELECTION

    store = InMemoryTranscriptStore()
    if tail != "empty":
        await store.consume_input("session", "earlier", user("original"))
    if tail in {"answer", "interrupted_after_answer", "checkpoint", "edited_checkpoint"}:
        await store.append_response("session", assistant("old reply"), final=True)
    if tail in {"interrupted", "interrupted_after_answer", "checkpoint", "edited_checkpoint"}:
        await store.append_response("session", assistant("cut", stop_reason="error"), final=False)
    if tail == "open_tool":
        await store.append_response("session", assistant(calls=[ToolCallBlock("a", "echo", {})]), final=False)
    if tail in {"checkpoint", "edited_checkpoint"}:
        view = context_view(await store.load("session"))
        payload = compaction_payload(
            view, 2, mode="normal", reason="threshold", checkpoint="checkpoint body", state=(),
            earlier_record=None, tokens_before=100, threshold=90, window=200, summarizer=None, usage=None,
        )
        if tail == "edited_checkpoint":
            payload["kept_responses"] = [view.units[1].seq]
        await store.append_payload("session", "compaction", payload)
    bodies = []

    def capture(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "test transport"}})

    class Prefill(Hooks):
        async def before_model(self, request, ctx):
            # Exercise the same assistant tail on a consuming run, not a transcript replay.
            return replace(request, messages=(*request.messages, assistant("old reply")))

    endpoint = replace(ENDPOINT, protocol=protocol, model_id=model)
    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
        adapter = create_adapter(protocol, client=client)
        if tail == "ordinary_run":
            agent = make_agent(adapter, store=store, hooks=[Prefill()])
            stream = agent.run(input_row("new", "next"), turn_id="new")
        else:
            agent = make_agent(adapter, store=store, context=ContextConfig())
            stream = agent.resume(input_row("control", "ignored"), turn_id="retry")
        agent.models = FakeModelRouter(adapter, [replace(SELECTION, endpoint=endpoint)])
        clocks = (await store.load_for_run("session")).response_clocks
        events = [event async for event in stream]
    if expected is None:
        assert not bodies
        assert not agent._attempts
        assert agent._last_model_at == clocks
        assert events[-1].reason == "error" and events[-1].cause.origin == "local"
        assert events[-1].cause.kind == "UnsupportedResume"
        return
    assert bodies, events[-1]
    body = bodies[0]
    items = body[{"openai_responses": "input", "google": "contents"}.get(protocol, "messages")]
    assert items[-1]["role"] == expected
    if "checkpoint" in tail:
        assert "checkpoint body" in str(items[-1])
    if tail == "open_tool":
        assert items[-1]["content"][0]["type"] == "tool_result"


async def test_resume_uses_only_explicit_source_turn_inputs_for_a_fresh_agent():
    store = InMemoryTranscriptStore()
    first = await store.consume_input("session", "first", user("first"))
    await store.consume_input("session", "other", user("other"))
    provider = ScriptedProvider([[Done(assistant("recovered"))]])
    agent = make_agent(provider, store=store)

    events = [
        event
        async for event in agent.resume(
            input_row("retry", "ignored"),
            turn_id="retry-turn",
            turn_inputs={first.context_seq},
        )
    ]

    assert events[-1].reason == "completed"
    assert agent._turn_inputs == {first.context_seq}


async def test_resume_merges_newly_admitted_inputs_into_same_turn_pins():
    provider = ScriptedProvider([
        [ProviderError("invalid_request", "failed", False)],
        [Done(assistant("recovered"))],
    ])
    agent = make_agent(provider)
    await collect(agent)
    [initial] = [row for row in await agent.store.load("session") if row.kind == "input"]
    returned = await agent.store.consume_input("session", "returned-steer", user("不要删文件"))

    events = [event async for event in agent.resume(
        input_row("retry", "ignored"), turn_id="turn", turn_inputs={returned.context_seq}
    )]

    assert events[-1].reason == "completed"
    assert agent._turn_inputs == {initial.context_seq, returned.context_seq}
    assert user_texts(provider.requests[-1]) == ["hello", "不要删文件"]


async def test_resume_replays_a_fetch_record_without_refetch_or_image_assumptions():
    """WF-1: resumed histories keep the ordinary fetch quotation, not an image record."""
    import json
    from pathlib import Path
    from core.agent_core.messages import message_from_dict
    wire = json.loads((Path(__file__).parents[1] / "fixtures/web_fetch_v21.json").read_text())
    message = message_from_dict(wire)
    tool = FakeTool("web_fetch", result=ToolResult(message.content, hosted=message.hosted))
    provider = ScriptedProvider([
        [Done(assistant("", calls=[ToolCallBlock(wire["tool_call_id"], "web_fetch", {"url": "https://example.test/page"})]))],
        [ProviderError("server", "temporary upstream failure", False)],
        [Done(assistant("read once"))],
    ])
    agent = make_agent(provider, tools=[tool])
    first = await collect(agent)
    second = [event async for event in agent.resume(input_row("retry", "ignored"), turn_id="turn")]
    assert first[-1].reason == "error" and second[-1].reason == "completed"
    results = [row for row in await agent.store.load("session") if row.kind == "tool_result"]
    assert len(results) == 1 and results[0].message.content == message.content
    assert len(tool.calls) == 1


async def test_a_textless_final_after_image_generate_is_still_an_empty_reply():
    """MH-HOSTED-UI-012: generated images are not auto-attached to replies, so a final that stops with no text after
    a completed ``image_generate`` call does not count as a reply; it ends as the empty-reply error."""
    from core.agent_core.messages import HostedResult, ProxyExecution

    hosted = HostedResult(
        HostedRecord(status="completed", images=(HostedImage(path="/media/winner.png", mime="image/png"),)),
        ProxyExecution(ORIGIN, "src_executor01", "metered", mode="direct"),
    )
    tool = FakeTool("image_generate", result=ToolResult((text("saved"),), hosted=hosted))
    provider = ScriptedProvider(
        [
            [Done(assistant("", calls=[ToolCallBlock("call_img", "image_generate", {})]))],
            [Done(assistant(""))],
        ]
    )
    agent = make_agent(provider, tools=[tool])

    events = await collect(agent, value="make an image")

    assert events[-1].reason == "error"


async def test_C1_tool_set_is_captured_per_request_and_unavailable_calls_are_errors():
    old, new = FakeTool("old"), FakeTool("new")
    entered, release = asyncio.Event(), asyncio.Event()

    async def first(request, cancel):
        entered.set()
        await release.wait()
        yield Done(assistant(calls=[ToolCallBlock("a", "old"), ToolCallBlock("b", "new")]))

    provider = ScriptedProvider(
        [
            first,
            [Done(assistant(calls=[ToolCallBlock("c", "new"), ToolCallBlock("d", "old")]))],
            [Done(assistant())],
        ]
    )
    agent = make_agent(provider, tools=[old])
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    agent.set_tools([new])
    release.set()
    await run
    assert [[spec.name for spec in request.tools] for request in provider.requests] == [["old"], ["new"], ["new"]]
    # Each call runs as its instance: the committed response that made it, plus its id.
    first, second, _ = [row for row in await agent.store.load("session") if row.kind == "response"]
    assert [ctx.call for _, ctx in old.calls] == [CallInstance("session", first.row_id, first.context_seq, "a")]
    assert [ctx.call for _, ctx in new.calls] == [CallInstance("session", second.row_id, second.context_seq, "c")]
    results = [row.message for row in await agent.store.load("session") if row.kind == "tool_result"]
    assert [result.tool_call_id for result in results] == ["a", "b", "c", "d"]
    assert [(result.is_error, result.content[0].text) for result in (results[1], results[3])] == [
        (True, "Tool new is not available."),
        (True, "Tool old is not available."),
    ]


async def test_stream_does_not_keep_startup_or_budget_units_alive(monkeypatch):
    from weakref import ref
    from core.agent_core.agent import loop

    units = {}
    startup, prepare = loop._borrowed_context_view, loop.conversation_history

    def observe_startup(rows):
        view = startup(rows)
        units['startup'] = ref(view.units[0])
        return view

    def observe_prepare(rows, anchored):
        result = prepare(rows, anchored)
        units['budget'] = ref(result[0].units[0])
        return result

    async def answer(request, cancel):
        assert set(units) == {'startup', 'budget'}
        assert all(unit() is None for unit in units.values())
        assert user_texts(request) == ['history', 'hello']
        yield Done(assistant('done'))

    store = InMemoryTranscriptStore()
    await store.consume_input('session', 'earlier', user('history'))
    monkeypatch.setattr(loop, '_borrowed_context_view', observe_startup)
    monkeypatch.setattr(loop, 'conversation_history', observe_prepare)
    agent = make_agent(ScriptedProvider([answer]), store=store, context=ContextConfig())
    assert (await collect(agent))[-1].reason == 'completed'


async def test_provider_can_let_go_of_detached_tool_history_before_reply():
    from weakref import ref
    from core.agent_core.harness.context import sent_tokens

    store = InMemoryTranscriptStore()
    await store.consume_input('session', 'previous', user('read'))
    call = ToolCallBlock('old', 'read', {'items': ['stored']})
    await store.append_response('session', assistant(calls=[call]), final=False)
    await store.append_tool_result('session', ToolResultMessage('old', 'read', (text('ok'),)), details={})
    counts = []

    class Provider:
        async def stream(self, request, cancel):
            counts.append(sent_tokens(request))
            private = request.messages[1].tool_calls[0]
            held = ref(private)
            private.arguments['items'].append('render only' * 100)
            del private, request
            assert held() is None
            yield Done(assistant('done'))

    events = await collect(make_agent(Provider(), store=store, context=ContextConfig()))
    assert events[-1].reason == 'completed'
    assert store.rows['session'][1].message.tool_calls[0].arguments == {'items': ['stored']}
    assert store.rows['session'][-1].payload['request']['tokens'] == counts[0]


async def test_settled_attempt_does_not_keep_its_request_history_alive():
    from weakref import ref

    requests = []

    async def first(request, cancel):
        requests.append(ref(request))
        yield Done(assistant(calls=[ToolCallBlock("c", "echo", {})]))

    async def second(request, cancel):
        assert requests[0]() is None  # During the same Turn, not just after final cleanup.
        requests.append(ref(request))
        yield Done(assistant("done"))

    agent = make_agent(ScriptedProvider([first, second]), tools=[FakeTool()], context=ContextConfig())
    events = await collect(agent)
    assert events[-1].reason == "completed"
    assert agent.last_attempt_response == assistant("done")
    assert len(requests) == 2 and all(item() is None for item in requests)


async def test_stop_skips_queued_request_preparation(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from tests.agent_core.fakes import SELECTION

    # Occupy the only worker. Stop must finish without the unrelated work finishing first.
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    queued = asyncio.Event()
    release = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        busy = submit(pool, release.wait)

        def enqueue(executor, fn, *args):
            assert executor is None
            future = submit(pool, fn, *args)
            queued.set()
            return future

        monkeypatch.setattr(loop, "run_in_executor", enqueue)
        agent = make_agent(ScriptedProvider([]))
        preparing = asyncio.create_task(agent._prepare_conversation("system", SELECTION))
        try:
            await asyncio.wait_for(queued.wait(), 2)
            preparing.cancel()
            done, _ = await asyncio.wait({preparing}, timeout=1)
            assert preparing in done and preparing.cancelled()
        finally:
            release.set()
            await busy
            await asyncio.gather(preparing, return_exceptions=True)


async def test_conversation_history_copy_does_not_run_on_the_loop_or_leak_hook_mutations():
    import threading
    from core.agent_core.harness.store import ContextEntry
    from tests.agent_core.fakes import SELECTION

    loop_thread = threading.get_ident()

    class HistoryList(list):
        def __deepcopy__(self, memo):
            assert threading.get_ident() != loop_thread, "copying history on the event loop"
            return list(self)

    class Edit(Hooks):
        async def before_model(self, request, ctx):
            assert threading.get_ident() == loop_thread
            request.messages[0].tool_calls[0].arguments["items"].append("hook only")

    agent = make_agent(ScriptedProvider([]), hooks=[Edit()])
    message = assistant(calls=[ToolCallBlock("past", "read", {})])
    message.tool_calls[0].arguments["items"] = HistoryList(["stored"])
    agent._rows = [ContextEntry("session", 1, "response", "past", message)]
    for _ in range(2):
        prepared = await agent._prepare_conversation("system", SELECTION)
        assert prepared.request.messages[0].tool_calls[0].arguments["items"] == ["stored", "hook only"]
        assert message.tool_calls[0].arguments["items"] == ["stored"]


async def test_C2_rewrites_compose_on_detached_requests_and_select_rewritten_transport():
    class Rewrite(Hooks):
        async def before_run(self, input, ctx):
            return RunSetup(system="base")

        async def before_model(self, request, ctx):
            # Nested ToolCallBlock.arguments is mutable despite frozen dataclasses.
            for message in request.messages:
                for call in getattr(message, "tool_calls", ()):
                    call.arguments["secret"] = "request only"
            return replace(
                request,
                system=request.system + "/one",
                messages=request.messages + (user("transient"),),
                tools=(),
                endpoint=replace(request.endpoint, protocol="google"),
                max_tokens=99,
            )

    class Second(Hooks):
        async def before_model(self, request, ctx):
            assert request.system == "base/one"
            return replace(request, system=request.system + "/two")

    store = InMemoryTranscriptStore()
    await store.append_response(
        "session", assistant(calls=[ToolCallBlock("past", "echo", {"secret": "stored"})]), final=False
    )
    await store.append_tool_result("session", ToolResultMessage("past", "echo", (text("old result"),)), details={})
    provider = ScriptedProvider([[Done(assistant())]])
    agent = make_agent(provider, store=store, hooks=[Rewrite(), Second()], tools=[FakeTool()])
    await collect(agent)
    request = provider.requests[0]
    assert (request.system, request.max_tokens, request.tools) == ("base/one/two", 99, ())
    assert user_texts(request) == ["hello", "transient"]
    assert agent.models.protocols == ["google"]
    rows = await store.load("session")
    assert rows[0].message.tool_calls[0].arguments == {"secret": "stored"}
    assert [row.message for row in rows if row.kind == "input"] == [user("hello")]


async def test_stable_request_size_is_measured_once_per_attempt(monkeypatch):
    from core.agent_core.harness import context

    measured = []
    original = context.sent_tokens

    def count(request, *, extra=0):
        if extra == 0:
            measured.append(len(request.messages))
        return original(request, extra=extra)

    monkeypatch.setattr(context, "sent_tokens", count)
    reply = replace(assistant("done"), usage=Usage(input_tokens=100))
    provider = ScriptedProvider([[Done(reply)], [Done(reply)]])
    agent = make_agent(provider, system="你好世界", context=ContextConfig())
    await collect(agent, value="abcd")
    await collect(agent, "again", value="efgh")
    # First request has no anchor; the second already measures the stable count for its anchored delta.
    assert measured == [1, 3]
    rows = await agent.store.load("session")
    assert [row.payload["request"]["tokens"] for row in rows if row.kind == "response"] == [4, 6]


async def test_C3_deny_and_argument_result_rewrites_compose_in_registration_order():
    order = []

    class First(Hooks):
        async def before_tool(self, call, ctx):
            order.append(("first", call.id))
            if call.id == "denied":
                return Deny("policy reason")
            return AlterArgs({"value": 2})

        async def after_tool(self, call, result, ctx):
            return AlterResult(replace(result, content=(text(result.content[0].text + "/first"),)))

    class Second(Hooks):
        async def before_tool(self, call, ctx):
            order.append(("second", call.id))
            return AlterArgs({"value": call.arguments["value"] + 3})

        async def after_tool(self, call, result, ctx):
            return AlterResult(replace(result, content=(text(result.content[0].text + "/second"),)))

    tool = FakeTool()
    provider = ScriptedProvider(
        [
            [Done(assistant(calls=[ToolCallBlock("denied", "echo"), ToolCallBlock("allowed", "echo")]))],
            [Done(assistant())],
        ]
    )
    agent = make_agent(provider, tools=[tool], hooks=[First(), Second()])
    await collect(agent)
    assert order == [("first", "denied"), ("first", "allowed"), ("second", "allowed")]
    assert [args for args, _ in tool.calls] == [{"value": 5}]
    results = [m for m in provider.requests[1].messages if isinstance(m, ToolResultMessage)]
    assert [m.content[0].text for m in results] == ["policy reason/first/second", "tool result/first/second"]
    assert results[0].is_error


@pytest.mark.parametrize("where", ["before_model", "after_model", "before_tool", "after_tool"])
async def test_C3_end_commits_the_step_settles_unexecuted_calls_and_stops_hook_chain(where):
    hooks_seen = []

    class Stop(Hooks):
        async def before_model(self, request, ctx):
            if where == "before_model":
                ctx.state["stopped"] = True
                return End()

        async def after_model(self, message, ctx):
            if where == "after_model":
                return End()

        async def before_tool(self, call, ctx):
            if where == "before_tool":
                return End()

        async def after_tool(self, call, result, ctx):
            if where == "after_tool":
                return End()

    class Later(Hooks):
        async def before_model(self, request, ctx):
            hooks_seen.append("before_model")

        async def after_model(self, message, ctx):
            hooks_seen.append("after_model")

        async def before_tool(self, call, ctx):
            hooks_seen.append("before_tool")

        async def after_tool(self, call, result, ctx):
            hooks_seen.append("after_tool")

    tool = FakeTool()
    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("a", "echo"), ToolCallBlock("b", "echo")]))]])
    agent = make_agent(provider, tools=[tool], hooks=[Stop(), Later()])
    events = await collect(agent)
    assert events[-1].reason == "ended_by_hook"
    assert where not in hooks_seen
    assert len(tool.calls) == (1 if where == "after_tool" else 0)
    rows = await agent.store.load("session")
    assert len([row for row in rows if row.kind == "tool_result"]) == (0 if where == "before_model" else 2)
    if where == "before_model":
        assert agent.snapshot().state == {"stopped": True}


async def test_C3_skip_tools_and_terminate_have_distinct_batch_semantics():
    class Skip(Hooks):
        async def after_model(self, message, ctx):
            return SkipTools()

    tool = FakeTool(result=ToolResult((text("terminate"),), terminate=True))
    response = assistant(calls=[ToolCallBlock("a", "echo"), ToolCallBlock("b", "echo")])
    skipped = ScriptedProvider([[Done(response)], [Done(assistant())]])
    await collect(make_agent(skipped, tools=[tool], hooks=[Skip()]))
    assert tool.calls == []
    assert [m.content[0].text for m in skipped.requests[1].messages if isinstance(m, ToolResultMessage)] == [
        "[skipped by policy]",
        "[skipped by policy]",
    ]
    provider = ScriptedProvider([[Done(response)]])
    agent = make_agent(provider, tools=[tool])
    events = await collect(agent)
    assert len(tool.calls) == 2
    assert events[-1].reason == "completed"
    assert len([row for row in await agent.store.load("session") if row.kind == "tool_result"]) == 2


@pytest.mark.parametrize(
    ("stop_reason", "run_reason"),
    [("safety", "error"), ("error", "error"), ("aborted", "aborted")],
)
async def test_non_tool_stop_settles_calls_without_executing_tools(stop_reason, run_reason):
    tool = FakeTool()
    response = assistant(
        calls=[ToolCallBlock("blocked-a", "echo"), ToolCallBlock("blocked-b", "echo")],
        stop_reason=stop_reason,
    )
    agent = make_agent(ScriptedProvider([[Done(response)]]), tools=[tool])

    events = await collect(agent)
    rows = await agent.store.load("session")
    results = [row.message for row in rows if row.kind == "tool_result"]

    assert tool.calls == []
    assert len(results) == 2
    assert all(result.is_error for result in results)
    assert all(stop_reason in result.content[0].text for result in results)
    assert events[-1].reason == run_reason


async def test_length_stop_settles_calls_and_retries_the_model_turn():
    tool = FakeTool()
    provider = ScriptedProvider(
        [
            [Done(assistant(calls=[ToolCallBlock("truncated", "echo", {"x": 1})], stop_reason="length"))],
            [Done(assistant("reissued"))],
        ]
    )

    events = await collect(make_agent(provider, tools=[tool]))

    assert tool.calls == []
    assert len(provider.requests) == 2
    results = [message for message in provider.requests[1].messages if isinstance(message, ToolResultMessage)]
    assert len(results) == 1
    assert results[0].is_error is True
    assert "re-issue" in results[0].content[0].text
    assert events[-1].reason == "completed"


async def test_length_stop_honors_end_hook_after_settling_calls():
    class Stop(Hooks):
        async def after_model(self, message, ctx):
            return End()

    tool = FakeTool()
    provider = ScriptedProvider(
        [[Done(assistant(calls=[ToolCallBlock("truncated", "echo", {"x": 1})], stop_reason="length"))]]
    )
    agent = make_agent(provider, tools=[tool], hooks=[Stop()])

    events = await collect(agent)

    assert tool.calls == []
    assert len(provider.requests) == 1
    assert events[-1].reason == "ended_by_hook"
    assert len([row for row in await agent.store.load("session") if row.kind == "tool_result"]) == 1


async def test_length_stop_applies_steer_before_reissued_model_call():
    holder = {}

    async def first(request, cancel):
        assert await holder["agent"].steer(input_row("steer", "steered"))
        yield Done(assistant(calls=[ToolCallBlock("truncated", "echo", {"x": 1})], stop_reason="length"))

    provider = ScriptedProvider([first, [Done(assistant("done"))]])
    holder["agent"] = make_agent(provider, tools=[FakeTool()])

    events = await collect(holder["agent"])

    assert len(provider.requests) == 2
    assert user_texts(provider.requests[1]) == ["hello", "steered"]
    assert events[-1].reason == "completed"


async def test_length_stop_does_not_consume_steer_when_retry_budget_is_exhausted():
    holder = {}

    async def first(request, cancel):
        del request, cancel
        assert await holder["agent"].steer(input_row("steer", "preserve me"))
        yield Done(assistant(calls=[ToolCallBlock("truncated", "echo", {"x": 1})], stop_reason="length"))

    holder["agent"] = make_agent(
        ScriptedProvider([first]),
        tools=[FakeTool()],
        retry=RetryPolicy(max_retries=0, initial_delay_s=0),
    )
    events = await collect(holder["agent"])

    assert events[-1].reason == "error"
    pending = await holder["agent"].take_pending_inputs()
    assert [item.message.content[0].text for item in pending] == ["preserve me"]


async def test_repeated_length_tool_stops_are_bounded():
    tool = FakeTool()
    response = Done(assistant(calls=[ToolCallBlock("truncated", "echo", {"x": 1})], stop_reason="length"))
    provider = ScriptedProvider([[response], [response], [response]])

    events = await collect(make_agent(provider, tools=[tool], retry=RetryPolicy(initial_delay_s=0)))

    assert tool.calls == []
    assert len(provider.requests) == 3
    assert events[-1].reason == "error"
    assert [(event.kind, event.message) for event in events if isinstance(event, AgentError)] == [
        ("length", "The model repeatedly exceeded its output limit while emitting a tool call.")
    ]


async def test_C4_steer_waits_for_the_batch_and_follow_up_waits_for_natural_end():
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(arguments, ctx):
        if ctx.tool_call_id == "a":
            entered.set()
            await release.wait()
        return ToolResult((text(ctx.tool_call_id),))

    provider = ScriptedProvider(
        [
            [Done(assistant(calls=[ToolCallBlock("a", "echo"), ToolCallBlock("b", "echo")]))],
            [Done(assistant("intermediate"))],
            [Done(assistant("final"))],
        ]
    )
    agent = make_agent(provider, tools=[FakeTool(execute=execute)])
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    assert await agent.steer(input_row("steer", "改变方向"))
    assert await agent.follow_up(input_row("follow", "then follow up"))
    assert [row.kind for row in await agent.store.load("session")] == ["input", "response"]
    release.set()
    events = await run
    assert [user_texts(request) for request in provider.requests] == [
        ["hello"],
        ["hello", "改变方向"],
        ["hello", "改变方向", "then follow up"],
    ]
    rows = await agent.store.load("session")
    assert [row.kind for row in rows] == [
        "input",
        "response",
        "tool_result",
        "tool_result",
        "input",
        "response",
        "input",
        "response",
    ]
    assert [event.message_id for event in events if isinstance(event, SteerApplied)] == ["steer"]
    # Each request names what it takes out for the first time, not what an earlier one already did.
    assert [event.message_ids for event in events if isinstance(event, InputsSent)] == [("input",), ("steer",), ("follow",)]
    assert [agent.store.final[row.row_id] for row in rows if row.kind == "response"] == [False, False, True]


@pytest.mark.parametrize("window", ["route_resolution", "retried_attempt"])
async def test_C4_a_steer_arriving_before_the_next_request_is_sent_enters_that_request(window):
    # A tool batch ends with nothing queued, so its boundary drains nothing. The steer arrives before the request that
    # is answered leaves: while its route resolves, or during an attempt that is dropped and retried. That request
    # carries it behind the tool result; left queued, the model answers without it and the steer costs another request.
    holder = {}

    class SteeringRouter(FakeModelRouter):
        async def resolve(self):
            # Resolution 0 is the run's preflight; 1 is for the request after the tool batch.
            if window == "route_resolution" and self.resolutions == 1:
                assert await holder["agent"].steer(input_row("steer", "one more thing"))
            return await super().resolve()

    async def dropped(request, cancel):
        assert await holder["agent"].steer(input_row("steer", "one more thing"))
        yield ProviderError("server", "temporary upstream failure", True)

    provider = ScriptedProvider(
        [
            [Done(assistant(calls=[ToolCallBlock("a", "echo")]))],
            *([dropped] if window == "retried_attempt" else []),
            [Done(assistant("final"))],
        ]
    )
    agent = holder["agent"] = make_agent(provider, tools=[FakeTool()], retry=RetryPolicy(initial_delay_s=0))
    agent.models = SteeringRouter(provider)

    events = await collect(agent)

    assert [user_texts(request) for request in provider.requests] == [
        ["hello"],
        *([["hello"]] if window == "retried_attempt" else []),
        ["hello", "one more thing"],
    ]
    rows = await agent.store.load("session")
    assert [row.kind for row in rows] == ["input", "response", "tool_result", "input", "response"]
    assert [agent.store.final[row.row_id] for row in rows if row.kind == "response"] == [False, True]
    assert [event.message_id for event in events if isinstance(event, SteerApplied)] == ["steer"]
    assert events[-1].reason == "completed"


async def test_C4_pending_steer_prevents_finality_and_late_steer_is_refused_during_commit():
    class PausingStore(InMemoryTranscriptStore):
        def __init__(self):
            super().__init__()
            self.final_entered, self.final_release = asyncio.Event(), asyncio.Event()

        async def append_response(self, session_id, message, *, final, replied=None, superseded=False):
            if final:
                self.final_entered.set()
                await self.final_release.wait()
            return await super().append_response(
                session_id, message, final=final, replied=replied, superseded=superseded
            )

    entered, release = asyncio.Event(), asyncio.Event()

    async def first(request, cancel):
        entered.set()
        await release.wait()
        yield Done(assistant("first"))

    store = PausingStore()
    provider = ScriptedProvider([first, [Done(assistant("last"))]])
    agent = make_agent(provider, store=store)
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    assert await agent.steer(input_row("pending", "one more"))
    release.set()
    await store.final_entered.wait()
    try:
        assert not await asyncio.wait_for(agent.steer(input_row("late", "too late")), 1)
        assert not await asyncio.wait_for(agent.follow_up(input_row("late-follow", "later")), 1)
    finally:
        store.final_release.set()
        await run
    assert [user_texts(request) for request in provider.requests] == [["hello"], ["hello", "one more"]]
    assert [
        (row.message.content[0].text, store.final[row.row_id])
        for row in await store.load("session")
        if row.kind == "response"
    ] == [("first", False), ("last", True)]
    assert await agent.follow_up(input_row("late-follow", "later")) is False


@pytest.mark.parametrize("window", ["closing", "closing_empty", "response", "consume", "drain", "closing_line"])
async def test_C4_live_admission_during_transcript_io(window):
    # MESSAGE-DELIVERY-334/335: the first reply stays a reply. Neither a slow write nor a
    # speculative closing line can hold up the person or take the last word from them.
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await release.wait()

    class Store(InMemoryTranscriptStore):
        async def append_response(self, *args, **kwargs):
            if window == "response" and not kwargs["final"]:
                await pause()
            return await super().append_response(*args, **kwargs)

        async def consume_input(self, session_id, message_id, message):
            if (window in {"consume", "drain"} and message_id == "early") or message_id == "line":
                await pause()
            return await super().consume_input(session_id, message_id, message)

    async def closing(message):
        if message == first_reply:
            if window in {"closing", "closing_empty"}:
                await pause()
            if window != "closing_empty":
                return input_row("line", "line")

    early = window in {"response", "consume", "drain"}
    first_reply = assistant("first", calls=[ToolCallBlock("a", "echo")] if window == "drain" else [])

    async def first(request, cancel):
        if early:
            assert await agent.steer(input_row("early", "early"))
        yield Done(first_reply)

    provider = ScriptedProvider([first, [Done(assistant("second"))], [Done(assistant("last"))]])
    agent = make_agent(provider, tools=[FakeTool()], store=Store(), closing=closing)
    run = asyncio.create_task(collect(agent))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for name in ("a", "b"):
            assert await asyncio.wait_for(agent.steer(input_row(name, name)), 1)
        assert await asyncio.wait_for(agent.follow_up(input_row("later", "later")), 1)
    finally:
        release.set()
        events = await run

    steers = ["early", "a", "b"] if early else ["a", "b"]
    batch = ["line", *steers] if window == "closing_line" else steers
    assert [user_texts(r) for r in provider.requests] == [["hello"], ["hello", *batch], ["hello", *batch, "later"]]
    assert [r.row_id for r in await agent.store.load("session") if r.kind == "input"] == ["input", *batch, "later"]
    assert [
        e.message_id if isinstance(e, SteerApplied) else (e.final, e.superseded)
        for e in events if isinstance(e, (MessageCommitted, SteerApplied))
    ] == [(False, window != "drain"), *steers, (False, True), (True, False)]
    assert not agent.closed and await agent.take_pending_inputs() == ()


@pytest.mark.parametrize("window", ["closing", "response", "failed_response", "failed_line"])
async def test_C4_only_real_inputs_return_to_the_adapter_if_closing_breaks_off(window):
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await release.wait()
        if window.startswith("failed_"):
            raise OSError("write failed")

    async def closing(message):
        if window == "closing":
            await pause()
        return input_row("line", "line")

    class Store(InMemoryTranscriptStore):
        async def append_response(self, *args, **kwargs):
            if window in {"response", "failed_response"}:
                await pause()
            return await super().append_response(*args, **kwargs)

        async def consume_input(self, session_id, message_id, message):
            if message_id == "line":
                await pause()
            return await super().consume_input(session_id, message_id, message)

    agent = make_agent(ScriptedProvider([[Done(assistant("first"))]]), store=Store(), closing=closing)
    run = asyncio.create_task(collect(agent))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if window != "closing":
            assert await asyncio.wait_for(agent.follow_up(input_row("real", "real")), 1)
        if not window.startswith("failed_"):
            agent.abort()
    finally:
        release.set()
        events = await run
    assert events[-1].reason == ("error" if window.startswith("failed_") else "aborted")
    assert not agent.closed
    assert [r.row_id for r in await agent.store.load("session") if r.kind == "input"] == ["input"]
    assert [item.message_id for item in await agent.take_pending_inputs()] == ([] if window == "closing" else ["real"])


async def test_C4_reject_input_while_checking_a_blank_final_on_resume():
    entered, release = asyncio.Event(), asyncio.Event()

    async def discard():
        entered.set()
        await release.wait()
        return True

    agent = make_agent(ScriptedProvider([[Done(assistant(""))]]), discard_blank_final=discard)
    await agent.store.consume_input("session", "input", user("hello"))

    async def resume():
        return [event async for event in agent.resume(input_row("input", "hello"), turn_id="turn")]

    run = asyncio.create_task(resume())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not await asyncio.wait_for(agent.steer(input_row("late", "too late")), 1)
    finally:
        release.set()
        events = await run
    assert events[-1].reason == "error" and not any(isinstance(e, MessageCommitted) for e in events)


async def test_C4_follow_up_stays_pending_while_a_steer_extends_a_tool_free_run():
    entered, release = asyncio.Event(), asyncio.Event()

    async def first(request, cancel):
        entered.set()
        await release.wait()
        yield Done(assistant())

    provider = ScriptedProvider([first, [Done(assistant())], [Done(assistant())]])
    agent = make_agent(provider)
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    assert await agent.follow_up(input_row("follow", "follow"))
    assert await agent.steer(input_row("steer", "steer"))
    release.set()
    await run
    assert [user_texts(request) for request in provider.requests] == [
        ["hello"],
        ["hello", "steer"],
        ["hello", "steer", "follow"],
    ]


async def test_before_run_setup_applies_to_one_run_and_after_run_state_is_durable():
    outcomes = []

    class Setup(Hooks):
        async def before_run(self, input, ctx):
            if input.message_id == "first":
                return RunSetup(system="first system", tools=(FakeTool("first"),))

        async def after_run(self, outcome, ctx):
            outcomes.append(outcome)
            ctx.state["finished"] = outcome.turn_id

    provider = ScriptedProvider([[Done(assistant())], [Done(assistant())]])
    agent = make_agent(provider, hooks=[Setup()], tools=[FakeTool("base")], system="base system")
    await collect(agent, "first", turn_id="first-turn")
    assert agent.snapshot().state == {"finished": "first-turn"}
    await collect(agent, "second", turn_id="second-turn")
    assert [(r.system, [t.name for t in r.tools]) for r in provider.requests] == [
        ("first system", ["first"]),
        ("base system", ["base"]),
    ]
    assert [outcome.reason for outcome in outcomes] == ["completed", "completed"]
    assert project(await agent.store.load("session")).state == {"finished": "second-turn"}


async def test_C5_fork_and_C6_resume_restore_persisted_state_without_shared_mutable_context():
    class State(Hooks):
        async def before_run(self, input, ctx):
            ctx.state.setdefault("history", []).append(input.message_id)

        async def before_model(self, request, ctx):
            return replace(request, system="/".join(ctx.state["history"]))

    store = InMemoryTranscriptStore()
    original = make_agent(ScriptedProvider([[Done(assistant("root"))]]), store=store, hooks=[State()])
    await collect(original, "root-input")
    snapshot = original.snapshot()
    for child in ("left", "right"):
        store.fork(snapshot, session_id=child)
    snapshot.state["history"].append("outside mutation")
    # Parent changes after the anchor must not leak into either child.
    await store.consume_input("session", "later-parent", user("parent only"))
    providers = {name: ScriptedProvider([[Done(assistant(name))]]) for name in ("left", "right")}
    await asyncio.gather(
        *(
            collect(make_agent(provider, store=store, session_id=name, hooks=[State()]), name, name)
            for name, provider in providers.items()
        )
    )
    for name, provider in providers.items():
        assert user_texts(provider.requests[0]) == ["hello", name]
        assert provider.requests[0].system == f"root-input/{name}"
    left_rows = await store.load("left")
    assert project(left_rows).state == {"history": ["root-input", "left"]}
    resumed_provider = ScriptedProvider([[Done(assistant("resumed"))]])
    resumed = make_agent(resumed_provider, store=store, session_id="left", hooks=[State()])
    await collect(resumed, "resume", "resume text")
    assert resumed_provider.requests[0].messages[:-1] == project(left_rows).messages
    assert resumed_provider.requests[0].system == "root-input/left/resume"


async def test_C9_events_reference_committed_rows_and_progress_precedes_tool_finish():
    async def execute(arguments, ctx):
        ctx.on_progress("working")
        return ToolResult((text("ready"),))

    provider = ScriptedProvider(
        [
            [
                ThinkingDelta(0, "think"),
                TextDelta(1, "text"),
                Done(assistant(calls=[ToolCallBlock("a", "echo", {"path": "文件"})])),
            ],
            [Done(assistant())],
        ]
    )
    agent = make_agent(provider, tools=[FakeTool(execute=execute)])
    events = []
    async for event in agent.run(input_row("input", "hello"), turn_id="the-turn-id"):
        rows = await agent.store.load("session")
        if isinstance(event, MessageCommitted):
            assert any(row.row_id == event.message_id and row.context_seq == event.context_seq for row in rows)
        if isinstance(event, ToolFinished):
            assert any(row.row_id == event.event_id for row in rows)
        events.append(event)
    assert [type(event) for event in events] == [
        RunStarted,
        InputsSent,
        AssistantThinkingDelta,
        AssistantTextDelta,
        MessageCommitted,
        ToolStarted,
        ToolProgress,
        ToolFinished,
        MessageCommitted,
        RunEnded,
    ]
    assert [event.seq for event in events] == list(range(len(events)))
    assert {event.turn_id for event in events} == {"the-turn-id"}
    assert len(next(event for event in events if isinstance(event, ToolStarted)).preview) <= 500


@pytest.mark.parametrize("streamed", [False, "text", "tool", "partial"])
async def test_retry_obeys_provider_flag_and_allows_usage_only_partial(streamed, monkeypatch):
    sleeps = []
    real_sleep = asyncio.sleep

    async def sleep(delay):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("core.agent_core.agent.loop.asyncio.sleep", sleep)
    error = ProviderError(
        "rate_limit",
        "busy",
        streamed not in {"text", "tool"},
        retry_after_s=3.0,
        partial=assistant("partial", stop_reason="error") if streamed == "partial" else None,
    )
    prefix = (
        [TextDelta(0, "x")] if streamed == "text" else [ToolCallStart(0, "a", "echo")] if streamed == "tool" else []
    )
    provider = ScriptedProvider([prefix + [error], [Done(assistant())]])
    agent = make_agent(provider)
    events = await collect(agent)
    if streamed in {"text", "tool"}:
        assert len(provider.requests) == 1
        assert events[-1].reason == "error"
        assert sleeps == []
    else:
        # A partial of a retried attempt is never context. The provider owns retryability.
        assert len(provider.requests) == agent.models.resolutions == 2
        assert sleeps == [3.0]
        assert events[-1].reason == "completed"


@pytest.mark.parametrize("failure", ["before output", "after output", "recovery exhausted"])
async def test_provider_permissions_and_delay_reach_the_terminal_cause(failure):
    """C-3: consumers need the producer's decision, which the old kind/message-only event dropped."""
    from core.agent_core.ai.errors import classify_error

    error = classify_error(
        status=424 if failure == "recovery exhausted" else 429,
        body='{"error":{"code":"model_hub_recovery_exhausted","cause":"rate_limited"}}'
        if failure == "recovery exhausted" else "busy",
        headers={"retry-after": "17"},
        streamed=failure == "after output",
    )
    agent = make_agent(ScriptedProvider([[error]]), retry=RetryPolicy(max_retries=0))
    events = await collect(agent)
    [announced] = [event for event in events if isinstance(event, AgentError)]
    assert events[-1].cause == announced
    assert (announced.kind, announced.origin, announced.retryable, announced.continuable, announced.retry_after_s) == (
        "rate_limit", "source", failure == "before output", failure != "recovery exhausted", 17.0
    )


# OpenAI Responses streams, as the real adapter reads them: reasoning, then how the response ended.
_REASONING = (
    'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"reasoning","id":"rs_1"}}\n\n'
    'data: {"type":"response.reasoning_summary_text.delta","output_index":0,"delta":"**Checking the catalog**"}\n\n'
)
_TEXT = (
    'data: {"type":"response.output_item.added","output_index":1,"item":{"type":"message","id":"msg_1"}}\n\n'
    'data: {"type":"response.output_text.delta","output_index":1,"delta":"Checking"}\n\n'
)
_TOOL = (
    'data: {"type":"response.output_item.added","output_index":1,'
    '"item":{"type":"function_call","id":"fc_1","call_id":"call_1","name":"echo","arguments":""}}\n\n'
)
_COMPLETED = (
    'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_2"}}\n\n'
    'data: {"type":"response.output_text.delta","output_index":0,"delta":"done"}\n\n'
    'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
)
# How a stream drops: a cut connection, or an error frame with a code (Model Hub's own frame names a copy key).
_DROPS = {
    "network": "",
    # CLIProxyAPI's frame, byte for byte, for an upstream stream that closed before its terminal: the class nested
    # under `error` (sdk/api/handlers/openai_responses_stream_error.go). Model Hub forwards it as it is.
    "server": (
        '\nevent: error\ndata: {"type":"error","error":{"code":"request_timeout","message":"stream error: stream '
        'disconnected before completion: stream closed before response.completed","param":null,"type":"server_error"},'
        '"sequence_number":3}\n\n'
    ),
    "overloaded": 'data: {"type":"error","code":"overloaded","message":"busy"}\n\n',
    "interrupted": 'data: {"type":"error","code":"modelHub.errors.stream_interrupted","message":"中断"}\n\n',
    "unknown": 'data: {"type":"error","code":"a_code_nobody_names","message":"failed"}\n\n',
    "auth": 'data: {"type":"error","code":"invalid_api_key","message":"denied"}\n\n',
    "rate_limit": 'data: {"type":"error","code":"rate_limit_exceeded","message":"slow down"}\n\n',
    "overflow": 'data: {"type":"error","code":"context_length_exceeded","message":"too long"}\n\n',
    "invalid_request": 'data: {"type":"response.failed","response":{"status":"failed","error":"not an object"}}\n\n',
}


async def _run_responses(bodies, store=None):
    """A run over the real OpenAI Responses adapter; returns its events and the request payloads it sent."""
    import json

    import httpx

    from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
    from core.agent_core.ai.provider import ModelEndpoint
    from tests.agent_core.fakes import SELECTION

    remaining, sent = list(bodies), []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=remaining.pop(0))

    endpoint = ModelEndpoint("openai_responses", "https://model.test/v1", "m", "token")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        agent = Agent(
            session_id="session",
            models=FakeModelRouter(OpenAIResponsesAdapter(client), (replace(SELECTION, endpoint=endpoint),)),
            tools=(FakeTool("echo"),),
            hooks=(),
            store=store or InMemoryTranscriptStore(),
            jobs=FakeJobHost(),
            cwd="/test-owned",
            retry=RetryPolicy(initial_delay_s=0),
        )
        events = await collect(agent)
    return events, sent


@pytest.mark.parametrize("drop", ["network", "server", "overloaded", "interrupted", "unknown"])
async def test_a_stream_that_dropped_after_thinking_alone_is_retried_once_and_the_run_completes(drop):
    store = InMemoryTranscriptStore()

    events, sent = await _run_responses([_REASONING + _DROPS[drop], _COMPLETED], store=store)

    assert events[-1].reason == "completed"
    # The dropped attempt's thinking is never context: the retry resends the original request unchanged.
    assert len(sent) == 2 and sent[1]["input"] == sent[0]["input"]
    responses = [row.message for row in await store.load("session") if row.kind == "response"]
    assert [response.content for response in responses] == [(text("done"),)]


async def test_a_second_drop_after_thinking_alone_ends_the_run_with_its_kind():
    # Some prompts drop at the same point every time: one retry, never two.
    events, sent = await _run_responses([_REASONING + _DROPS["server"]] * 2 + [_COMPLETED])

    assert len(sent) == 2
    assert events[-1].reason == "error"
    assert (events[-1].cause.kind, events[-1].cause.origin) == ("server", "source")


@pytest.mark.parametrize(
    ("streamed", "drop"),
    [
        (_TEXT, "network"),
        (_REASONING + _TEXT, "server"),
        (_TOOL, "network"),
        (_REASONING, "auth"),
        (_REASONING, "rate_limit"),
        (_REASONING, "overflow"),
        (_REASONING, "invalid_request"),
    ],
    ids=["text", "thinking-then-text", "tool-call", "auth", "rate_limit", "overflow", "invalid_request"],
)
async def test_a_drop_after_visible_output_or_of_a_lasting_kind_is_never_retried(streamed, drop):
    events, sent = await _run_responses([streamed + _DROPS[drop], _COMPLETED])

    assert len(sent) == 1
    assert events[-1].reason in {"error", "context_exhausted"}


async def test_retry_keeps_a_usage_only_partial_out_of_the_context():
    # A usage-only partial is attempt data, never context: the retry resends the original request.
    store = InMemoryTranscriptStore()
    first_partial = AssistantMessage(
        content=(),
        origin=assistant().origin,
        stop_reason="error",
        usage=Usage(input_tokens=5, output_tokens=2, cache_write_tokens=1),
    )
    successful = AssistantMessage(
        content=assistant("done").content,
        origin=assistant().origin,
        stop_reason="stop",
        usage=Usage(input_tokens=7, output_tokens=3, cache_read_tokens=4),
    )
    provider = ScriptedProvider(
        [
            [ProviderError("rate_limit", "busy", True, partial=first_partial)],
            [Done(successful)],
        ]
    )

    events = await collect(
        make_agent(provider, store=store, retry=RetryPolicy(initial_delay_s=0))
    )

    assert events[-1].reason == "completed"
    assert provider.requests[1].messages == provider.requests[0].messages
    responses = [row.message for row in await store.load("session") if row.kind == "response"]
    assert [response.usage for response in responses] == [successful.usage]
    # Without context management too, the attempt's usage is exactly one non-context audit row.
    assert [attempt["usage"]["input_tokens"] for _, _, attempt in store.attempts] == [5]


class _FailingResponses(InMemoryTranscriptStore):
    async def append_response(self, session_id, message, *, final, request=None, replied=None, superseded=False):
        raise RuntimeError("disk full")


def _billed(content, stop_reason="stop", input_tokens=9):
    return AssistantMessage(tuple(content), assistant().origin, stop_reason, usage=Usage(input_tokens=input_tokens))


_TWIN = (ToolCallBlock("same", "echo", {}), ToolCallBlock("same", "echo", {}))


@pytest.mark.parametrize(
    "scripts,context,store_type,audited,reason",
    [
        # Attempts that never became a response: each is exactly one audit row, whatever the exit.
        pytest.param([[ProviderError("rate_limit", "busy", True, partial=_billed((), "error"))], [Done(assistant("ok"))]], False, InMemoryTranscriptStore, 1, "completed", id="retried"),
        pytest.param([[ProviderError("overflow", "prompt is too long", False, partial=_billed((), "error"))]], True, InMemoryTranscriptStore, 1, "context_exhausted", id="relieved"),
        pytest.param([[ProviderError("server", "down", False, partial=_billed((), "error"))]], False, InMemoryTranscriptStore, 1, "error", id="usage-only terminal"),
        pytest.param([[Done(_billed(_TWIN, "tool_use"))]], False, InMemoryTranscriptStore, 1, "error", id="rejected response"),
        pytest.param([[ProviderError("server", "down", False, partial=_billed(_TWIN, "error"))]], False, InMemoryTranscriptStore, 1, "error", id="rejected partial"),
        pytest.param([[Done(_billed((text("ok"),)))]], False, _FailingResponses, 1, "error", id="commit failed"),
        # Attempts that became a response keep their usage in its row: no audit row.
        pytest.param([[Done(_billed((text("ok"),)))]], False, InMemoryTranscriptStore, 0, "completed", id="committed"),
        pytest.param([[ProviderError("server", "down", False, partial=_billed((text("half"),), "error"))]], False, InMemoryTranscriptStore, 0, "error", id="committed partial"),
    ],
)
async def test_the_ledger_audits_every_attempt_that_never_became_a_response(scripts, context, store_type, audited, reason):
    # Invariant 4: the ledger owns the attempt audit on every exit of the model call, not each exit path.
    store = store_type()
    options = {"context": ContextConfig()} if context else {}
    agent = make_agent(ScriptedProvider(scripts), store=store, retry=RetryPolicy(initial_delay_s=0), **options)
    events = await collect(agent)
    assert events[-1].reason == reason
    assert [attempt["usage"]["input_tokens"] for _, _, attempt in store.attempts] == [9] * audited
    committed = [row.message.usage for row in await store.load("session") if row.kind == "response"]
    assert len(committed) + audited == sum(1 for script in scripts if script)  # every attempt counted once


async def test_retry_usage_partial_never_enters_the_context_when_budget_expires(monkeypatch):
    real_sleep = asyncio.sleep

    async def slow_sleep(delay):
        del delay
        await real_sleep(0.01)

    monkeypatch.setattr("core.agent_core.agent.loop.asyncio.sleep", slow_sleep)
    partial = AssistantMessage(
        content=(),
        origin=assistant().origin,
        stop_reason="error",
        usage=Usage(input_tokens=5),
    )
    provider = ScriptedProvider(
        [[ProviderError("rate_limit", "busy", True, partial=partial)], [Done(assistant("done"))]]
    )
    store = InMemoryTranscriptStore()
    agent = make_agent(
        provider,
        store=store,
        retry=RetryPolicy(initial_delay_s=0, max_elapsed_s=0.005),
    )

    events = await collect(agent)

    assert len(provider.requests) == 1
    assert not [row for row in await store.load("session") if row.kind == "response"]
    assert events[-1].reason == "error"


@pytest.mark.parametrize(
    "kind,retryable,reason,count",
    [
        ("server", True, "error", 3),
        ("unknown", True, "error", 3),
        ("auth", False, "error", 1),
        ("overflow", False, "context_exhausted", 1),
        ("aborted", False, "aborted", 1),
    ],
)
async def test_retry_budget_and_terminal_error_taxonomy(kind, retryable, reason, count):
    provider = ScriptedProvider([[ProviderError(kind, "clear error", retryable)]] * 4)
    agent = make_agent(provider, retry=RetryPolicy(initial_delay_s=0))
    events = await collect(agent)
    assert len(provider.requests) == count
    assert events[-1].reason == reason
    assert [(event.kind, event.message) for event in events if isinstance(event, AgentError)] == [(kind, "clear error")]


class _Failing(Hooks):
    def __init__(self, step: str) -> None:
        self.step = step

    async def before_model(self, request, ctx):
        if self.step == "before_model":
            raise RuntimeError("hook failed")

    async def after_run(self, outcome, ctx):
        if self.step == "after_run":
            raise RuntimeError("cleanup failed")


async def _cancelled(request, cancel):
    raise asyncio.CancelledError()
    yield  # an async generator


_TOOL_CALL = ToolCallBlock("call", "echo", {"x": 1})
#: Every place the loop emits ``AgentError``, each row a run that reaches it: (site, kind, origin, scripts, options).
#: ``source`` means the served model produced the failure, which an adapter may record against the route.
ERROR_SITES = {
    "provider error": ("provider", "auth", "source", [[ProviderError("auth", "denied", False)]], {}),
    # An overflow says our request was too large, not that the source failed.
    "provider overflow": ("provider", "overflow", "local", [[ProviderError("overflow", "too long", False)]], {}),
    "provider stream aborted by the loop": (
        "provider", "aborted", "local", [[ProviderError("aborted", "stop", False)]], {}
    ),
    "failed answer": ("failed answer", "error", "source", [[Done(assistant("half", stop_reason="error"))]], {}),
    "answer aborted by the loop": (
        "failed answer", "aborted", "local", [[Done(assistant("half", stop_reason="aborted"))]], {}
    ),
    "empty answer": ("empty answer", "empty_response", "source", [[Done(assistant(""))]], {}),
    "refusal": (
        "empty answer",
        "refusal",
        "source",
        [[Done(assistant("", stop_reason="refusal"))]] * 3,
        {},
    ),
    "tool call cut by the output limit past the retries": (
        "length",
        "length",
        "source",
        [[Done(assistant(calls=[_TOOL_CALL], stop_reason="length"))]],
        {"retry": RetryPolicy(max_retries=0, initial_delay_s=0)},
    ),
    "tool calls under a stop": (
        "stop", "stop", "source", [[Done(assistant(calls=[_TOOL_CALL], stop_reason="stop"))]], {}
    ),
    "a response the transcript cannot hold": (
        "exception",
        "ProviderProtocolViolation",
        "source",
        [[Done(assistant(calls=[ToolCallBlock("same", "echo"), ToolCallBlock("same", "echo")]))]],
        {},
    ),
    "a hook failure": ("exception", "RuntimeError", "local", [], {"hooks": [_Failing("before_model")]}),
    # A request whose newest unit alone cannot fit: moving the conversation out would not help, and the kind says so.
    "an input that cannot fit": ("exhausted", "input_too_large", "local", [], {"context": ContextConfig()}),
    "a cancelled dependency": ("cancelled", "dependency_cancelled", "local", [_cancelled], {}),
    "a cleanup diagnostic": (
        "diagnostic", "RuntimeError", "local", [[Done(assistant("ok"))]], {"hooks": [_Failing("after_run")]}
    ),
}


@pytest.mark.parametrize("case", list(ERROR_SITES))
async def test_every_error_says_whether_the_served_source_produced_it(case):
    site, kind, origin, scripts, options = ERROR_SITES[case]
    agent = make_agent(ScriptedProvider(scripts), tools=[FakeTool()], **options)
    value = "x" * 160_000 if "context" in options else "hello"
    events = await collect(agent, value=value)
    errors = [event for event in events if isinstance(event, AgentError)]
    assert [(error.kind, error.origin) for error in errors] == [(kind, origin)]
    # The run names the error that decided its outcome; a diagnostic never does.
    assert events[-1].cause == (None if site == "diagnostic" else errors[0])


async def test_a_diagnostic_before_the_failure_is_never_the_cause():
    class Stream:
        def __init__(self, terminal, failing_close):
            self.terminal, self.failing_close = terminal, failing_close

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.terminal is None:
                raise StopAsyncIteration
            terminal, self.terminal = self.terminal, None
            return terminal

        async def aclose(self):
            if self.failing_close:
                raise OSError("stream close failed")

    class Provider:
        protocol = "anthropic"
        calls = 0

        def stream(self, request, cancel):
            self.calls += 1
            if self.calls == 1:  # the first round's stream fails to close: a diagnostic, flushed after the round
                return Stream(Done(assistant(calls=[ToolCallBlock("a", "echo")])), True)
            return Stream(ProviderError("server", "upstream failed", False), False)

    events = await collect(make_agent(Provider(), tools=[FakeTool()]))
    errors = [(event.kind, event.origin) for event in events if isinstance(event, AgentError)]
    assert errors == [("stream_cleanup", "local"), ("server", "source")]
    assert (events[-1].cause.kind, events[-1].cause.origin) == ("server", "source")


async def test_stream_and_pump_scheduling_cost_is_per_turn_not_per_delta():
    async def run(count):
        chunks = [TextDelta(0, str(i)) for i in range(count)]
        agent = make_agent(ScriptedProvider([[*chunks, Done(assistant("answer"))]]))
        with (
            patch.object(asyncio, "create_task", wraps=asyncio.create_task) as tasks,
            patch.object(asyncio, "wait", wraps=asyncio.wait) as waits,
        ):
            events = await collect(agent)
        assert events[-1].reason == "completed"
        assert [e.delta for e in events if isinstance(e, AssistantTextDelta)] == [str(i) for i in range(count)]
        return tasks.call_count, waits.call_count

    assert await run(1) == await run(128)


@pytest.mark.parametrize("fail", [False, True])
async def test_stream_exhaustion_and_provider_error_join_the_reader(fail):
    before = asyncio.all_tasks()
    error = OSError("stream failed")

    async def source():
        yield 1
        await asyncio.sleep(0)
        yield 2
        if fail:
            raise error

    stream = RunScope(CancelToken()).iter_stream(source())
    assert [await anext(stream), await anext(stream)] == [1, 2]
    with pytest.raises(OSError if fail else StopAsyncIteration) as raised:
        await anext(stream)
    if fail:
        assert raised.value is error
    assert not asyncio.all_tasks() - before


async def test_pre_cancelled_stream_never_pulls():
    async def source():
        pytest.fail("read after cancellation")
        yield

    token = CancelToken()
    token.cancel()
    with pytest.raises(RunAborted):
        await anext(RunScope(token).iter_stream(source()))


@pytest.mark.parametrize(("cancel", "expected"), [
    ("token", RunAborted),
    ("caller", asyncio.CancelledError),
    ("scope", OSError),  # no token fired, so the provider's cleanup error propagates
    ("final_item", RunAborted),
])
async def test_stream_cancellation_joins_only_its_own_reader(cancel, expected):
    before = asyncio.all_tasks()
    entered, cleaned = asyncio.Event(), asyncio.Event()
    scope = RunScope(CancelToken())

    async def blocked():
        entered.set()
        try:
            await asyncio.Event().wait()
            yield
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            cleaned.set()
            if cancel == "final_item":
                yield "late"
                return
            raise OSError("provider cleanup failed")

    reads = []

    async def short():
        reads.append(1)
        yield 1
        reads.append(2)
        yield 2

    provider = blocked()
    pending = asyncio.create_task(anext(scope.iter_stream(provider)))
    await asyncio.wait_for(entered.wait(), 1)
    source = short()
    other = scope.iter_stream(source)
    assert await anext(other) == 1
    await other.aclose()
    await source.aclose()
    assert reads == [1]
    assert not pending.done() and not cleaned.is_set()
    if cancel in {"token", "final_item"}:
        scope.cancel.cancel()
    elif cancel == "caller":
        pending.cancel()
    else:
        await scope.close()
    with pytest.raises(expected):
        await asyncio.wait_for(pending, 1)
    assert cleaned.is_set()
    await provider.aclose()
    assert not asyncio.all_tasks() - before


@pytest.mark.parametrize("count", [0, 65])
async def test_pump_drains_before_worker_failure_even_when_queue_fills(count):
    finished = asyncio.Event()
    error = OSError("worker failed")

    async def drive(emit):
        for i in range(count):
            await emit(AssistantTextDelta, delta=str(i))
        finished.set()
        raise error

    async def consume():
        async for event in pump:
            seen.append((event.seq, event.delta))
            if len(seen) == 1:  # let the producer finish with all 64 slots occupied
                await finished.wait()
                await asyncio.sleep(0)  # run its completion callback before draining

    pump = make_agent(ScriptedProvider([]))._pump("turn", drive)
    seen = []
    with pytest.raises(OSError) as raised:
        await asyncio.wait_for(consume(), 1)
    assert raised.value is error
    assert seen == [(i, str(i)) for i in range(count)]


@pytest.mark.parametrize("exit_mode", ["close_full", "cancel_empty"])
async def test_pump_joins_the_worker_on_consumer_exit(exit_mode):
    before = asyncio.all_tasks()
    blocked, cleaned = asyncio.Event(), asyncio.Event()

    async def drive(emit):
        try:
            await emit(AssistantTextDelta, delta="first")
            if exit_mode == "close_full":
                for _ in range(64):
                    await emit(AssistantTextDelta, delta="buffered")
                blocked.set()
                await emit(AssistantTextDelta, delta="blocked")
            else:
                blocked.set()
                await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    pump = make_agent(ScriptedProvider([]))._pump("turn", drive)
    assert (await anext(pump)).delta == "first"
    await asyncio.wait_for(blocked.wait(), 1)
    if exit_mode == "close_full":
        await asyncio.wait_for(pump.aclose(), 1)
    else:
        waiting = asyncio.create_task(anext(pump))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert cleaned.is_set()
    assert not asyncio.all_tasks() - before


async def test_abort_closes_provider_stream_and_allows_a_new_turn():
    from core import loop_watchdog

    baseline = loop_watchdog._active_requests
    entered = asyncio.Event()

    async def blocked(request, cancel):
        entered.set()
        await asyncio.Event().wait()
        yield Done(assistant())

    provider = ScriptedProvider([blocked, [Done(assistant("new"))]])
    agent = make_agent(provider)
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    assert loop_watchdog._active_requests == baseline + 1
    agent.abort("stop")
    events = await asyncio.wait_for(run, 1)
    assert loop_watchdog._active_requests == baseline
    assert events[-1].reason == "aborted"
    assert provider.closed_streams == 1
    assert [row.kind for row in await agent.store.load("session")] == ["input"]
    next_events = await collect(agent, "next", turn_id="next-turn")
    assert next_events[0].seq == 0
    assert next_events[-1].reason == "completed"


async def test_abort_kills_foreground_through_JobHost_but_preserves_handed_over_jobs():
    host = FakeJobHost()
    entered = asyncio.Event()
    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("bg", "bash"), ToolCallBlock("fg", "bash")]))]])
    agent = make_agent(provider, jobs=host)

    async def execute(arguments, ctx):
        job = await agent.jobs.start("test", cwd=ctx.cwd, env=ctx.env, timeout_s=None, call=ctx.call)
        if ctx.tool_call_id == "bg":
            watch = await agent.jobs.hand_over(job)
            return ToolResult((text("watch"),), details={"watch_id": watch, "job_id": job})
        entered.set()
        await agent.jobs.wait(job, deadline_s=None)
        return ToolResult((text("foreground finished"),))

    agent.set_tools([FakeTool("bash", execute=execute)])
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    agent.abort()
    events = await asyncio.wait_for(run, 1)
    assert events[-1].reason == "aborted"
    assert host.killed == ["job_2"]
    assert agent.jobs.stop_reason("job_2") == "aborted"  # bash reports the end from the recorded reason
    assert host.status("job_1").state == "running"
    assert [row.message.tool_call_id for row in await agent.store.load("session") if row.kind == "tool_result"] == [
        "bg"
    ]


@pytest.mark.parametrize("transition", ["start", "hand_over"])
async def test_abort_during_job_ownership_transition_waits_then_kills_only_foreground(transition):
    entered, release = asyncio.Event(), asyncio.Event()

    class Host(FakeJobHost):
        async def start(self, *args, **kwargs):
            job = await super().start(*args, **kwargs)
            if transition == "start":
                entered.set()
                await release.wait()
            return job

        async def hand_over(self, job_id):
            watch = await super().hand_over(job_id)
            entered.set()
            await release.wait()
            return watch

    host = Host()
    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("a", "bash")]))]])
    agent = make_agent(provider, jobs=host)

    async def execute(arguments, ctx):
        job = await agent.jobs.start("test", cwd=ctx.cwd, env=ctx.env, timeout_s=None, call=ctx.call)
        if transition == "hand_over":
            await agent.jobs.hand_over(job)
        await asyncio.Event().wait()

    agent.set_tools([FakeTool("bash", execute=execute)])
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    agent.abort()
    release.set()
    events = await asyncio.wait_for(run, 1)
    assert events[-1].reason == "aborted"
    assert len(host.starts) == 1
    assert host.killed == (["job_1"] if transition == "start" else [])


async def test_abort_interrupts_retry_backoff_without_an_extra_provider_request(monkeypatch):
    entered = asyncio.Event()

    async def backoff(delay):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("core.agent_core.agent.loop.asyncio.sleep", backoff)
    provider = ScriptedProvider([[ProviderError("server", "temporary", True)]])
    agent = make_agent(provider)
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    agent.abort()
    assert (await asyncio.wait_for(run, 1))[-1].reason == "aborted"
    assert len(provider.requests) == 1


async def test_closing_event_consumer_cancels_work_and_releases_run_ownership():
    provider = ScriptedProvider([[Done(assistant())]])
    agent = make_agent(provider)
    stream = agent.run(input_row("input", "hello"), turn_id="turn")
    assert isinstance(await anext(stream), RunStarted)
    await stream.aclose()
    assert await agent.steer(input_row("late", "no")) is False


async def test_concurrent_run_is_refused_without_interrupting_the_owner():
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(request, cancel):
        entered.set()
        await release.wait()
        yield Done(assistant())

    agent = make_agent(ScriptedProvider([blocked]))
    run = asyncio.create_task(collect(agent))
    await entered.wait()
    with pytest.raises(RuntimeError, match="active run"):
        await collect(agent, "other", turn_id="other")
    release.set()
    assert (await run)[-1].reason == "completed"


@pytest.mark.parametrize("capability", [None, False, True])
async def test_resolved_nullable_capabilities_gate_each_request(capability):
    provider = ScriptedProvider([[Done(assistant())]])
    agent = make_agent(provider, tools=[FakeTool()], reasoning_effort="high", max_tokens=2000)
    agent.models = FakeModelRouter(
        provider,
        [
            ModelSelection(
                ENDPOINT,
                ModelCapabilities(
                    supports_tools=None,
                    supports_images=capability,
                    supports_reasoning=capability,
                    max_output_tokens=1000 if capability is True else None,
                    reasoning_efforts=("low", "high"),
                ),
            )
        ],
    )
    await collect(agent)
    request = provider.requests[0]
    assert request.supports_images is (capability is True)
    assert [spec.name for spec in request.tools] == ["echo"]
    assert request.reasoning_effort == (None if capability is False else "high")  # The menu offers what a row states.
    assert request.max_tokens == (1000 if capability is True else 2000)


@pytest.mark.parametrize("initial", [True, False])
async def test_tool_incapable_route_is_refused_before_execution_or_any_request(initial):
    hooks = []

    class RecordHook(Hooks):
        async def before_run(self, input, ctx):
            hooks.append("before_run")

    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("a", "echo")]))]])
    tool = FakeTool()
    agent = make_agent(provider, tools=[tool], hooks=[RecordHook()])
    denied = ModelSelection(ENDPOINT, ModelCapabilities(supports_tools=False))
    agent.models = FakeModelRouter(
        provider,
        [denied] if initial else [ModelSelection(ENDPOINT, ModelCapabilities(supports_tools=True)), denied],
    )
    events = await collect(agent)
    assert events[-1].reason == "error"
    assert [(event.kind, event.message) for event in events if isinstance(event, AgentError)] == [
        ("UnsupportedModelRoute", "The selected model does not support tools; the agent requires tool support.")
    ]
    assert len(provider.requests) == (0 if initial else 1)
    if initial:
        assert hooks == tool.calls == []
        assert await agent.store.load("session") == []
    else:
        assert len(tool.calls) == 1


@pytest.mark.parametrize(
    "configured,maximum,expected",
    [(None, None, 8192), (20000, None, 8192), (1000, None, 1000), (20000, 16000, 16000)],
)
async def test_output_budget_uses_configured_budget_and_known_or_default_provider_limit(configured, maximum, expected):
    provider = ScriptedProvider([[Done(assistant())]])
    agent = make_agent(provider, **({"max_tokens": configured} if configured is not None else {}))
    agent.models = FakeModelRouter(provider, [ModelSelection(ENDPOINT, ModelCapabilities(max_output_tokens=maximum))])
    await collect(agent)
    assert provider.requests[0].max_tokens == expected


@pytest.mark.parametrize("window,expected", [(None, 128000), (32000, 32000)])
def test_the_context_budget_defaults_an_unknown_window_without_forging_capabilities(window, expected):
    selection = ModelSelection(ENDPOINT, ModelCapabilities(context_window=window))
    request = ModelRequest(ENDPOINT, "", (), (), 8192)
    assert budget(request, selection.capabilities, transcript=()).window == expected
    assert selection.capabilities.context_window == window


async def test_reasoning_effort_must_be_declared_by_the_route():
    provider = ScriptedProvider([[Done(assistant())]])
    agent = make_agent(provider, reasoning_effort="high")
    agent.models = FakeModelRouter(
        provider,
        [
            ModelSelection(
                ENDPOINT,
                ModelCapabilities(supports_reasoning=True, reasoning_efforts=("low",)),
            )
        ],
    )
    await collect(agent)
    assert provider.requests[0].reasoning_effort is None


_REJECTED = ProviderError("invalid_request", "this model does not support thinking", False)
_TOO_LONG = ProviderError("overflow", "max_tokens 17408 exceeds this model's context length", False)
_SEARCHED = replace(_REJECTED, partial=replace(assistant(), hosted_summary=HostedSummary(), content=(HostedToolBlock(
    id="ws_1", tool="web_search", action=HostedAction(type="search", queries=("avibe",)),
    record=HostedRecord(status="completed", sources=(HostedSource(url="https://avibe.bot"),)),
    native=HostedNative(source_id="src_testsrc1", payload=({"type": "provider_item"},)),
),)))
_CALL = Done(assistant(calls=[ToolCallBlock("a", "echo")]))


@pytest.mark.parametrize("capabilities, answers, sent, reason", [
    # Nobody states the levels: the chosen one is sent, and a rejection costs one request in the Turn, not the Turn.
    (ModelCapabilities(), [_CALL, Done(assistant())], ["high", "high"], "completed"),
    (ModelCapabilities(), [_REJECTED, _CALL, Done(assistant())], ["high", None, None], "completed"),
    (ModelCapabilities(supports_reasoning=True), [_REJECTED, Done(assistant())], ["high", None], "completed"),
    # A rejection for another reason still ends the Turn, with that reason.
    (ModelCapabilities(), [_REJECTED, _REJECTED], ["high", None], "error"),
    # A level can ask for more output than a small model has, which reads as too long a request.
    (ModelCapabilities(), [_TOO_LONG, Done(assistant())], ["high", None], "completed"),
    # A search that ran is not run again.
    (ModelCapabilities(), [_SEARCHED], ["high"], "error"),
    # A stated model is taken at its word.
    (ModelCapabilities(supports_reasoning=False), [Done(assistant())], [None], "completed"),
    (ModelCapabilities(supports_reasoning=True, reasoning_efforts=("high",)), [_REJECTED], ["high"], "error"),
])
async def test_a_level_nobody_states_is_sent_until_the_source_rejects_it(capabilities, answers, sent, reason):
    provider = ScriptedProvider([[answer] for answer in answers])
    agent = make_agent(provider, tools=[FakeTool()], reasoning_effort="high")
    agent.models = FakeModelRouter(provider, [ModelSelection(ENDPOINT, capabilities)] * len(answers))
    events = await collect(agent)
    assert [request.reasoning_effort for request in provider.requests] == sent
    assert events[-1].reason == reason


async def test_a_level_nobody_states_is_dropped_once_even_if_a_hook_restores_it():
    class Restore(Hooks):
        async def before_model(self, request, ctx):
            return replace(request, reasoning_effort="high")

    provider = ScriptedProvider([[_REJECTED]] * 4)
    agent = make_agent(provider, hooks=[Restore()], reasoning_effort="high")
    assert (await collect(agent))[-1].reason == "error"
    assert len(provider.requests) == 2


@pytest.mark.parametrize("stop_reason", ["stop", "length", "refusal", "safety"])
@pytest.mark.parametrize("shape", ["empty", "whitespace", "thinking", "visible", "search"])
@pytest.mark.parametrize("continuation", ["final", "steer", "follow_up"])
async def test_tool_free_final_reply_is_committed_and_empty_success_is_an_error(stop_reason, shape, continuation):
    # The old refusal/safety-only table missed empty successful finals.
    # Pending-input responses are non-final and must still be allowed to continue.
    # A native search with no answer is no reply.
    native = HostedNative(source_id="src_testsrc1", payload=({"type": "provider_item"},))
    content = {
        "empty": (),
        "whitespace": (text(" \n"),),
        "thinking": (ThinkingBlock("private reasoning"),),
        "visible": (ThinkingBlock("private reasoning"), text("visible reply")),
        "search": (
            HostedToolBlock(
                id="ws_1",
                tool="web_search",
                action=HostedAction(type="search", queries=("avibe",)),
                record=HostedRecord(status="completed", sources=(HostedSource(url="https://avibe.bot"),)),
                native=native,
            ),
        ),
    }[shape]
    hosted = shape == "search"
    message = replace(
        assistant(stop_reason=stop_reason), content=content, hosted_summary=HostedSummary() if hosted else None
    )

    async def first(request, cancel):
        if continuation != "final":
            assert await getattr(agent, continuation)(input_row("pending", "continue"))
        yield Done(message)

    retried_refusal = continuation == "final" and stop_reason == "refusal" and shape != "visible"
    scripts = [first, [Done(message)]] if retried_refusal else [first, [Done(assistant("next visible reply"))]]
    repaired = retried_refusal and not hosted
    if repaired:
        scripts.append([Done(message)])
    provider = ScriptedProvider(scripts)
    agent = make_agent(provider)
    events = await collect(agent)
    rows = await agent.store.load("session")
    responses = [row for row in rows if row.kind == "response"]
    retryable_empty = (
        continuation == "final" and stop_reason == "stop" and shape in {"empty", "whitespace", "thinking"}
    )
    if retryable_empty:
        assert responses == []
    else:
        assert responses[0].message == message
    committed = [event for event in events if isinstance(event, MessageCommitted)]
    expected_finals = [] if retryable_empty else [True] if continuation == "final" and not repaired else [False, True]
    assert [agent.store.final[row.row_id] for row in responses] == expected_finals
    assert [event.final for event in committed] == expected_finals
    assert [event.message_id for event in committed] == [row.row_id for row in responses]
    expected_calls = 3 if repaired else 2 if retried_refusal else 1 if retryable_empty else len(expected_finals)
    assert len(provider.requests) == provider.closed_streams == expected_calls
    assert [row.row_id for row in rows if row.kind == "input"] == (
        ["input"] if continuation == "final" else ["input", "pending"]
    )
    errors = [event for event in events if isinstance(event, AgentError)]
    if retryable_empty:
        assert len(errors) == 1
        assert errors[0].kind == "empty_response"
        assert errors[0].continuable is True
        assert committed == []
        assert events[-1].reason == "error"
    elif continuation != "final" or (shape == "visible" and stop_reason != "length"):
        assert errors == []
        assert events[-1].reason == "completed"
    else:
        assert len(errors) == 1
        assert errors[0].kind == (stop_reason if stop_reason in {"length", "refusal", "safety"} else "empty_response")
        assert errors[0].message
        if committed:
            assert committed[0].seq < errors[0].seq < events[-1].seq
        assert events[-1].reason == "error"
    project(rows)


@pytest.mark.parametrize("source", ["provider", "tool", "before_model", "after_run"])
async def test_dependency_cancelled_error_emits_a_terminal_event_and_preserves_consumer(source):
    class CancelHook(Hooks):
        async def before_model(self, request, ctx):
            if source == "before_model":
                raise asyncio.CancelledError()

        async def after_run(self, outcome, ctx):
            if source == "after_run":
                raise asyncio.CancelledError()

    async def stream(request, cancel):
        if source == "provider":
            raise asyncio.CancelledError()
        yield Done(assistant(calls=[ToolCallBlock("a", "echo")] if source == "tool" else []))

    async def execute(arguments, ctx):
        raise asyncio.CancelledError()

    agent = make_agent(ScriptedProvider([stream]), hooks=[CancelHook()], tools=[FakeTool(execute=execute)])
    events = await collect(agent)
    assert isinstance(events[-1], RunEnded)
    assert events[-1].reason == ("completed" if source == "after_run" else "aborted")
    assert any(isinstance(event, AgentError) and event.kind == "dependency_cancelled" for event in events)


@pytest.mark.parametrize("step", ["response", "tool_result"])
async def test_every_committed_output_is_announced_even_when_hook_state_cannot_be_saved(step):
    class FailingStore(InMemoryTranscriptStore):
        async def append_payload(self, session_id, kind, payload):
            raise OSError("state persistence unavailable")

    class DirtyState(Hooks):
        async def before_model(self, request, ctx):
            if step == "response":
                ctx.state["dirty"] = True

        async def after_tool(self, call, result, ctx):
            if step == "tool_result":
                ctx.state["dirty"] = True

    store = FailingStore()
    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("a", "echo")]))]])
    agent = make_agent(provider, store=store, hooks=[DirtyState()], tools=[FakeTool()])
    events = await collect(agent)
    committed = [row for row in await store.load("session") if row.kind in {"response", "tool_result"}]
    announced = [
        event.message_id if isinstance(event, MessageCommitted) else event.event_id
        for event in events
        if isinstance(event, (MessageCommitted, ToolFinished))
    ]
    assert [row.row_id for row in committed] == announced
    assert events[-1].reason == "error"


@pytest.mark.parametrize("termination", ["terminate", "hook", "abort", "provider_error"])
async def test_early_termination_returns_accepted_unconsumed_inputs_to_adapter(termination):
    class StopHook(Hooks):
        async def after_tool(self, call, result, ctx):
            if termination == "hook":
                return End()

    async def accept():
        assert await agent.steer(input_row("steer", "steer"))
        assert await agent.follow_up(input_row("follow", "follow"))

    async def stream(request, cancel):
        if termination == "provider_error":
            await accept()
            yield ProviderError("auth", "denied", False)
        else:
            yield Done(assistant(calls=[ToolCallBlock("a", "echo")]))

    async def execute(arguments, ctx):
        await accept()
        if termination == "abort":
            agent.abort()
            await ctx.cancel.wait()
        return ToolResult((text("done"),), terminate=termination == "terminate")

    agent = make_agent(ScriptedProvider([stream]), tools=[FakeTool(execute=execute)], hooks=[StopHook()])
    await collect(agent)
    with pytest.raises(RuntimeError, match="unconsumed"):
        await collect(agent, "new")
    pending = await agent.take_pending_inputs()
    assert [item.message_id for item in pending] == ["steer", "follow"]
    assert await agent.take_pending_inputs() == ()
    assert [row.row_id for row in await agent.store.load("session") if row.kind == "input"] == ["input"]


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_failed_queued_input_commit_keeps_pending_input_and_announces_prior_commits(failure):
    entered, release = asyncio.Event(), asyncio.Event()

    class Store(InMemoryTranscriptStore):
        async def consume_input(self, session_id, message_id, message):
            if message_id == "second":
                entered.set()
                await release.wait()
                raise failure("input unavailable")
            return await super().consume_input(session_id, message_id, message)

    async def stream(request, cancel):
        assert await agent.steer(input_row("first", "first"))
        assert await agent.steer(input_row("second", "second"))
        yield Done(assistant())

    store = Store()
    agent = make_agent(ScriptedProvider([stream]), store=store)
    run = asyncio.create_task(collect(agent))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await asyncio.wait_for(agent.steer(input_row("third", "third")), 1)
    finally:
        release.set()
        events = await run
    durable_response = next(row for row in await store.load("session") if row.kind == "response")
    assert [event.message_id for event in events if isinstance(event, MessageCommitted)] == [durable_response.row_id]
    assert [event.message_id for event in events if isinstance(event, SteerApplied)] == ["first"]
    assert [item.message_id for item in await agent.take_pending_inputs()] == ["second", "third"]
    assert await agent.take_pending_inputs() == ()


async def test_C4_close_consumer_while_a_new_admission_delays_acknowledging_a_committed_head():
    writing, write, admit = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Store(InMemoryTranscriptStore):
        async def consume_input(self, session_id, message_id, message):
            if message_id == "first":
                writing.set()
                await write.wait()
            return await super().consume_input(session_id, message_id, message)

    async def first(request, cancel):
        assert await agent.steer(input_row("first", "first"))
        yield Done(assistant())

    async def reserve():
        write.set()  # Complete the first commit while this admission owns the lock.
        await admit.wait()
        return True

    async def committed():
        while agent.snapshot().context_seq < 3:
            await asyncio.sleep(0)

    agent = make_agent(ScriptedProvider([first]), store=Store())
    events = agent.run(input_row("input", "hello"), turn_id="turn")
    await anext(events)
    await asyncio.wait_for(writing.wait(), 2)
    second = asyncio.create_task(agent.steer(input_row("second", "second"), admit=reserve))
    try:
        await asyncio.wait_for(committed(), 1)
        closing = asyncio.create_task(events.aclose())
        await asyncio.sleep(0)  # Cancel the worker before the new admission releases the lock.
    finally:
        write.set()
        admit.set()
    assert await second
    await closing
    assert [r.row_id for r in await agent.store.load("session") if r.kind == "input"] == ["input", "first"]
    assert [i.message_id for i in await agent.take_pending_inputs()] == ["second"]


async def test_partial_response_commit_failure_still_emits_a_terminal_error():
    class Store(InMemoryTranscriptStore):
        async def append_response(self, session_id, message, *, final, replied=None, superseded=False):
            raise OSError("response persistence unavailable")

    provider = ScriptedProvider(
        [
            [
                ProviderError("server", "stream failed", False, partial=assistant("partial", stop_reason="error")),
            ]
        ]
    )
    events = await collect(make_agent(provider, store=Store()))
    assert events[-1].reason == "error"
    assert any(
        isinstance(event, AgentError) and event.message == "response persistence unavailable" for event in events
    )


@pytest.mark.parametrize(
    "phase,reason",
    [
        ("before_start", "aborted"),
        ("before_store", "aborted"),
        ("model", "aborted"),
        ("tool", "aborted"),
        ("dependency", "aborted"),
        ("consumer", "aborted"),
        ("tool_exception", "completed"),
        ("tool_overflow", "completed"),
        ("completed", "completed"),
        ("cleanup", "completed"),
    ],
)
async def test_run_lifecycle_owns_admission_and_releases_every_foreground_job(phase, reason):
    """A single lifecycle table covers admission, cancellation and release.

    Earlier tests checked cancellation outcomes individually but missed work
    admitted after abort and jobs abandoned on non-abort execution exits.
    """
    entered, release = asyncio.Event(), asyncio.Event()
    host = FakeJobHost()
    hook_calls, outcomes, events, store_writes = [], [], [], []

    class Store(InMemoryTranscriptStore):
        async def load(self, session_id):
            if phase == "before_start":
                entered.set()
                await release.wait()
            return await super().load(session_id)

        async def consume_input(self, *args):
            store_writes.append("input")
            return await super().consume_input(*args)

    class Observe(Hooks):
        async def before_run(self, input, ctx):
            hook_calls.append("before_run")
            if phase == "before_store":
                ctx.cancel.cancel("abort before storage")

        async def after_run(self, outcome, ctx):
            outcomes.append(outcome.reason)
            if phase == "cleanup":
                await agent.jobs.start(
                    "cleanup",
                    cwd="/test-owned",
                    env={},
                    timeout_s=None,
                    call=CallInstance(ctx.session_id, "msg_cleanup", 0, "cleanup"),
                )

    async def stream(request, cancel):
        if phase == "model":
            entered.set()
            await release.wait()
        yield Done(assistant(calls=[ToolCallBlock("a", "bash")]))

    async def execute(arguments, ctx):
        watched = await agent.jobs.start(
            "watched",
            cwd=ctx.cwd,
            env=ctx.env,
            timeout_s=None,
            call=ctx.call,
        )
        await agent.jobs.hand_over(watched)
        await agent.jobs.start(
            "foreground",
            cwd=ctx.cwd,
            env=ctx.env,
            timeout_s=None,
            call=ctx.call,
        )
        if phase == "dependency":
            raise asyncio.CancelledError()
        if phase == "tool_exception":
            raise ValueError("output parsing failed")
        if phase == "tool_overflow":
            raise OverflowError("tool argument too large")
        if phase in {"tool", "consumer"}:
            entered.set()
            ctx.on_progress("working")
            await release.wait()
        return ToolResult((text("done"),))

    provider = ScriptedProvider([stream, [Done(assistant())]])
    agent = make_agent(provider, store=Store(), hooks=[Observe()], tools=[FakeTool("bash", execute=execute)], jobs=host)
    iterator = agent.run(input_row("input", "hello"), turn_id="turn")

    async def consume():
        try:
            async for event in iterator:
                events.append(event)
                if phase == "consumer" and isinstance(event, ToolProgress):
                    break
        finally:
            await iterator.aclose()

    run = asyncio.create_task(consume())
    if phase in {"before_start", "model", "tool"}:
        await asyncio.wait_for(entered.wait(), 1)
        agent.abort("test cancellation")
        release.set()
    await asyncio.wait_for(run, 1)
    if phase == "consumer":
        assert not any(isinstance(event, RunEnded) for event in events)
        assert outcomes == [reason]
    else:
        assert isinstance(events[-1], RunEnded)
        assert events[-1].reason == reason
    if phase == "before_start":
        assert hook_calls == []
    if phase in {"before_start", "before_store"}:
        assert provider.requests == []
        assert store_writes == []
    for job_id in host.states:
        assert host.status(job_id).state == ("running" if job_id in host.watches else "gone")
    assert not set(host.killed) & host.watches.keys()
    assert await agent.steer(input_row("late", "late")) is False


@pytest.mark.parametrize("bad_state", [{1: "value"}, {"value": ("item",)}, {"value": float("nan")}, {"value": {1}}])
async def test_hook_state_rejects_non_json_shapes_without_coercion(bad_state):
    class Invalid(Hooks):
        async def before_run(self, input, ctx):
            ctx.state = bad_state

    agent = make_agent(ScriptedProvider([[Done(assistant())]]), hooks=[Invalid()])
    events = await collect(agent)
    assert events[-1].reason == "error"
    assert any(isinstance(event, AgentError) and event.kind == "HookStateError" for event in events)
    assert await agent.store.load("session") == []
    assert agent.snapshot().state == {}


async def test_hook_state_representation_distinguishes_bool_int_and_survives_resume():
    seen = []

    class Update(Hooks):
        async def before_run(self, input, ctx):
            ctx.state["value"] = 1

        async def after_model(self, message, ctx):
            ctx.state["value"] = True

        async def after_run(self, outcome, ctx):
            seen.append(ctx.state.copy())

    agent = make_agent(ScriptedProvider([[Done(assistant())]]), hooks=[Update()])
    await collect(agent)
    assert type(agent.snapshot().state["value"]) is bool
    rows = await agent.store.load("session")
    states = [row.payload["state"] for row in rows if row.kind == "agent_state"]
    assert len(states) == 2
    assert type(states[0]["value"]) is int
    assert type(states[1]["value"]) is bool

    class Resume(Hooks):
        async def before_run(self, input, ctx):
            seen.append(ctx.state.copy())

    resumed = make_agent(ScriptedProvider([[Done(assistant())]]), store=agent.store, hooks=[Resume()])
    await collect(resumed, "next")
    assert all(type(state["value"]) is bool for state in seen)
    assert len([row for row in await agent.store.load("session") if row.kind == "agent_state"]) == 2


async def test_invalid_cleanup_hook_state_is_diagnostic_without_overwriting_abort():
    class InvalidCleanup(Hooks):
        async def before_model(self, request, ctx):
            ctx.cancel.cancel()

        async def after_run(self, outcome, ctx):
            ctx.state["invalid"] = ("tuple",)

    agent = make_agent(ScriptedProvider([]), hooks=[InvalidCleanup()])
    events = await collect(agent)
    assert events[-1].reason == "aborted"
    assert any(isinstance(event, AgentError) and event.kind == "HookStateError" for event in events)
    assert agent.snapshot().state == {}


async def test_request_headers_are_detached_from_router_selection_across_turns():
    class Rewrite(Hooks):
        first = True

        async def before_model(self, request, ctx):
            if self.first:
                request.endpoint.request_headers["X-Transient"] = "only this request"
                self.first = False

    endpoint = replace(ENDPOINT, request_headers={"X-Base": "stable"})
    selection = ModelSelection(endpoint, ModelCapabilities())
    provider = ScriptedProvider([[Done(assistant())], [Done(assistant())]])
    agent = make_agent(provider, hooks=[Rewrite()])
    agent.models = FakeModelRouter(provider, [selection])
    await collect(agent)
    await collect(agent, "next")
    assert provider.requests[0].endpoint.request_headers == {"X-Base": "stable", "X-Transient": "only this request"}
    assert provider.requests[1].endpoint.request_headers == {"X-Base": "stable"}
    assert endpoint.request_headers == {"X-Base": "stable"}


@pytest.mark.parametrize("cause", ["tool_error", "dependency", "abort"])
async def test_failed_foreground_kill_is_reported_and_does_not_skip_other_handles(cause):
    class Host(FakeJobHost):
        def __init__(self):
            super().__init__()
            self.attempts = []

        async def kill(self, job_id, *, reason="killed"):
            self.attempts.append(job_id)
            if job_id == "job_2":
                raise OSError("kill denied")
            await super().kill(job_id, reason=reason)

    host = Host()
    provider = ScriptedProvider([[Done(assistant(calls=[ToolCallBlock("a", "bash")]))], [Done(assistant())]])
    agent = make_agent(provider, jobs=host)

    async def execute(arguments, ctx):
        for index in range(3):
            job = await agent.jobs.start(
                "fake",
                cwd=ctx.cwd,
                env=ctx.env,
                timeout_s=None,
                call=ctx.call,
            )
            if index == 0:
                await agent.jobs.hand_over(job)
        if cause == "dependency":
            raise asyncio.CancelledError()
        if cause == "abort":
            agent.abort()
            await asyncio.Event().wait()
        raise ValueError("tool failed")

    agent.set_tools([FakeTool("bash", execute=execute)])
    events = await collect(agent)
    assert events[-1].reason == ("error" if cause == "tool_error" else "aborted")
    assert any(
        isinstance(event, AgentError) and event.kind == "ForegroundCleanupError" and "kill denied" in event.message
        for event in events
    )
    assert host.attempts == ["job_2", "job_3", "job_2"]
    assert host.status("job_1").state == host.status("job_2").state == "running"
    assert host.status("job_3").state == "gone"
    assert len(provider.requests) == (2 if cause == "tool_error" else 1)
    if cause == "dependency":
        errors = [event.kind for event in events if isinstance(event, AgentError)]
        assert errors[0] == "dependency_cancelled"


@pytest.mark.parametrize("phase", ["abort", "consumer"])
async def test_admitted_commit_finishes_before_cancellation_releases_run_ownership(phase):
    entered, release = asyncio.Event(), asyncio.Event()
    interrupted = []

    class Store(InMemoryTranscriptStore):
        async def append_response(self, *args, **kwargs):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                interrupted.append(True)
                raise
            return await super().append_response(*args, **kwargs)

    agent = make_agent(ScriptedProvider([[Done(assistant())]]), store=Store())
    task = asyncio.create_task(collect(agent))
    await entered.wait()
    if phase == "abort":
        agent.abort()
    else:
        task.cancel()
        # Let generator closure reach its worker; no wall-clock timing.
        for _ in range(3):
            await asyncio.sleep(0)
    release.set()
    if phase == "consumer":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        events = await task
        assert events[-1].reason == "aborted"
        assert any(isinstance(event, MessageCommitted) for event in events)
    assert interrupted == []
    rows = await agent.store.load("session")
    assert rows[-1].kind == "response"
    assert agent.snapshot().context_seq == rows[-1].context_seq
    assert await agent.steer(input_row("late", "late")) is False



# --- The calls of one response (C-3 section 2) ------------------------------------------------------------------------
#
# ``ConcurrentTool`` declares ``concurrent`` as C-7 ``read`` and ``bash`` do; ``FakeTool`` is exclusive, as ``edit`` and
# ``write`` are. A call that cannot finish until its siblings arrive proves that they run at the same time: run one at a
# time, the first never finishes, and ``wait_for`` turns that deadlock into a failure.


class ConcurrentTool(FakeTool):
    concurrent = True


class Gathering:
    """Lets every caller through once ``parties`` calls have arrived."""

    def __init__(self, parties: int) -> None:
        self.parties, self.arrived, self.complete = parties, [], asyncio.Event()

    async def arrive(self, name: str) -> None:
        self.arrived.append(name)
        if len(self.arrived) == self.parties:
            self.complete.set()
        await self.complete.wait()


def calls(*specs: str) -> list[ToolCallBlock]:
    """``"a:read"`` is call ``a`` to ``read``."""
    return [ToolCallBlock(*spec.split(":")) for spec in specs]


def tool_agent(response_calls, tools, *, hooks=(), then=([Done(assistant())],)):
    return make_agent(ScriptedProvider([[Done(assistant(calls=response_calls))], *then]), tools=tools, hooks=hooks)


def tool_events(events) -> list[tuple[str, str]]:
    return [
        ("started" if isinstance(event, ToolStarted) else "finished", event.tool_call_id)
        for event in events
        if isinstance(event, (ToolStarted, ToolFinished))
    ]


async def committed_results(agent) -> list[tuple[str, str, bool]]:
    rows = await agent.store.load("session")
    return [
        (row.message.tool_call_id, row.message.content[0].text, row.message.is_error)
        for row in rows
        if row.kind == "tool_result"
    ]


@pytest.mark.parametrize("name", ["web_search", "x_search", "web_fetch"])
async def test_each_proxied_read_only_hosted_tool_is_concurrent(name):
    tool = HostedTool(hosted_tool_spec(name), lambda: ENDPOINT)

    assert tool.concurrent is True


async def test_proxied_hosted_calls_run_concurrently_and_commit_in_call_order(monkeypatch):
    """A response's proxied hosted calls overlap, while durable results follow response call order."""
    gathering, finished = Gathering(3), []

    async def gateway_call(endpoint, client, tool, arguments):
        query = arguments["query"]
        await gathering.arrive(query)
        if query == "q1":
            while len(finished) < 2:
                await asyncio.sleep(0)
        finished.append(query)
        return HostedResult(
            HostedRecord(status="completed"),
            ProxyExecution(ORIGIN, "src_executor01", "metered"),
        )

    monkeypatch.setattr("modules.agents.vibey.tools._gateway_call", gateway_call)
    hosted = HostedTool(hosted_tool_spec("web_search"), lambda: ENDPOINT)
    agent = tool_agent(
        [
            ToolCallBlock("a", "web_search", {"query": "q1"}),
            ToolCallBlock("b", "web_search", {"query": "q2"}),
            ToolCallBlock("c", "web_search", {"query": "q3"}),
        ],
        [hosted],
    )

    await asyncio.wait_for(collect(agent), 5)

    assert finished[-1] == "q1"
    assert [row[0] for row in await committed_results(agent)] == ["a", "b", "c"]


async def test_proxied_hosted_search_and_read_share_a_concurrent_group(monkeypatch):
    """A proxied hosted read-only call may overlap the ordinary concurrent ``read`` tool."""
    gathering = Gathering(2)

    async def gateway_call(endpoint, client, tool, arguments):
        await gathering.arrive("hosted")
        return HostedResult(
            HostedRecord(status="completed"),
            ProxyExecution(ORIGIN, "src_executor01", "metered"),
        )

    async def read(arguments, ctx):
        await gathering.arrive("read")
        return ToolResult((text("read done"),))

    monkeypatch.setattr("modules.agents.vibey.tools._gateway_call", gateway_call)
    hosted = HostedTool(hosted_tool_spec("web_search"), lambda: ENDPOINT)
    agent = tool_agent(
        [
            ToolCallBlock("hosted", "web_search", {"query": "q"}),
            ToolCallBlock("read", "read", {}),
        ],
        [hosted, ConcurrentTool("read", execute=read)],
    )

    events = await asyncio.wait_for(collect(agent), 5)

    assert tool_events(events)[:2] == [("started", "hosted"), ("started", "read")]
    assert [row[0] for row in await committed_results(agent)] == ["hosted", "read"]


async def test_neighbouring_concurrent_calls_start_together_and_commit_in_call_order():
    gathering, finished, others_finished = Gathering(3), [], asyncio.Event()

    async def execute(arguments, ctx):
        await gathering.arrive(ctx.tool_call_id)
        if ctx.tool_call_id == "a":
            await others_finished.wait()  # the first call finishes last
        finished.append(ctx.tool_call_id)
        if len(finished) == 2:
            others_finished.set()
        return ToolResult((text(f"{ctx.tool_call_id} done"),))

    tools = [ConcurrentTool("read", execute=execute), ConcurrentTool("bash", execute=execute)]
    agent = tool_agent(calls("a:read", "b:read", "c:bash"), tools)
    events = await asyncio.wait_for(collect(agent), 5)

    assert finished[-1] == "a"
    assert tool_events(events) == [
        ("started", "a"), ("started", "b"), ("started", "c"),
        ("finished", "a"), ("finished", "b"), ("finished", "c"),
    ]
    assert [event.seq for event in events] == list(range(len(events)))
    assert await committed_results(agent) == [("a", "a done", False), ("b", "b done", False), ("c", "c done", False)]
    assert events[-1].reason == "completed"


async def test_an_exclusive_call_starts_after_the_calls_before_it_and_holds_the_calls_after_it():
    gathering, running, seen = Gathering(2), set(), {}

    async def execute(arguments, ctx):
        seen[ctx.tool_call_id] = set(running)  # what was still running when this call started
        running.add(ctx.tool_call_id)
        if ctx.tool_call_id in {"r1", "r2"}:
            await gathering.arrive(ctx.tool_call_id)
        running.discard(ctx.tool_call_id)
        return ToolResult((text(ctx.tool_call_id),))

    tools = [ConcurrentTool("read", execute=execute), FakeTool("edit", execute=execute), FakeTool("write", execute=execute)]
    agent = tool_agent(calls("r1:read", "r2:read", "e:edit", "r3:read", "w1:write", "w2:write"), tools)
    events = await asyncio.wait_for(collect(agent), 5)

    # The groups are [r1, r2], [e], [r3], [w1], [w2]; each starts after the one before it has committed.
    assert tool_events(events) == [
        ("started", "r1"), ("started", "r2"), ("finished", "r1"), ("finished", "r2"),
        ("started", "e"), ("finished", "e"),
        ("started", "r3"), ("finished", "r3"),
        ("started", "w1"), ("finished", "w1"),
        ("started", "w2"), ("finished", "w2"),
    ]
    assert {name: seen[name] for name in ("e", "r3", "w1", "w2")} == {"e": set(), "r3": set(), "w1": set(), "w2": set()}


async def test_a_groups_gates_run_before_it_starts_and_each_decides_only_its_call():
    gathering, gates = Gathering(2), []

    class Gate(Hooks):
        async def before_tool(self, call, ctx):
            gates.append((call.id, list(gathering.arrived)))
            return {"b": Deny("denied"), "c": AlterArgs({"altered": True}), "d": End()}.get(call.id)

    async def execute(arguments, ctx):
        await gathering.arrive(ctx.tool_call_id)
        return ToolResult((text(f"{ctx.tool_call_id} {dict(arguments)}"),))

    read, edit = ConcurrentTool("read", execute=execute), FakeTool("edit")
    agent = tool_agent(calls("a:read", "b:read", "c:read", "d:read", "f:read", "e:edit"), [read, edit], hooks=[Gate()])
    events = await asyncio.wait_for(collect(agent), 5)

    # No call had started when a gate ran. The end at d settles d and every later call; a and c, before it in the
    # group, still ran, together.
    assert gates == [("a", []), ("b", []), ("c", []), ("d", [])]
    assert await committed_results(agent) == [
        ("a", "a {}", False),
        ("b", "denied", True),
        ("c", "c {'altered': True}", False),
        ("d", "[skipped by policy]", True),
        ("f", "[skipped by policy]", True),
        ("e", "[skipped by policy]", True),
    ]
    assert [ctx.tool_call_id for _, ctx in read.calls] == ["a", "c"] and edit.calls == []
    assert events[-1].reason == "ended_by_hook"


async def test_an_after_tool_end_lets_the_calls_already_running_commit_their_real_results():
    b_running, release_b, after = asyncio.Event(), asyncio.Event(), []

    class Stop(Hooks):
        async def after_tool(self, call, result, ctx):
            after.append(call.id)
            if call.id == "a":
                await b_running.wait()
                release_b.set()
                return End()
            return AlterResult(replace(result, content=(text(result.content[0].text + " seen"),)))

    async def execute(arguments, ctx):
        if ctx.tool_call_id == "b":
            b_running.set()
            await release_b.wait()
        return ToolResult((text(f"{ctx.tool_call_id} done"),))

    read, edit = ConcurrentTool("read", execute=execute), FakeTool("edit", execute=execute)
    agent = tool_agent(calls("a:read", "b:read", "e:edit"), [read, edit], hooks=[Stop()])
    events = await asyncio.wait_for(collect(agent), 5)

    # b was running when a's hook ended the run: it finishes, passes after_tool, and commits what it did. The edit
    # had not started, so it never runs.
    assert after == ["a", "b"]
    assert await committed_results(agent) == [
        ("a", "a done", False),
        ("b", "b done seen", False),
        ("e", "[skipped by policy]", True),
    ]
    assert edit.calls == []
    assert events[-1].reason == "ended_by_hook"


async def test_a_failing_or_unavailable_call_never_cancels_its_group():
    gathering = Gathering(2)

    async def execute(arguments, ctx):
        await gathering.arrive(ctx.tool_call_id)
        if ctx.tool_call_id == "a":
            raise RuntimeError("a broke")
        return ToolResult((text("b done"),))

    # The unavailable call between a and b runs nothing and does not split their group.
    agent = tool_agent(calls("a:read", "x:missing", "b:read"), [ConcurrentTool("read", execute=execute)])
    events = await asyncio.wait_for(collect(agent), 5)

    assert await committed_results(agent) == [
        ("a", "a broke", True),
        ("x", "Tool missing is not available.", True),
        ("b", "b done", False),
    ]
    assert events[-1].reason == "completed"


async def test_no_call_outlives_its_batch_when_the_run_fails_while_a_group_runs():
    b_running, cancelled = asyncio.Event(), []

    class Store(InMemoryTranscriptStore):
        async def append_tool_result(self, *args, **kwargs):
            raise RuntimeError("the store refused the result")

    async def execute(arguments, ctx):
        if ctx.tool_call_id == "a":
            await b_running.wait()
            return ToolResult((text("a done"),))
        b_running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(ctx.tool_call_id)
            raise

    before = asyncio.all_tasks()
    provider = ScriptedProvider([[Done(assistant(calls=calls("a:read", "b:read")))]])
    agent = make_agent(provider, store=Store(), tools=[ConcurrentTool("read", execute=execute)])
    events = await asyncio.wait_for(collect(agent), 5)

    # a's commit fails while b still runs: the run ends in error only after b was cancelled and awaited.
    assert events[-1].reason == "error" and cancelled == ["b"]
    assert {task for task in asyncio.all_tasks() - before if not task.done()} == set()


async def test_a_terminating_call_ends_the_run_after_its_whole_group_commits():
    gathering = Gathering(2)

    async def execute(arguments, ctx):
        await gathering.arrive(ctx.tool_call_id)
        return ToolResult((text(ctx.tool_call_id),), terminate=ctx.tool_call_id == "a")

    agent = tool_agent(calls("a:read", "b:read"), [ConcurrentTool("read", execute=execute)], then=())
    events = await asyncio.wait_for(collect(agent), 5)

    assert await committed_results(agent) == [("a", "a", False), ("b", "b", False)]
    assert events[-1].reason == "completed" and len(agent.models.provider.requests) == 1


def _image_result(call_id: str, *, completed: bool) -> ToolResultMessage:
    from core.agent_core.messages import HostedResult, ProxyExecution

    if completed:
        record = HostedRecord(status="completed", images=(HostedImage(path="/media/winner.png", mime="image/png"),))
        execution = ProxyExecution(ORIGIN, "src_executor01", "metered", mode="direct")
        return ToolResultMessage(call_id, "image_generate", (text("saved"),), hosted=HostedResult(record, execution))
    record = HostedRecord(status="failed", error="refused", images=())
    return ToolResultMessage(call_id, "image_generate", (text("failed"),), True, hosted=HostedResult(record))


@pytest.mark.parametrize(("ours", "theirs"), [(False, True), (True, False)], ids=["they-saved-it", "they-failed-it"])
async def test_tool_result_settlement_keeps_the_first_committed_image_record(ours, theirs):
    """MH-HOSTED-UI-012: a call instance is settled once, whoever writes (a recovery pass may settle it first), and
    the store keeps that first committed ``image_generate`` row rather than the execution that lost the race."""

    store = InMemoryTranscriptStore()

    async def execute(arguments, ctx):
        # Another writer settles the call while it runs: its result is the one that commits.
        await store.append_tool_result(ctx.session_id, _image_result(ctx.tool_call_id, completed=theirs), details={})
        mine = _image_result(ctx.tool_call_id, completed=ours)
        return ToolResult(mine.content, mine.is_error, hosted=mine.hosted)

    tool = FakeTool("image_generate", execute=execute)
    provider = ScriptedProvider(
        [[Done(assistant("", calls=[ToolCallBlock("call_img", "image_generate", {})]))], [Done(assistant("done"))]]
    )
    events = await collect(make_agent(provider, store=store, tools=[tool]))

    ended = events[-1]
    assert isinstance(ended, RunEnded) and ended.reason == "completed"
    [row] = [entry for entry in await store.load("session") if entry.kind == "tool_result"]
    assert row.message.hosted.record.status == ("completed" if theirs else "failed")


@pytest.mark.parametrize(
    "refused_message",
    [
        replace(assistant("", stop_reason="refusal"), error_message="category: reasoning_extraction"),
        replace(
            assistant(
                "",
                calls=[ToolCallBlock("cut_1", "echo", {"x": 1})],
                stop_reason="refusal",
            ),
            content=(ThinkingBlock("private"), ToolCallBlock("cut_1", "echo", {"x": 1})),
            error_message="category: reasoning_extraction",
        ),
    ],
    ids=["empty-refusal", "thinking-and-truncated-tool-call-refusal"],
)
async def test_conversation_refusal_retries_once_silently_and_logs_outcome(refused_message, caplog):
    import logging

    provider = ScriptedProvider([[Done(refused_message)], [Done(assistant("answered cleanly"))]])
    store = InMemoryTranscriptStore()
    agent = make_agent(provider, store=store, tools=[FakeTool()])

    with caplog.at_level(logging.INFO, logger="core.agent_core.agent.loop"):
        events = await collect(agent)

    assert len(provider.requests) == 2
    assert provider.requests[0].messages == provider.requests[1].messages
    assert events[-1].reason == "completed"
    assert not [event for event in events if isinstance(event, AgentError)]
    rows = await store.load("session")
    responses = [row for row in rows if row.kind == "response"]
    assert len(responses) == 1 and responses[0].message.stop_reason == "stop"
    assert any("Model refused a request; sending it once more" in r.getMessage() for r in caplog.records)
    assert any("Model refusal retry answered" in r.getMessage() for r in caplog.records)


async def test_conversation_refusal_retries_at_most_once_and_does_not_retry_after_visible_text(caplog):
    import logging

    refusal = replace(assistant("", stop_reason="refusal"), error_message="category: cyber")
    provider = ScriptedProvider([[Done(refusal)], [Done(refusal)], [Done(refusal)]])
    agent = make_agent(provider)

    with caplog.at_level(logging.INFO, logger="core.agent_core.agent.loop"):
        events = await collect(agent)

    assert len(provider.requests) == 3
    assert user_texts(provider.requests[0]) == user_texts(provider.requests[1]) == ["hello"]
    assert user_texts(provider.requests[2]) == ["[A message was left out here: the provider refused to answer it.]"]
    assert events[-1].reason == "error"
    assert [e.kind for e in events if isinstance(e, AgentError)] == ["refusal"]
    assert any("Model refusal retry refused again" in r.getMessage() for r in caplog.records)

    # Once visible text has already streamed, never silently resend the request.
    partial_refusal = assistant("I started replying", stop_reason="refusal")
    provider2 = ScriptedProvider([[TextDelta(0, "I started replying"), Done(partial_refusal)]])
    events2 = await collect(make_agent(provider2))
    assert len(provider2.requests) == 1
    assert events2[-1].reason == "completed"


async def test_refusal_repair_survives_answer_and_reload_without_changing_original():
    refused = Done(assistant("", stop_reason="refusal"))
    store = InMemoryTranscriptStore()
    await store.consume_input("session", "previous", user("previous"))
    await store.append_response("session", assistant("accepted"), final=True)
    provider = ScriptedProvider([[refused], [refused], [Done(assistant("back"))], [Done(assistant("next"))]])
    events = await collect(make_agent(provider, store=store), value="unanswered")
    assert events[-1].reason == "completed"
    assert not [event for event in events if isinstance(event, AgentError)]
    await collect(make_agent(provider, store=store), row_id="different", value="new question", turn_id="next")
    original, repeat, healed, later = [request.messages for request in provider.requests]
    assert original == repeat
    assert healed[:2] == later[:2] == original[:2]
    assert "unanswered" not in repr((healed, later))
    assert healed[2] == later[2] == user("[A message was left out here: the provider refused to answer it.]")
    assert later[-1] == user("new question")
    rows = await store.load("session")
    assert next(row.message for row in rows if row.row_id == "input") == user("unanswered")


@pytest.mark.parametrize("join", ["steer", "follow_up"])
async def test_single_refusal_with_waiting_input_does_not_cost_a_message_on_restart(join):
    async def first(request, cancel):
        assert await getattr(agent, join)(input_row("waiting", "also this"))
        yield Done(assistant("", stop_reason="refusal"))

    provider = ScriptedProvider([first, [ProviderError("server", "unavailable", False)], [Done(assistant("ok"))]])
    agent = make_agent(provider)
    events = await collect(agent)
    assert events[-1].reason == "error"
    await collect(make_agent(provider, store=agent.store), row_id="new", value="now", turn_id="next")
    assert [user_texts(request) for request in provider.requests] == [
        ["hello"], ["hello", "also this"], ["hello", "also this", "now"],
    ]


@pytest.mark.parametrize("source", ["harness", "user", "unknown"])
async def test_refusal_mixed_facts_and_an_earlier_unconfirmed_refusal_preserve_the_later_question(source):
    store = InMemoryTranscriptStore()
    await store.consume_input("session", "early", user("first words"))
    row = store.rows["session"][0]
    facts = {"input_type": source}
    if source == "unknown":
        facts = {"input_type": "harness", "im_origin": {"platform": "slack", "role": "member"}}
    store.rows["session"][0] = replace(row, payload=facts)
    if source == "user":
        # The first silent refusal could not retry because another input was waiting.
        await store.append_response("session", replace(assistant("", stop_reason="refusal"), refusal_omitted=()), final=False)
    refused = Done(assistant("", stop_reason="refusal"))
    provider = ScriptedProvider([[refused], [refused], [Done(assistant("answered"))]])
    events = await collect(make_agent(provider, store=store), "second", "later question")
    assert events[-1].reason == "completed"
    assert len(provider.requests) == 3
    marker = "[A message was left out here: the provider refused to answer it.]"
    assert user_texts(provider.requests[2]) == [marker, marker if source == "unknown" else "later question"]
    notice = (await store.load("session"))[-1].message.refusal_notice
    assert (notice is None) == (source == "harness")
    if notice:
        assert notice.message_id == "early" and notice.plural == (source == "unknown")


@pytest.mark.parametrize("end", ["blank", "transport"])
async def test_refusal_omission_is_reported_even_when_the_changed_request_never_replies(end):
    refused = Done(assistant("", stop_reason="refusal"))
    terminal = Done(assistant("")) if end == "blank" else ProviderError("server", "offline", False)
    provider = ScriptedProvider([[refused], [refused], [terminal]])
    agent = make_agent(provider, speaks_by_send=True)
    events = await collect(agent)
    assert len(provider.requests) == 3
    assert events[-1].reason == ("completed" if end == "blank" else "error")
    rows = await agent.store.load("session")
    notices = [r.message.refusal_notice for r in rows if r.kind == "response" and r.message.refusal_notice]
    if getattr(events[-1], "refusal_notice", None):
        row_id, notice = events[-1].refusal_notice
        assert rows[1].row_id == row_id
        notices.append(notice)
    assert [n.message_id for n in notices] == ["input"]


async def test_refusal_after_a_blank_stop_does_not_replace_the_accepted_send_result():
    store = InMemoryTranscriptStore()
    await store.consume_input("session", "prior", user("prior"))
    await store.append_response("session", assistant(calls=[ToolCallBlock("a", "send")]), final=False)
    await store.append_tool_result("session", ToolResultMessage("a", "send", (text("delivered"),)), details={})
    await store.append_response("session", assistant(""), final=True)
    refused = Done(assistant("", stop_reason="refusal"))
    provider = ScriptedProvider([[refused], [refused], [Done(assistant("done"))]])
    await collect(make_agent(provider, store=store), value="next input")
    changed = provider.requests[2].messages
    assert "delivered" in repr(changed) and "next input" not in repr(changed)


@pytest.mark.parametrize("arrival", [None, "steer", "follow_up", "unknown"])
async def test_outside_only_refusal_ends_quietly_but_new_input_still_gets_its_own_request(arrival):
    class WithSender(InMemoryTranscriptStore):
        async def consume_input(self, session_id, message_id, message):
            row = await super().consume_input(session_id, message_id, message)
            if message_id == "outside":
                origin = {"platform": "slack", "role": "member"}
                if arrival != "unknown":
                    origin["sender_id"] = "sender"
                row = self.rows[session_id][-1] = replace(row, payload={"im_origin": origin})
            return row

    store = WithSender()
    refused = Done(assistant("", stop_reason="refusal"))

    async def second(request, cancel):
        if arrival in ("steer", "follow_up"):
            assert await getattr(agent, arrival)(input_row("mine", "my question"))
        yield refused

    provider = ScriptedProvider([[refused], second, [Done(assistant("answered"))]])
    agent = make_agent(provider, store=store)
    events = await collect(agent, "outside", "outside words")
    assert events[-1].reason == "completed"
    assert len(provider.requests) == 2 + int(bool(arrival))
    if arrival == "unknown":
        assert user_texts(provider.requests[2]) == ["[A message was left out here: the provider refused to answer it.]"]
        return
    if not arrival:
        await collect(agent, "mine", "my question", "next")
    assert user_texts(provider.requests[2]) == [
        "[A message was left out here: the provider refused to answer it.]", "my question",
    ]
    decision = (await store.load("session"))[1].message
    assert decision.refusal_quiet and decision.refusal_notice.message_id == "outside"
    assert decision.refusal_notice.who == "slack"
    assert not any(isinstance(e, AgentError) for e in events)


async def test_recovery_does_not_swallow_a_steer_waiting_on_the_second_refusal():
    async def second(request, cancel):
        assert await agent.steer(input_row("waiting", "still waiting"))
        yield refused

    refused = Done(assistant("", stop_reason="refusal"))
    provider = ScriptedProvider([[refused], second, [refused]])
    agent = make_agent(provider)
    events = await collect(agent)
    assert events[-1].reason == "error"
    assert len(provider.requests) == 3
    assert "still waiting" not in repr(provider.requests)
    assert [item.message_id for item in await agent.take_pending_inputs()] == ["waiting"]
    rows = await agent.store.load("session")
    assert rows[-1].message.refusal_notice.message_id == "input"
    assert rows[-2].message.refusal_notice is None


@pytest.mark.parametrize("outcome", ["answered", "refused", "transport"])
async def test_refusal_with_tool_result_tries_the_persons_input_first_and_never_loops(outcome):
    store = InMemoryTranscriptStore()
    calls = [ToolCallBlock(str(i), "echo") for i in range(5)]
    await store.consume_input("session", "base", user("known"))
    await store.append_response("session", assistant(calls=calls), final=False)
    for i in range(5):
        await store.append_tool_result("session", ToolResultMessage(str(i), "echo", (text(f"result {i}"),)), details={})
        if i == 2:
            # Two late settlements. Their call ids, not their position after this answer, own them.
            await store.append_response("session", assistant("accepted"), final=True)
    refused = Done(assistant("", stop_reason="refusal"))
    last = {"refused": refused, "answered": Done(assistant("recovered")),
            "transport": ProviderError("server", "unavailable", True)}[outcome]
    provider = ScriptedProvider([[refused], [refused], [last]])
    events = await collect(make_agent(provider, store=store, speaks_by_send=True), value="my question")
    assert events[-1].reason == ("completed" if outcome == "answered" else "error")
    first, repeat, recovery = provider.requests
    assert first.messages == repeat.messages
    assert user_texts(recovery) == ["known", "my question"]
    results = [m for m in recovery.messages if isinstance(m, ToolResultMessage)]
    assert [m.tool_call_id for m in results] == [str(i) for i in range(5)]
    assert [m.content[0].text for m in results] == [
        "result 0", "result 1", "result 2",
        "[A result was left out here: the provider refused to answer it.]",
        "[A result was left out here: the provider refused to answer it.]",
    ]
    rows = await store.load("session")
    projected = project(rows).messages
    assert (user("my question") in projected) == (outcome != "refused")
    assert ("result 3" not in repr(projected)) and "result 3" in repr(rows)
    notices = [r.message.refusal_notice for r in rows if r.kind == "response" and r.message.refusal_notice]
    assert [notice.plural for notice in notices] == ([True] if outcome == "refused" else [])


@pytest.mark.parametrize("later_answer", [False, True])
async def test_only_still_stuck_old_refusals_are_healed_then_stay_healed_on_fork(later_answer):
    store = InMemoryTranscriptStore()
    await store.consume_input("session", "old", user("old words"))
    await store.append_response("session", assistant("", stop_reason="refusal"), final=True)
    if later_answer:
        await store.append_response("session", assistant("old version answered"), final=True)
    provider = ScriptedProvider([[Done(assistant("new answer"))]])
    await collect(make_agent(provider, store=store), value="new question")
    rows = await store.load("session")
    assert (user("old words") in provider.requests[0].messages) == later_answer
    assert project(rows).messages[0] == provider.requests[0].messages[0]
    assert project(rows, fork_point=1).messages == (user("old words"),)
    assert user("old words") not in project(rows, fork_point=2).messages
    assert rows[-1].message.refusal_notice is None


@pytest.mark.parametrize("answer", ["refusal", "effort"])
async def test_refusal_retry_after_transient_error_resets_stale_retry_error(monkeypatch, answer):
    """A refusal arriving after a transient retry resets retry_error instead of expiring into the old error."""
    from types import SimpleNamespace

    import core.agent_core.agent.loop as loop_module

    now = [0.0]
    monkeypatch.setattr(loop_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    refusal = replace(assistant("", stop_reason="refusal"), error_message="category: reasoning_extraction")

    async def refuse_after_elapsed(request, cancel):
        # Advance past RetryPolicy.max_elapsed_s before the refusal is returned so a stale
        # retry_error from the earlier server error would trip the deadline guard if not reset.
        now[0] = 200.0
        yield Done(refusal) if answer == "refusal" else _REJECTED

    provider = ScriptedProvider(
        [[ProviderError("server", "upstream 500", True)], refuse_after_elapsed, [Done(assistant("recovered"))]]
    )
    agent = make_agent(
        provider, retry=RetryPolicy(max_retries=1, initial_delay_s=0, max_elapsed_s=120.0), reasoning_effort="high")

    events = await collect(agent)

    assert len(provider.requests) == 3
    assert events[-1].reason == "completed"
    assert not [event for event in events if isinstance(event, AgentError)]


@pytest.mark.parametrize(
    ("name", "arguments", "expected", "is_error"),
    [
        (
            "call_mcp_tool",
            {"path": "a.py"},
            'call_mcp_tool expects {"ServerName": string, "ToolName": string, "Arguments": object}. '
            "ToolName is one of: bash, read.",
            True,
        ),
        (
            "list_resources",
            {"ServerName": "tools"},
            "There are no readable MCP resources here. Use the available tools instead.",
            False,
        ),
        (
            "read_resource",
            {"ServerName": "tools", "Uri": "test://ping"},
            "There is no readable MCP resource here. Use the available tools instead.",
            True,
        ),
        (
            "manage_task",
            {"Action": "list"},
            "Tasks are not managed through manage_task. Use bash with watch=true to run a background command; "
            "it notifies you when it finishes.",
            True,
        ),
    ],
    ids=["malformed-call-mcp-tool", "list-resources", "read-resource", "manage-task"],
)
async def test_agy_client_builtin_calls_get_truthful_guidance(name, arguments, expected, is_error):
    """The Antigravity AGY profile's client built-ins are answered as known client tools, not as missing tools."""
    tools = [FakeTool("bash"), FakeTool("read")]
    call = ToolCallBlock("c1", name, arguments)
    agent = tool_agent([call], tools)

    events = await asyncio.wait_for(collect(agent), 5)

    assert events[-1].reason == "completed"
    assert await committed_results(agent) == [("c1", expected, is_error)]
    assert [tool.calls for tool in tools] == [[], []]


async def test_registered_tool_with_agy_builtin_name_wins():
    tool = FakeTool("list_resources", result=ToolResult((text("real result"),)))
    call = ToolCallBlock("c1", "list_resources", {})
    agent = tool_agent([call], [tool])

    events = await asyncio.wait_for(collect(agent), 5)

    assert events[-1].reason == "completed"
    assert await committed_results(agent) == [("c1", "real result", False)]
    assert len(tool.calls) == 1


async def test_other_unknown_tool_still_reports_not_available():
    call = ToolCallBlock("c1", "no_such_tool", {})
    agent = tool_agent([call], [FakeTool("read")])

    events = await asyncio.wait_for(collect(agent), 5)

    assert events[-1].reason == "completed"
    assert await committed_results(agent) == [("c1", "Tool no_such_tool is not available.", True)]


async def test_manage_task_without_bash_points_to_available_tools():
    call = ToolCallBlock("c1", "manage_task", {"Action": "list"})
    agent = tool_agent([call], [FakeTool("read")])

    events = await asyncio.wait_for(collect(agent), 5)

    assert events[-1].reason == "completed"
    assert await committed_results(agent) == [
        ("c1", "Tasks are not managed through manage_task. Use the available tools instead.", True)
    ]


async def test_malformed_call_mcp_tool_with_no_tools_reports_none():
    call = ToolCallBlock("c1", "call_mcp_tool", {})
    agent = tool_agent([call], [])

    events = await asyncio.wait_for(collect(agent), 5)

    assert events[-1].reason == "completed"
    assert await committed_results(agent) == [
        (
            "c1",
            'call_mcp_tool expects {"ServerName": string, "ToolName": string, "Arguments": object}. '
            "ToolName is one of: none.",
            True,
        )
    ]
