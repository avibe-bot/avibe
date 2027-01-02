"""Vibey adapter → real turn gateway → synthetic strict engine; never a provider proof."""

import asyncio
from dataclasses import replace
import json
import time

import httpx

import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_provider_adapters import _events, _request, _TrackCloseStream
from tests.test_native_responses_gateway import accept, claim, fixture_hub, launch, settle
from tests.test_vibey_agent import engine  # noqa: F401


@pytest.fixture(autouse=True)
def _no_session_of_another_case():
    from core.agent_core.ai import responses_native

    responses_native._parents.clear()


def _why(caplog):
    """Why the Source rests, as the log says it: our own labels alone."""
    return [record.getMessage().partition("reason=")[2].join(("reason=", "")) for record in caplog.records
            if "sends whole conversations" in record.getMessage()]


@pytest.fixture(autouse=True)
def _gateway_log(caplog):
    caplog.set_level("INFO", logger="core.handlers.model_hub.native_gateway")


@pytest.mark.asyncio
async def test_adapter_uses_only_committed_parent_across_real_turn_admissions(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub:
        history = ()
        for i in range(6):
            tid = f"turn_c{i}"
            hop = await launch(hub, claim(engine, "ses_consumer", tid))
            accept(engine, tid)
            ep = selection_from_hop(hop).endpoint
            assert hop["native_responses_grant"] not in repr(ep)
            history += (UserMessage((TextBlock("remember violet" if i == 0 else "which marker?"),)),)
            obs = ThreadObservation("ses_consumer")
            uploads = []
            req = replace(
                _request("openai_responses"),
                endpoint=ep,
                messages=history,
                thread_observation=obs,
                successful_wires=uploads,
            )
            before_us = time.time_ns() // 1000
            adapter = OpenAIResponsesAdapter(gateway=True)
            try:
                events = [e async for e in adapter.stream(req, CancelToken())]
            finally:
                await adapter.aclose()
            assert isinstance(events[-1], Done), events[-1]
            assert events[-1].message.content[0].text == "violet"
            assert obs.attempts[-1]["engine_create_bytes"] > 0
            assert len(uploads) == 1  # the definitively rejected POST on turn 5 was not successful
            assert uploads[0]["body_bytes"] == obs.attempts[-1]["client_body_bytes"]
            assert uploads[0]["source_id"] == ep.source_id
            assert before_us <= uploads[0]["sent_at_us"] <= time.time_ns() // 1000
            assert hop["native_responses_grant"] not in json.dumps(obs.attempts)
            history += (events[-1].message,)
            await settle(engine, hub.controller.model_hub_runtime, tid)
        assert [len(f["input"]) for f in hub.frames] == [1, 1, 1, 1, 1, 9, 1]
        assert [f.get("previous_response_id") for f in hub.frames] == [
            None,
            "resp_1",
            "resp_2",
            "resp_3",
            "resp_4",
            None,
            "resp_6",
        ]
        assert len(hub.sockets) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["idle", "idle, known here", "context_edit", "compaction", "compaction over http"])
async def test_parent_invalidation_hands_back_complete_body_in_same_turn(engine, tmp_path, monkeypatch, boundary):
    from storage.agent_transcript import SQLiteTranscriptStore
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome

    calls = []
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub:
        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            calls.append((source_id, model_id, dict(request), stream, origin))
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
                b'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"full answer"}]}],"usage":{"input_tokens":2,"output_tokens":2}}}\n\n',
            ))

        monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
        history = (UserMessage((TextBlock("remember violet"),)),)
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            first = await launch(hub, claim(engine, "ses_idle", "turn_seed"))
            accept(engine, "turn_seed")
            req = replace(_request("openai_responses"), endpoint=selection_from_hop(first).endpoint,
                          messages=history, thread_observation=ThreadObservation("ses_idle"))
            seed = (await _events(adapter, req))[-1]
            assert isinstance(seed, Done) and seed.message.content[0].text == "violet"
            await settle(engine, hub.controller.model_hub_runtime, "turn_seed")
            if boundary.startswith("idle"):
                loop = asyncio.get_running_loop()
                clock = loop.time
                monkeypatch.setattr(loop, "time", lambda: clock() + 61)
            if boundary == "idle, known here":
                from core.agent_core.ai import responses_native
                responses_native._parents["ses_idle"].until -= 61
            second = await launch(hub, claim(engine, "ses_idle", "turn_after_idle"))
            accept(engine, "turn_after_idle")
            if not boundary.startswith("idle"):
                # The loop composes/stages context *after* resolving the hop. The old parent
                # must not survive this real transcript event; the Turn still owns its full input.
                await SQLiteTranscriptStore(engine).append_payload(
                    "ses_idle", boundary.removesuffix(" over http"), {"version": 1}, turn_id="turn_after_idle"
                )
            if boundary == "compaction over http":
                # The model writes the summary itself, in requests of the same Session on the hop that is resolved already.
                for _round in range(2):
                    summary = replace(req, endpoint=selection_from_hop(second).endpoint, thread_observation=None)
                    assert isinstance((await _events(adapter, summary))[-1], Done)
                calls.clear()
            observation = ThreadObservation("ses_idle")
            if boundary.startswith("compaction"):
                # The newly composed full history need not even be an append to the old body.
                messages = (UserMessage((TextBlock("compacted context: violet"),)),)
                expected_text = ["compacted context: violet"]
            else:
                messages = (*history, seed.message, UserMessage((TextBlock("what color?"),)))
                expected_text = ["remember violet", "violet", "what color?"]
            req = replace(req, endpoint=selection_from_hop(second).endpoint,
                          thread_observation=observation, messages=messages)
            terminal = (await _events(adapter, req))[-1]
            assert isinstance(terminal, Done), terminal
            if boundary == "idle, known here":
                # Once, on a new connection that the next request builds on; not over HTTP first and there again.
                assert [(a["mode"], a["reason"], a["outcome"]) for a in observation.attempts] == [("create", "parent_rested", "committed")]
                assert not calls and len(hub.sockets) == 2 and len(hub.frames[-1]["input"]) == len(messages)
                assert "previous_response_id" not in hub.frames[-1]
                return
            first_mode = "create" if boundary.startswith("compaction") else "continue"
            assert [a["mode"] for a in observation.attempts] == [first_mode, "direct_full"]
            assert [a["input_items"] for a in observation.attempts] == [1, len(messages)]
            assert len(calls) == len(hub.sockets) == len(hub.frames) == 1
            source, model, body, stream, origin = calls[0]
            assert (source, model, stream, origin) == (req.endpoint.source_id, req.endpoint.model_id, True, "vibey")
            assert "previous_response_id" not in body and "conversation" not in body
            assert [item["content"][0]["text"] for item in body["input"]] == expected_text
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["resolved", "body read", "dialled", "ready", "before the write", "written", "answering"])
async def test_an_ordinary_request_of_the_session_never_ends_its_turn(engine, tmp_path, monkeypatch, moment):
    """A summary, a title, a side question: whenever it comes, the Turn has its answer, at the latest by asking again."""
    from core.handlers.model_hub import native_gateway
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from vibe.model_hub_runtime import native_responses_wire as wire

    asked = []
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub, httpx.AsyncClient() as side:
        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            asked.append(request["input"][0]["content"][0]["text"])
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
                b'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"full answer"}]}],"usage":{"input_tokens":2,"output_tokens":2}}}\n\n',
            ))

        monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
        context = claim(engine, "ses_side", "turn_side")
        hop = await launch(hub, context)
        accept(engine, "turn_side")

        side_requests = []

        async def interrupts():
            if not side_requests:  # A task of its own: the native call that it cuts off must not take it along.
                side_requests.append(asyncio.create_task(side_request()))
                await asyncio.shield(side_requests[0])

        async def side_request():
            body = {"model": hop["runtime_model"], "stream": True, "store": False,
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "side"}]}]}
            reply = await side.post(hop["base_url"] + "/responses", json=body, headers={
                **hop["request_headers"], "Authorization": "Bearer " + hop["token"],
            })
            assert reply.status_code == 200, reply.text

        def around(owner, name, *, after):
            step = getattr(owner, name)

            async def call(*args, **more):
                if not after:
                    await interrupts()
                done = await step(*args, **more)
                if after:
                    await interrupts()
                return done

            monkeypatch.setattr(owner, name, call)

        if moment == "body read":
            read = native_gateway.run_owned_in_thread

            async def reading(function, *args, **more):
                done = await read(function, *args, **more)
                if function is native_gateway._request:
                    await interrupts()
                return done

            monkeypatch.setattr(native_gateway, "run_owned_in_thread", reading)
        elif moment == "dialled":
            around(wire, "dial", after=True)
        elif moment == "ready":
            around(wire, "negotiate", after=True)
        elif moment in ("before the write", "written"):
            around(wire, "submit", after=moment == "written")
        elif moment == "answering":
            observe = wire.observe

            async def observing(work, event_id, ready, parent, emit, check, **more):
                async def shown(event):
                    await emit(event)
                    await interrupts()

                return await observe(work, event_id, ready, parent, shown, check, **more)

            monkeypatch.setattr(wire, "observe", observing)
        else:
            await interrupts()
        adapter = OpenAIResponsesAdapter(gateway=True)
        base = replace(_request("openai_responses"), messages=(UserMessage((TextBlock("main"),)),))
        try:
            for retry in (False, True):
                if retry:  # The loop resolves again before each further attempt.
                    hop = await launch(hub, context)
                last = (await _events(adapter, replace(
                    base, endpoint=selection_from_hop(hop).endpoint,
                    thread_observation=ThreadObservation("ses_side", ordinary_retry=retry),
                )))[-1]
                if isinstance(last, Done):
                    break
                assert (last.kind, last.retryable or last.continuable) == ("network", True), last
        finally:
            await adapter.aclose()
        await asyncio.gather(*side_requests)
        assert isinstance(last, Done), last
        assert "side" in asked and asked.count("main") <= 1 and len(hub.frames) <= 1
        if moment in ("resolved", "body read"):
            assert not retry  # A compaction can outlast the time for retries, so a stale grant needs none.


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_the_loop_compacts_in_the_middle_of_a_turn_and_goes_on(engine, tmp_path, monkeypatch, succeeds):
    """The real loop: a step has its hop, then compacts for longer than a retry may wait, then sends."""
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.agent_core.agent import test_compaction as compaction
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome

    def reply(response_id, output):
        return {"type": "response.completed", "response": {
            "id": response_id, "status": "completed", "output": output, "usage": {"input_tokens": 3, "output_tokens": 1}}}

    def said(words):
        return [{"type": "message", "content": [{"type": "output_text", "text": words}]}]

    over_http, reads = [], []
    summary = compaction.CHECKPOINT if succeeds else "no block"

    async def peer(sock, event):
        reads.append(event)
        if len(reads) > 3:  # The request behind the third read crosses the threshold.
            await sock.close()
            return True
        output = [{"type": "function_call", "id": f"fc_{len(reads)}", "call_id": f"call_{len(reads)}", "name": "read",
                   "arguments": json.dumps({"path": f"f{len(reads)}"})}]
        await sock.send(json.dumps({"type": "native.event", "event_id": event, "event": {
            "type": "response.output_item.added", "output_index": 0, "item": {**output[0], "arguments": ""}}}))
        await sock.send(json.dumps({"type": "native.event", "event_id": event, "event": {
            "type": "response.output_item.done", "output_index": 0, "item": output[0]}}))
        return False  # The fixture completes and commits it.

    async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
        if on_admitted:
            on_admitted()
        compacts = "<context-checkpoint-request>" in json.dumps(request["input"][-1])
        over_http.append("summary" if compacts else "main")
        if compacts:
            later[0] += 130  # ``RetryPolicy`` counts from before the compaction and ends after 120 s.
        words = summary if compacts else "done"
        shown = ({"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "id": "msg"}},
                 {"type": "response.output_text.delta", "output_index": 0, "delta": words},
                 reply(f"http_{len(over_http)}", said(words)))
        return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id),
                                tuple(b"data: " + json.dumps(event).encode() + b"\n\n" for event in shown))

    later, clock = [0.0], time.monotonic
    async with fixture_hub(tmp_path, monkeypatch, mode=peer) as hub:
        monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
        monkeypatch.setattr("core.agent_core.agent.loop.time.monotonic", lambda: clock() + later[0])
        context = claim(engine, "session", "turn_loop")
        first = await launch(hub, context)
        accept(engine, "turn_loop")
        adapter = OpenAIResponsesAdapter(gateway=True)

        class Router:
            hop = first

            async def resolve(self):
                hop, self.hop = self.hop or await launch(hub, context), None
                return replace(selection_from_hop(hop), capabilities=compaction.SELECTION.capabilities)

            def provider_for(self, protocol):
                return adapter

        agent = compaction.make_agent(None, tools=[compaction.sized_reader(6_000, 6_000, 22_000)])
        agent.models = Router()
        try:
            ending = (await compaction.run(agent, row="turn_loop"))[-1]
        finally:
            await adapter.aclose()
    assert (ending.reason, over_http) == ("completed", ["summary"] * (1 if succeeds else 2) + ["main"]), ending
    assert len(reads) == 3


@pytest.mark.asyncio
async def test_a_turn_compacted_in_the_middle_is_finished_while_this_road_is_off(engine, tmp_path, monkeypatch):
    """The summary is written in requests of the same Session on the hop its step had resolved before."""
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from vibe.model_hub_runtime import supervisor as supervisor_module

    asked = []
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub:
        monkeypatch.setattr(supervisor_module, "SEND_ONLY_WHAT_IS_NEW", False)

        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            asked.append([item["content"][0]["text"] for item in request["input"]])
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
                b'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"full answer"}]}],"usage":{"input_tokens":2,"output_tokens":2}}}\n\n',
            ))

        monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            hop = await launch(hub, claim(engine, "ses_compacted", "turn_compacted"))
            accept(engine, "turn_compacted")
            assert "native_responses_grant" not in hop
            request = replace(_request("openai_responses"), endpoint=selection_from_hop(hop).endpoint)
            for words, observation in (("write the summary", None), ("go on", ThreadObservation("ses_compacted"))):
                asking = replace(request, messages=(UserMessage((TextBlock(words),)),), thread_observation=observation)
                assert isinstance((await _events(adapter, asking))[-1], Done)
        finally:
            await adapter.aclose()
        assert asked == [["write the summary"], ["go on"]] and not hub.sockets and not hub.frames


@pytest.mark.parametrize(('mode', 'engine_creates'), [('v1-only', 0), ('invalid_ready', 0), ('reject', 1)])
async def test_unproven_first_route_replays_only_a_proved_unwritten_full_seed(engine, tmp_path, monkeypatch, mode, engine_creates):
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome

    calls = []
    protocol = 'responses.native.v1' if mode == 'v1-only' else 'responses.native.v2'
    async with fixture_hub(tmp_path, monkeypatch, mode=mode, protocol=protocol) as hub:
        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            calls.append(dict(request))
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
                b'data: {"type":"response.completed","response":{"id":"http-only","status":"completed","output":[],"usage":{"input_tokens":2,"output_tokens":0}}}\n\n',
            ))

        monkeypatch.setattr(hub.service.adapter, 'invoke', ordinary)
        hop = await launch(hub, claim(engine, 'ses_trial', 'turn_trial'))
        accept(engine, 'turn_trial')
        obs = ThreadObservation('ses_trial')
        texts = ('early context', 'latest input')
        req = replace(_request('openai_responses'), endpoint=selection_from_hop(hop).endpoint,
                      messages=tuple(UserMessage((TextBlock(t),)) for t in texts), thread_observation=obs)
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            result = (await _events(adapter, req))[-1]
        finally:
            await adapter.aclose()
        assert isinstance(result, Done), result
        assert [a['mode'] for a in obs.attempts] == ['create', 'direct_full']
        assert len(hub.frames) == engine_creates and not hub.gateway._native.pool._entries
        assert hub.offers == [('responses.native.v2',)]
        post, = calls
        assert 'previous_response_id' not in post
        assert [c['text'] for item in post['input'] for c in item['content']] == list(texts)


@pytest.mark.parametrize("mode", ["drop", "embedded", "changed_epoch", "-2-unknown", "wrong-event", "extra",
                                  "free-text", "bad-status", "bool-status", "unknown-code", "extended-refusal"])
async def test_an_answer_that_was_lost_is_asked_for_again_over_http(engine, tmp_path, monkeypatch, caplog, mode):
    """As after a dropped HTTP stream: one more request, whole and ordinary, never a second one on this road."""
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome

    posts = []

    async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
        if on_admitted:
            on_admitted()
        posts.append(dict(request))
        return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
            b'data: {"type":"response.completed","response":{"id":"http-only","status":"completed","output":[],"usage":{"input_tokens":2,"output_tokens":0}}}\n\n',
        ))

    async def peer(sock, event):
        frame = {"type": "native.upstream_error", "event_id": event, "status": 429,
                 "code": "rate_limited", "message": "Upstream rate limit exceeded."}
        if mode in ("-2-unknown", "extended-refusal"):
            frame = {"type": "native.rejected", "event_id": event, "disposition": "unknown"}
            if mode == "extended-refusal":
                frame.update(disposition="not_sent", extra=True)
        else:
            frame.update({"wrong-event": {"event_id": "other-create"}, "extra": {"extra": 1},
                          "free-text": {"message": "untrusted text"}, "bad-status": {"status": 200},
                          "bool-status": {"status": True}, "unknown-code": {"code": "unregistered"}}[mode])
        await sock.send(json.dumps(frame))
        return True

    behavior = mode if mode in ("drop", "embedded", "changed_epoch") else peer
    async with fixture_hub(tmp_path, monkeypatch, mode=behavior) as hub:
        monkeypatch.setattr(hub.service.adapter, "invoke", ordinary)
        hop = await launch(hub, claim(engine, "ses_unknown", "turn_unknown"))
        accept(engine, "turn_unknown")
        obs = ThreadObservation("ses_unknown")
        req = replace(_request("openai_responses"), endpoint=selection_from_hop(hop).endpoint, thread_observation=obs)
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            terminal = [e async for e in adapter.stream(req, CancelToken())][-1]
            assert isinstance(terminal, ProviderError) and (terminal.kind, terminal.continuable) == ("network", True)
            assert len(hub.frames) == len(obs.attempts) == 1 and not posts
            again = ThreadObservation("ses_unknown", ordinary_retry=True)
            answer = [e async for e in adapter.stream(replace(req, thread_observation=again), CancelToken())][-1]
        finally:
            await adapter.aclose()
        assert isinstance(answer, Done), answer
        assert len(posts) == len(hub.frames) == 1 and "previous_response_id" not in posts[0]
        assert [a["mode"] for a in again.attempts] == ["direct_full"]
        assert hub.offers == [('responses.native.v2',)]  # No second handshake or dialect fallback on ambiguity.
        assert obs.attempts[0]["engine_create_bytes"] is None
        assert obs.attempts[0]["outcome"] == "unknown"
        assert 'turn_unknown' not in hub.gateway._native.launches
    assert _why(caplog) == ["reason=unknown why=" + ("closed" if mode == "drop" else "unreadable")] and "untrusted" not in caplog.text


@pytest.mark.parametrize(('status', 'code', 'message', 'health'), [
    (401, 'unauthorized', 'Upstream authentication failed.', 'needs_action'),
    (429, 'rate_limited', 'Upstream rate limit exceeded.', 'cooldown'),
    (503, 'server_error', 'Upstream service error.', 'cooldown'),
    (0, 'incomplete', 'Upstream response incomplete.', None),
])
async def test_received_native_error_keeps_the_text_and_settles_only_future_requests(
    engine, tmp_path, monkeypatch, caplog, status, code, message, health,
):
    async def peer(sock, event):
        for provider in (
            {'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'message', 'id': 'msg'}},
            {'type': 'response.output_text.delta', 'output_index': 0, 'delta': 'partial answer'},
        ):
            await sock.send(json.dumps({'type': 'native.event', 'event_id': event, 'event': provider}))
        await sock.send(json.dumps({'type': 'native.upstream_error', 'event_id': event, 'status': status,
                                    'code': code, 'message': message}))
        return True

    async with fixture_hub(tmp_path, monkeypatch, mode=peer, with_alternate=True) as hub:
        hop = await launch(hub, claim(engine, 'ses_received', 'turn_received'))
        accept(engine, 'turn_received')
        obs = ThreadObservation('ses_received')
        req = replace(_request('openai_responses'), endpoint=selection_from_hop(hop).endpoint,
                      thread_observation=obs, successful_wires=[])
        prior_health = hub.service._source(hub.service.store.load(), req.endpoint.source_id).state_for(req.endpoint.model_id).status
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            events = await _events(adapter, req, CancelToken())
        finally:
            await adapter.aclose()
        error = events[-1]
        assert isinstance(error, ProviderError) and error.message == message and error.status == (status or None)
        # As inside an HTTP stream: the kind decides whether Vibey goes on after the text it has.
        assert not error.retryable and error.partial.content[0].text == 'partial answer'
        assert error.continuable is (code != 'unauthorized'), error
        assert error.partial.error_kind == error.kind
        assert len(hub.frames) == len(obs.attempts) == 1 and not req.successful_wires
        assert obs.attempts[0]['outcome'] == 'upstream_error' and obs.attempts[0]['engine_create_bytes'] is None
        assert 'turn_received' not in hub.gateway._native.launches
        assert _why(caplog) == [f'reason=provider_error why={code}:{status}'] and 'partial answer' not in caplog.text
        assert not hub.gateway._native.pool._entries and hub.service.adapter._transports_idle.is_set()
        assert hub.service._source(hub.service.store.load(), req.endpoint.source_id).state_for(req.endpoint.model_id).status == (health or prior_health)
        if health:
            next_hop = await launch(hub, claim(engine, 'ses_after_received', 'turn_after_received'))
            # Another supported API-key Source may try its own fresh root on a later Turn;
            # issuing its distinct grant neither writes a frame nor replays this call.
            assert next_hop['source_id'] == 'src_ordinary002'
            assert next_hop['native_responses_grant'] != hop['native_responses_grant']
            assert len(hub.frames) == 1 and not hub.gateway._native.pool._entries



@pytest.mark.asyncio
async def test_stop_after_native_text_releases_the_actual_half_open_owner(engine, tmp_path, monkeypatch):
    from core.agent_core.ai.provider import TextDelta

    closed = asyncio.Event()

    async def peer(sock, event_id):
        for event in (
            {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "id": "msg"}},
            {"type": "response.output_text.delta", "output_index": 0, "delta": "already visible"},
        ):
            await sock.send(json.dumps({"type": "native.event", "event_id": event_id, "event": event}))
        await sock.wait_closed()
        closed.set()
        return True

    async with fixture_hub(tmp_path, monkeypatch, mode=peer) as hub:
        session, turn = "ses_stop_partial", "turn_stop_partial"
        hop = await launch(hub, claim(engine, session, turn))
        accept(engine, turn)
        service, native = hub.service, hub.gateway._native
        source = service.store.load().sources[0]
        recovery = service.recovery
        now = recovery.monotonic()
        assert recovery.failed(source, "network", model_id=source.models[0].id, generation=0)[1]
        monkeypatch.setattr(recovery, "monotonic", lambda: now + 3600)
        req = replace(_request("openai_responses"), endpoint=selection_from_hop(hop).endpoint,
                      thread_observation=ThreadObservation(session), successful_wires=[])
        cancel = CancelToken()
        owned_tasks = []
        terminal = None
        adapter = OpenAIResponsesAdapter(gateway=True)
        try:
            async for event in adapter.stream(req, cancel):
                if isinstance(event, TextDelta):
                    assert event.delta == "already visible" and not cancel.cancelled
                    entry = native.pool._entries[session]
                    owned_tasks.extend((entry.holder, entry.disconnect))
                    assert service.adapter._engine_admission.leases and recovery.annotations(service.store.load())[source.id, source.models[0].id].in_flight
                    cancel.cancel("explicit Stop")
                terminal = event
            assert isinstance(terminal, ProviderError) and terminal.kind == "aborted" and len(owned_tasks) == 2
            await asyncio.wait_for(closed.wait(), 2)
            # A test timeout must not cancel the very tasks whose termination is under test.
            done, pending = await asyncio.wait(owned_tasks, timeout=2)
            assert len(done) == 2 and not pending
            assert session not in native.pending and session not in native.pool._entries
            assert turn not in hub.gateway._turn_requests and service.adapter._transports_idle.is_set()
            assert not service.adapter._engine_admission.leases and not recovery.annotations(service.store.load())[source.id, source.models[0].id].in_flight
            assert len(hub.frames) == len(req.thread_observation.attempts) == 1 and not req.successful_wires
            assert not native.resting  # A person's Stop is no fault of the Source.
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
async def test_blocked_create_upload_expires_ambiguous_and_releases_half_open_claim(engine, tmp_path, monkeypatch):
    from websockets.asyncio.client import ClientConnection
    from tests.test_native_responses_gateway import exchange

    import aiohttp

    received = asyncio.Event()

    async def peer(sock, event):
        received.set()  # The peer actually saw a frame although its writer hasn't finished draining.
        await sock.wait_closed()
        return True

    async with fixture_hub(tmp_path, monkeypatch, mode=peer) as hub, aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None)
    ) as client:
        session, turn = "ses_upload", "turn_upload"
        hop = await launch(hub, claim(engine, session, turn))
        accept(engine, turn)
        native, service = hub.gateway._native, hub.service
        source = service.store.load().sources[0]
        recovery = service.recovery
        now = recovery.monotonic()
        assert recovery.failed(source, "network", model_id=source.models[0].id, generation=0)[1]
        monkeypatch.setattr(recovery, "monotonic", lambda: now + 3600)
        send = ClientConnection.send

        async def backpressured(socket, *args, **kwargs):
            # Exercise websockets' real drain waiter without megabyte buffers or timing an OS socket fill.
            assert asyncio.current_task() is native.pool._entries[session].holder
            socket.pause_writing()
            await send(socket, *args, **kwargs)

        monkeypatch.setattr(ClientConnection, "send", backpressured)
        loop = asyncio.get_running_loop()
        clock, elapsed = loop.time, 0
        monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
        pending = asyncio.create_task(exchange(client, hop))
        try:
            await asyncio.wait_for(received.wait(), 2)
            assert service.adapter._engine_admission.leases and recovery.annotations(service.store.load())[source.id, source.models[0].id].in_flight
            elapsed += 601
            assert (await asyncio.wait({pending}, timeout=1))[0], "stalled upload still owns the Turn"
            assert await pending == [{"disposition": "unknown"}]
            assert len(hub.frames) == len(hub.sockets) == 1 and not native.pool._entries and not native.pending
            assert turn not in native.launches and turn not in hub.gateway._turn_requests
            assert not service.adapter._engine_admission.leases and service.adapter._transports_idle.is_set()
            assert not recovery.annotations(service.store.load())[source.id, source.models[0].id].in_flight
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("completion", ["same_cycle", "during_join", "detached"])
async def test_native_header_arrival_during_stop_is_closed(engine, tmp_path, monkeypatch, completion):
    from core.agent_core.ai import _common

    monkeypatch.setattr(_common, "CLEANUP_TIMEOUT_S", 0.01)
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        hop = await launch(hub, claim(engine, "ses_race", "turn_race"))
        accept(engine, "turn_race")
        req = replace(
            _request("openai_responses"),
            endpoint=selection_from_hop(hop).endpoint,
            thread_observation=ThreadObservation("ses_race"),
            successful_wires=[],
        )
        cancel = CancelToken()
        started, release = asyncio.Event(), asyncio.Event()
        stream = _TrackCloseStream(b"")

        async def handler(request):
            assert request.url.path.endswith("/responses/native")
            started.set()
            if completion == "same_cycle":
                cancel.cancel("header race")
            else:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if completion == "detached":
                        await release.wait()
            return httpx.Response(200, stream=stream)

        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                task = asyncio.create_task(_events(OpenAIResponsesAdapter(client, gateway=True), req, cancel))
                await asyncio.wait_for(started.wait(), 1)
                cancel.cancel("header race")
                result = await asyncio.wait_for(task, 1)
                assert len(result) == 1 and result[0].kind == "aborted"
                assert not req.successful_wires
                release.set()
                await asyncio.wait_for(stream.closed.wait(), 1)
        finally:
            release.set()
            await stream.aclose()
