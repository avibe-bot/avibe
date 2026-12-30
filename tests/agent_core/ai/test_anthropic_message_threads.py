"""Wire contract: failing the optional create cannot remove context or fail a healthy Turn.

The prompt-cache tests cover a rejected TTL, not rejection of the thread field/beta or suppression
of another speculative request on the same route. Count actual HTTP sends, not adapter attempts.
"""

import json
from dataclasses import replace

import httpx

from core.agent_core.ai.anthropic import AnthropicAdapter
from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.cancel import CancelToken
import pytest

from config.paths import get_state_dir
from core.agent_core.ai.provider import ThreadObservation
from core.agent_core.messages import AssistantMessage, ThinkingBlock, UserMessage, TextBlock
from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS, _breakpoints, _request

BETA = "message-threads-2026-08-12"
UNSUPPORTED = "thread: no account in this group can serve message threads. Send the full conversation without thread."


@pytest.mark.parametrize("result", ["ok", "refused", "uncertain", "output"])
async def test_explicit_thread_refusal_uses_the_authorized_plain_wire_once(result):
    from core.agent_core.ai.anthropic import wire_request

    seen = []
    good = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_parent","usage":{"input_tokens":23000}')

    def handle(wire):
        body = json.loads(wire.content)
        seen.append((body, wire.headers.get("anthropic-beta", "")))
        if body.get("thread", {}).get("type") == "continue":
            if result == "output":
                prefix = good.split('data: {"type":"content_block_stop"', 1)[0]
                error = {"type": "error", "error": {"type": "invalid_request_error", "message": UNSUPPORTED}}
                return httpx.Response(200, text=f"{prefix}data: {json.dumps(error)}\n\n")
            return httpx.Response(400, text=UNSUPPORTED)
        if len(seen) == 3 and result in ("refused", "uncertain"):
            return httpx.Response(400 if result == "refused" else 503, text="private-fixture-detail")
        return httpx.Response(200, text=good)

    first = UserMessage((TextBlock("authorized history " * 3000),))
    latest = UserMessage((TextBlock("latest input"),))
    req = replace(_request(messages=(first,)), thread_observation=ThreadObservation(f"plain-fallback-{result}"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)
        initial = [e async for e in adapter.stream(req, CancelToken())]
        assert isinstance(initial[-1], Done)
        observation = ThreadObservation(req.thread_observation.session_id)
        # A refusal at the end must disappear from both the delta and its full replay, not cost the parent.
        parent = initial[-1].message
        refusal = AssistantMessage((ThinkingBlock("", "opaque"),), parent.origin, "refusal")
        follow = replace(req, messages=(first, parent, latest, refusal), thread_observation=observation)
        events = [e async for e in adapter.stream(follow, CancelToken())]

    assert seen[1][0]["thread"]["type"] == "continue"
    assert all(body["messages"][-1]["role"] == "user" and "latest input" in repr(body["messages"][-1])
               for body, _ in seen[1:])
    assert len(seen) == (2 if result == "output" else 3)
    if result != "output":
        assert seen[-1][0] == wire_request(follow, follow.messages, gateway=False).body
        assert BETA not in seen[-1][1]
        assert observation.attempts[0]["failure"] == "thread_unsupported_request"
    terminals = [e for e in events if isinstance(e, (Done, ProviderError))]
    assert len(terminals) == 1
    if result == "ok":
        assert isinstance(terminals[0], Done)
    else:
        assert isinstance(terminals[0], ProviderError)
        assert terminals[0].pending_input_retry is (result == "refused")
        assert not terminals[0].retryable and not terminals[0].continuable
        assert "private-fixture" not in repr(terminals)
        assert UNSUPPORTED not in repr(terminals)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5-6", "claude-opus-7", "future-relay-model"])
@pytest.mark.parametrize("kind", ["adaptive", "enabled", "disabled"])
@pytest.mark.parametrize("signed", [True, False])
def test_thread_planner_leaves_thinking_to_the_engine(tmp_path, monkeypatch, model, kind, signed):
    """The engine decides block_binding from the model and thinking type; the planner adds no model rule."""
    import time
    from core.agent_core.ai import message_threads as mt
    from core.agent_core.ai._common import WireRequest

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ep = _request(model_id=model, source_id="test-source").endpoint
    block = (
        {"type": "thinking", "thinking": "fixture", "signature": "fixture"}
        if signed else {"type": "text", "text": "ok"}
    )
    history = [
        {"role": "assistant", "content": [block]},
        {"role": "user", "content": "previous"},
    ]
    base = {"model": model, "stream": True, "messages": history, "thinking": {"type": kind}}
    wire = WireRequest("https://fixture.invalid/messages", {}, base)
    route = mt.route_key(ep, True)
    create = mt.prepare(wire, ep, True, None, route, None)
    expected = {"type": kind}
    assert create.mode == "create" and create.wire.body["thinking"] == expected
    answer = {"role": "assistant", "content": "ok"}
    parent = mt.Parent(
        route,
        create.fixed,
        len(history),
        create.history,
        mt.message_digest([answer]),
        "msg_fixture",
        24000,
        time.monotonic() + 60,
    )
    follow = replace(wire, body={**base, "messages": [*history, answer, {"role": "user", "content": "next"}]})
    delta = mt.prepare(follow, ep, True, parent, route, None)
    assert delta.mode == "continue"
    assert delta.wire.body["thinking"] == expected and delta.wire.body["messages"] == follow.body["messages"][-1:]
    assert mt.prepare(follow, ep, True, None, route, "ordinary_replay").wire.body is follow.body
    assert mt.prepare(wire, ep, False, None, route, None).wire.body["thinking"] == base["thinking"] == expected


def test_parent_budget_uses_tokens_for_tools_system_and_appended_tool_result(monkeypatch, tmp_path):
    import time
    from core.agent_core.ai import message_threads as mt
    from core.agent_core.ai._common import WireRequest

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ep = _request(source_id="test-source").endpoint
    route = mt.route_key(ep, True)
    history = [{"role": "user", "content": "prior conversation"}]
    answer = {"role": "assistant", "content": [{"type": "tool_use", "id": "call", "name": "lookup", "input": {}}]}
    wire = WireRequest(
        "https://fixture.invalid/messages",
        {},
        {
            "model": ep.model_id,
            "system": "system instruction " * 600,
            "tools": [
                {"name": "lookup", "description": "lookup description " * 600, "input_schema": {"type": "object"}}
            ],
            "messages": history,
        },
    )
    create = mt.prepare(wire, ep, True, None, route, None)

    def follow(tokens, text, *, mark_result=False):
        parent = mt.Parent(
            route,
            create.fixed,
            1,
            create.history,
            mt.message_digest([answer]),
            "msg_fixture",
            tokens,
            time.monotonic() + 60,
        )
        result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": text}]}
        if mark_result:
            result["content"][0]["cache_control"] = {"type": "ephemeral"}
        return mt.prepare(
            replace(wire, body={**wire.body, "messages": [*history, answer, result]}), ep, True, parent, route, None
        )

    assert follow(36_406, "result " * 400).mode == "continue"
    assert follow(19_999, "ok").reason == "small_parent"
    # At this size the restored system/tools and suffix alone could explain the usage.
    assert follow(20_000, "result " * 400).reason == "restorable_text_risk"
    # 25,761 rendered bytes: exactly 75% of 34,348. Equality is safe to attempt.
    assert follow(34_347, "result " * 400).reason == "restorable_text_risk"
    assert follow(34_348, "result " * 400).mode == "continue"
    wire = replace(wire, body={**wire.body, "system": wire.body["system"] + "x" * 5_000})
    create = mt.prepare(wire, ep, True, None, route, None)
    # 30,761 UTF-8 bytes → 7,691 estimated tokens. Equality is sufficient.
    assert follow(23_072, "result " * 400).reason == "large_static_or_delta"
    assert follow(23_073, "result " * 400).reason == "restorable_text_risk"
    assert follow(36_406, "x" * 13_000).reason == "dense_delta_risk"
    assert follow(36_406, "结果 " * 8_000).reason == "large_static_or_delta"

    # The delta is unsafe, but all history is present in the new create and only the older user mark is removed.
    marker = {"type": "ephemeral"}
    history = [
        {
            "role": "user",
            "content": [
                *({"type": "text", "text": "previous"} for _ in range(20)),
                {"type": "text", "text": "last", "cache_control": marker},
            ],
        }
    ]
    wire = replace(
        wire,
        body={
            **wire.body,
            "messages": history,
            "system": [{"type": "text", "text": wire.body["system"], "cache_control": marker}],
            "tools": [{**wire.body["tools"][0], "cache_control": marker}],
        },
    )
    create = mt.prepare(wire, ep, True, None, route, None)
    assert create.mode == "create"
    attempt = follow(36_406, "x" * 13_000, mark_result=True)
    assert attempt.mode == "create" and attempt.record["reason"] == "full_history_create"
    assert attempt.wire.body["thread"] == {"type": "create"}
    assert len(attempt.wire.body["messages"]) == len(history) + 2
    assert attempt.record["delta_rejection"] == "dense_delta_risk"


@pytest.mark.parametrize("coded", [False, True], ids=["bare-not-found", "thread-not-found"])
async def test_missing_parent_only_costs_one_replay(coded, tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sent = []
    first = UserMessage((TextBlock("old context " * 6000),))
    follow = UserMessage((TextBlock("next"),))
    req = _request(messages=(first,), tools=(), source_id="missing-parent-route")

    def handle(wire):
        body = json.loads(wire.content)
        thread = body.get("thread", {})
        sent.append((thread, len(body["messages"]), BETA in wire.headers.get("anthropic-beta", "")))
        if thread.get("previous_message_id") == "msg_1":
            error = {"type": "not_found_error"}
            if coded:
                error["details"] = {"error_code": "thread_not_found"}
            return httpx.Response(400, json={"error": error})
        text = SUCCESS.replace('"usage":{"input_tokens":1}', f'"id":"msg_{len(sent)}","usage":{{"input_tokens":22000}}')
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)

        async def send(session, messages):
            obs = ThreadObservation(session)
            request = replace(req, messages=messages, thread_observation=obs)
            events = [event async for event in adapter.stream(request, CancelToken())]
            assert isinstance(events[-1], Done)
            return events[-1].message, obs.attempts

        a, _ = await send("a", (first,))
        b, _ = await send("b", (first,))
        history = (first, a, follow)
        recovered, attempts = await send("a", history)
        assert len(attempts) == 2
        assert attempts[0]["failure"] == "http_400" and attempts[0]["error_type"] == "not_found_error"
        assert attempts[0].get("error_code") == ("thread_not_found" if coded else None)
        assert attempts[1]["ordinary_baseline_bytes"] == 0
        await send("b", (first, b, follow))
        await send("a", (*history, recovered, follow))
    assert sent == [
        ({"type": "create"}, 1, True),
        ({"type": "create"}, 1, True),
        ({"type": "continue", "previous_message_id": "msg_1"}, 1, True),
        ({"type": "create"}, 3, True),
        ({"type": "continue", "previous_message_id": "msg_2"}, 1, True),
        ({"type": "continue", "previous_message_id": "msg_4"}, 1, True),
    ]


async def test_five_creation_lock_failures_each_rebuild_the_parent(tmp_path, monkeypatch):
    from tests.agent_core.ai import test_hosted_pause_turn as pause

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    first = UserMessage((TextBlock("old context " * 6000),))
    follow = UserMessage((TextBlock("next"),))
    req = _request(messages=(first,), tools=(), source_id=pause.SOURCE, model_id=pause.MODEL)
    sent = []

    def handle(wire):
        sent.append(json.loads(wire.content))
        if len(sent) in (1, 4, 7, 10, 13):
            return httpx.Response(409, json=pause._PIN_UNAVAILABLE)
        text = SUCCESS.replace('"usage":{"input_tokens":1}', f'"id":"msg_{len(sent)}","usage":{{"input_tokens":22000}}')
        return httpx.Response(200, headers=pause._served(), text=text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client, gateway=True)
        for i in range(5):
            session = f"creation-lock-{i}"
            obs = ThreadObservation(session)
            request = replace(req, thread_observation=obs)
            events = [event async for event in adapter.stream(request, CancelToken())]
            assert isinstance(events[-1], Done)
            assert len(obs.attempts) == 2
            assert obs.attempts[0]["failure"] == "pin_unavailable"
            assert obs.attempts[1]["binding"] == "bound"
            assert obs.attempts[1]["ordinary_baseline_bytes"] == 0
            request = replace(req, messages=(first, events[-1].message, follow), thread_observation=ThreadObservation(session))
            assert isinstance([event async for event in adapter.stream(request, CancelToken())][-1], Done)
            failed, replacement, next_turn = sent[3*i : 3*i + 3]
            assert failed == replacement and replacement["thread"] == {"type": "create"}
            assert next_turn["thread"] == {"type": "continue", "previous_message_id": f"msg_{3*i + 2}"}
            assert len(next_turn["messages"]) == 1


async def test_creation_replacement_does_not_loop_on_a_second_lock_failure(tmp_path, monkeypatch):
    from core.agent_core.ai.provider import ProviderError
    from tests.agent_core.ai import test_hosted_pause_turn as pause

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    request = replace(pause._request(), tools=(), thread_observation=ThreadObservation("second-lock"))
    sends = []

    def handle(wire):
        sends.append(wire.content)
        return httpx.Response(409, json=pause._PIN_UNAVAILABLE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client, gateway=True)
        events = [event async for event in adapter.stream(request, CancelToken())]
    assert len(sends) == 2 and sends[0] == sends[1]
    assert isinstance(events[-1], ProviderError) and events[-1].refusal.kind == "pin_unavailable"


async def test_create_format_rejection_replays_once_without_remembering_route():
    sent = []

    def handle(wire):
        body = json.loads(wire.content)
        betas = set(wire.headers.get("anthropic-beta", "").split(","))
        sent.append((body, betas))
        if "thread" in body or BETA in betas:
            return httpx.Response(400, json={"error": {
                "type": "invalid_request_error", "details": {"error_code": "thread_unsupported_request"},
            }})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=SUCCESS)

    request = _request(provider="third-party", source_id="test-source")
    request = replace(
        request,
        thread_observation=ThreadObservation("one"),
        endpoint=replace(request.endpoint, request_headers={"anthropic-beta": "keep-me"}),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)
        for _ in range(2):
            events = [event async for event in adapter.stream(request, CancelToken())]
            assert isinstance(events[-1], Done)
    assert len(sent) == 4  # Each request tries create, then replays as ordinary full.
    (create, create_betas), (full, full_betas), next_create, next_full = sent
    assert next_create == (create, create_betas) and next_full == (full, full_betas)
    assert create.pop("thread") == {"type": "create"}
    assert create_betas == full_betas | {BETA} and full_betas == {"keep-me"}
    assert create["system"] == full["system"] and create["tools"] == full["tools"]
    assert len(create["messages"]) == len(full["messages"]) == 3
    assert len(_breakpoints(create)) == 3 and len(_breakpoints(full)) == 4
    assert "thread" not in full and next_full == (full, full_betas)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "low",
        "missing",
        "early_tool",
        "unknown",
        "fork",
        "edit",
        "model",
        "account",
        "expired",
        "disabled",
        "large_delta",
        "small_parent",
        "breakdown_only",
        "unknown_server_block",
        "oversize_id",
        "duplicate_start",
        "citation",
        "late_delta",
        "unclosed",
        "initial_content",
        "upstream_fallback",
        "thread_400",
    ],
)
async def test_continuation_admission_and_full_recovery(case, monkeypatch, tmp_path):
    import time

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    clock = time.monotonic
    seen = []
    good = SUCCESS.replace(
        '"usage":{"input_tokens":1}', '"id":"msg_parent","usage":{"input_tokens":20,"cache_read_input_tokens":22000}'
    )

    def handle(wire):
        body = json.loads(wire.content)
        seen.append(body)
        text = good
        if len(seen) == 1 and case in ("duplicate_start", "unknown_server_block", "citation", "oversize_id"):
            start, tail = good.split("\n\n", 1)
            if case == "duplicate_start":
                text = start + "\n\n" + good
            if case == "oversize_id":
                text = good.replace("msg_parent", "m" * 300)
            if case == "unknown_server_block":
                extra = 'data: {"type":"content_block_start","index":1,"content_block":{"type":"server_tool_use","name":"code_execution","id":"t","input":{}}}'
                text = start + "\n\n" + extra + "\n\n" + tail
            if case == "citation":
                text = good.replace('"text":""', '"text":"","citations":[{"type":"page_location"}]')
        if len(seen) == 1:
            end = 'data: {"type":"content_block_stop","index":0}\n\n'
            if case == "late_delta":
                text = good.replace(
                    end,
                    end
                    + 'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"late"}}\n\n',
                )
            elif case == "unclosed":
                text = good.replace(end, "")
            elif case == "initial_content":
                text = good.replace(
                    '"id":"msg_parent"', '"id":"msg_parent","content":[{"type":"text","text":"ignored"}]'
                )
            elif case == "upstream_fallback":
                text = good.replace('"output_tokens":1', '"output_tokens":1,"iterations":[{"type":"fallback_message"}]')
        if len(seen) == 1 and case == "small_parent":
            text = good.replace("22000", "500")
        if body.get("thread", {}).get("type") == "continue":
            if case == "breakdown_only":
                text = good.replace(
                    '"cache_read_input_tokens":22000', '"cache_creation":{"ephemeral_1h_input_tokens":22000}'
                )
            if case == "thread_400":
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "type": "invalid_request_error",
                            "code": "not_the_contract",
                            "message": "private fixture",
                            "details": {"error_code": "thread_fingerprint_mismatch"},
                        }
                    },
                )
            if case == "unknown":
                return httpx.Response(404, json={"error": {"details": {"error_code": "thread_not_found"}}})
            if case in ("low", "missing", "early_tool"):
                text = text.replace("22000", "10") if case == "low" else text
                if case == "missing":
                    text = text.replace('"input_tokens":20,"cache_read_input_tokens":22000', '"output_tokens":4')
                if case == "early_tool":
                    text = (
                        'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"x","name":"lost"}}\n\n'
                        + text
                    )
                text = text.replace('"text":"ok"', '"text":"LOST"')
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)

    first = UserMessage((TextBlock("old context " * 6000),))
    latest = UserMessage((TextBlock("next" * (24000 if case == "large_delta" else 1)),))
    req = replace(_request(messages=(first,)), thread_observation=ThreadObservation("root"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)
        initial = [e async for e in adapter.stream(req, CancelToken())]
        assert isinstance(initial[-1], Done)
        if case == "expired":
            monkeypatch.setattr(time, "monotonic", lambda: clock() + 310)
        if case == "disabled":
            path = get_state_dir() / "disable-message-threads"
            path.parent.mkdir(exist_ok=True, parents=True)
            path.touch()
        ep = req.endpoint
        if case == "model":
            ep = replace(ep, model_id="other")
        if case == "account":
            ep = replace(ep, source_identity="rotated")
        obs = ThreadObservation("fork" if case == "fork" else "root")
        request = replace(
            req,
            endpoint=ep,
            messages=(latest if case == "edit" else first, initial[-1].message, latest),
            thread_observation=obs,
        )
        if case == "ok":
            from core.agent_core.ai.preview import preview_wire_request

            before = await preview_wire_request(request, session_id=obs.session_id)
            again = await preview_wire_request(request, session_id=obs.session_id)
            assert before.body == again.body and len(seen) == 1 and not obs.attempts
        result = [e async for e in adapter.stream(request, CancelToken())]
        if case == "ok":
            assert json.loads(before.body) == seen[1]
    assert isinstance(result[-1], Done)
    assert "LOST" not in repr(result) and "lost" not in repr(result)
    if case == "unknown":
        assert obs.attempts[0]["error_code"] == "thread_not_found"
    if case == "thread_400":
        failed, replay = obs.attempts
        assert failed["failure"] == "http_400"
        assert failed["error_code"] == "thread_fingerprint_mismatch"
        assert failed["error_type"] == "invalid_request_error"
        assert "private fixture" not in repr(obs.attempts) and "error_code" not in replay
    if case in ("ok", "breakdown_only", "low", "missing", "early_tool", "unknown", "thread_400"):
        assert seen[1]["thread"] == {"type": "continue", "previous_message_id": "msg_parent"}
        assert "system" not in seen[1] and "tools" not in seen[1] and len(seen[1]["messages"]) == 1
        if case not in ("ok", "breakdown_only"):
            assert len(seen) == 3 and seen[-1]["thread"] == {"type": "create"}
        else:
            assert len(seen) == 2
    else:
        assert len(seen) == 2 and seen[1].get("thread", {}).get("type") != "continue"
    if case not in ("ok", "breakdown_only"):
        assert len(seen[-1]["messages"]) == 3
    if case == "disabled":
        assert "thread" not in seen[-1]
    assert len(obs.attempts) == len(seen) - 1
    if case == "low":
        assert obs.attempts[0]["discarded_usage"]["cache_read_tokens"] == 10
        assert obs.attempts[0]["failure"] == "thread_usage_mismatch"
    assert (
        obs.attempts[0]["full_bytes"] >= len("old context ") * 6000
        if case != "edit"
        else obs.attempts[0]["full_bytes"] > 0
    )


async def test_same_byte_carry_reanchors_then_binds_only_the_new_epoch(monkeypatch, tmp_path):
    from core.agent_core.ai.preview import preview_wire_request

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sends = []

    def handle(wire):
        sends.append(json.loads(wire.content))
        stream = SUCCESS.replace('"usage":{"input_tokens":1}', f'"id":"msg_{len(sends)}","usage":{{"input_tokens":22000}}')
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=stream)

    history = [UserMessage((TextBlock("same input"),))]
    base = _request(messages=tuple(history))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)
        for epoch in ("", "a" * 64, "a" * 64, "a" * 64):
            obs = ThreadObservation("carry-session", carry_projection=epoch)
            req = replace(base, messages=tuple(history), thread_observation=obs)
            preview = await preview_wire_request(req, session_id=obs.session_id)
            events = [event async for event in adapter.stream(req, CancelToken())]
            assert isinstance(events[-1], Done) and json.loads(preview.body) == sends[-1]
            history.extend([events[-1].message, UserMessage((TextBlock("next"),))])
    assert [body.get("thread") for body in sends] == [
        {"type": "create"}, None, {"type": "create"}, {"type": "continue", "previous_message_id": "msg_3"},
    ]


async def test_resume_preserves_overlapping_lookup_windows():
    # Last two marks are close, but only the earlier lookup can reach the warmed first user block.
    from core.agent_core.messages import AssistantMessage, Origin

    def blocks(n):
        return AssistantMessage(
            tuple(TextBlock("item") for _ in range(n)), Origin("anthropic", "anthropic", "claude-test"), "stop"
        )

    user = UserMessage((TextBlock("old history " * 4000),))
    request = replace(
        _request(messages=(user, blocks(14), user, blocks(9), user)), thread_observation=ThreadObservation("resume")
    )
    sent = []

    def handle(wire):
        sent.append(json.loads(wire.content))
        return httpx.Response(200, text=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        events = [e async for e in AnthropicAdapter(client).stream(request, CancelToken())]
    assert isinstance(events[-1], Done)
    assert len(sent) == 1 and "thread" not in sent[0] and len(_breakpoints(sent[0])) == 4
    assert request.thread_observation.attempts[0]["reason"] == "preserve_cache_breakpoints"


@pytest.mark.parametrize("handback", [False, True])
async def test_silence_outlasts_speculative_send_without_replay(monkeypatch, handback):
    import time
    from types import SimpleNamespace
    from core.agent_core.ai import _common
    from core.agent_core.ai.provider import ProviderError

    now = [time.monotonic()]
    monkeypatch.setattr(_common, "time", SimpleNamespace(monotonic=lambda: now[0]))
    seen = []

    def handle(wire):
        seen.append(json.loads(wire.content))
        now[0] += 601
        if handback:
            return httpx.Response(
                409, json={"type": "error", "error": {"type": "model_hub_pin_unavailable", "code": "pin_unavailable"}}
            )
        return httpx.Response(502, json={"error": {"message": "upstream timed out"}})

    request = replace(_request(source_id="src_silent001"), thread_observation=ThreadObservation("silent"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        events = [e async for e in AnthropicAdapter(client, gateway=handback).stream(request, CancelToken())]
    assert len(seen) == 1 and seen[0]["thread"] == {"type": "create"}
    assert isinstance(events[-1], ProviderError) and events[-1].silence_exhausted
    assert not events[-1].retryable and not events[-1].continuable and events[-1].refusal is None


@pytest.mark.parametrize("nested", [False, True])
async def test_image_suffix_uses_ordinary_even_when_wire_is_tiny(nested):
    import time
    from core.agent_core.ai import message_threads as threads
    from core.agent_core.ai._common import WireRequest

    ep = _request().endpoint
    route = threads.route_key(ep, False)
    history = [{"role": "user", "content": "long " * 16000}]
    assistant = {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": "A" * 116}}
    images = [image] * 15
    suffix = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "x", "content": images}] if nested else images,
    }
    wire = WireRequest("https://model.invalid/messages", {}, {"messages": [*history, assistant, suffix]})
    create = threads.prepare(wire, ep, False, None, route, None)
    parent = threads.Parent(
        route,
        create.fixed,
        1,
        threads.message_digest(history),
        threads.message_digest([assistant]),
        "parent",
        22002,
        time.monotonic() + 300,
    )
    assert len(threads.encoded(suffix)) * 3 < parent.tokens
    send = threads.prepare(wire, ep, False, parent, route, None)
    assert (send.mode, send.reason) == ("full", "image_delta") and send.wire.body == wire.body


@pytest.mark.parametrize(
    "caller,expected",
    [
        ({"type": "direct"}, "continue"),
        ({"type": "code_execution_20260120", "tool_id": "srv_1"}, "create"),
        ({"type": "direct", "extra": 1}, "create"),
    ],
)
async def test_client_tool_reply_carries_its_parent_into_next_inner_request(caller, expected):
    from core.agent_core.messages import ToolResultMessage
    from tests.agent_core.ai import test_hosted_pause_turn as pause

    req = _request(
        messages=(UserMessage((TextBlock("history " * 18000),)),), source_id=pause.SOURCE, model_id=pause.MODEL
    )
    ep = replace(req.endpoint, source_identity="tool-account")
    req = replace(req, endpoint=ep, thread_observation=ThreadObservation("tool-parent"))
    call = [
        {
            "type": "content_block_start",
            "content_block": {
                "type": "tool_use",
                "id": "toolu_ordinary",
                "name": "read",
                "input": {},
                "caller": caller,
            },
        },
        {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"path":"a"}'}},
    ]
    first = pause._response(
        pause._thinking(), call, stop_reason="tool_use", input_tokens=54000, output_tokens=17
    ).replace('"message": {"usage"', '"message": {"id":"msg_parent", "usage"')
    seen = []

    def gateway(wire):
        seen.append(json.loads(wire.content))
        return httpx.Response(
            200,
            headers=pause._served(),
            text=first if len(seen) == 1 else SUCCESS.replace('"input_tokens":1', '"input_tokens":54020'),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        initial = [e async for e in AnthropicAdapter(client, gateway=True).stream(req, CancelToken())]
        assert isinstance(initial[-1], Done) and initial[-1].message.stop_reason == "tool_use"
        follow = replace(
            req,
            messages=(
                *req.messages,
                initial[-1].message,
                ToolResultMessage("toolu_ordinary", "read", (TextBlock("found"),)),
            ),
            thread_observation=ThreadObservation("tool-parent"),
        )
        result = [e async for e in AnthropicAdapter(client, gateway=True).stream(follow, CancelToken())]
    assert isinstance(result[-1], Done)
    assert [b["thread"]["type"] for b in seen] == ["create", expected]
    prev = req.thread_observation.attempts[0]
    nxt = follow.thread_observation.attempts[0]
    assert prev["binding"] == ("bound" if expected == "continue" else "unsupported_tool_caller")
    assert nxt["parent_state"] == prev["binding"]


async def test_gateway_ttl_refusal_is_shared_by_live_and_inert_thread_plans():
    from core.agent_core.ai import anthropic
    from core.agent_core.ai.preview import preview_wire_request
    from tests.agent_core.ai.test_anthropic_prompt_cache import ANTHROPIC_REJECTION

    session = "ttl-preview"
    first = UserMessage((TextBlock("old context " * 6000),))
    req = _request(messages=(first,), source_id="src_ttlcheck01")
    ep = replace(req.endpoint, source_identity="ttl-account", via_hub=True)
    req = replace(req, endpoint=ep, thread_observation=ThreadObservation(session))
    inert = replace(ep, base_url="http://request-preview.invalid/vibey/v1", token="auth-unbound")
    good = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_demo","usage":{"cache_read_input_tokens":22000}')
    served = {
        "x-avibe-served-hop": json.dumps(
            {"provider": ep.provider, "api": "anthropic", "source": ep.source_id, "model": ep.model_id}
        )
    }
    sent = []

    def handle(wire):
        sent.append(wire.content)
        if b'"ttl":"1h"' in wire.content:
            return httpx.Response(400, json=ANTHROPIC_REJECTION)
        return httpx.Response(200, headers=served, text=good)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client, gateway=True)

        async def send(request):
            events = [e async for e in adapter.stream(request, CancelToken())]
            assert isinstance(events[-1], Done)
            return events[-1].message

        answer = await send(req)
        assert [b'"ttl":"1h"' in wire for wire in sent] == [True, False]
        assert anthropic.cache_ttl_s(replace(req, endpoint=inert)) == 300
        assert anthropic.cache_ttl_s(replace(req, endpoint=replace(inert, source_identity="other"))) == 3600
        assert anthropic.cache_ttl_s(replace(req, endpoint=replace(ep, via_hub=False))) == 3600
        assert json.loads(sent[-1])["thread"] == {"type": "create"}
        follow = replace(req, messages=(first, answer, UserMessage((TextBlock("next"),))))
        preview = await preview_wire_request(replace(follow, endpoint=inert), gateway=True, session_id=session)
        assert len(sent) == 2 and preview.wire.body["thread"] == {"type": "continue", "previous_message_id": "msg_demo"}
        await send(follow)
        assert len(sent) == 3 and sent[-1] == preview.body


async def test_speculative_create_pin_does_not_authorize_unpinned_pause_followup():
    from tests.agent_core.ai import test_hosted_pause_turn as pause
    from core.agent_core.ai.provider import ProviderError

    req = replace(pause._request(), tools=(), thread_observation=ThreadObservation("pause-test"))

    def reply(number):
        assert number == 1
        return httpx.Response(
            200,
            headers=pause._served(),
            text=pause._response(pause._text("first"), stop_reason="pause_turn", input_tokens=100, output_tokens=1),
        )

    sent, events = await pause._stream(reply, req)
    assert len(sent) == 1 and json.loads(sent[0].content)["thread"] == {"type": "create"}
    assert isinstance(events[-1], ProviderError) and events[-1].message == pause.PAUSE_UNSERVED_MESSAGE
    assert events[-1].partial.content == (TextBlock("first"),)


def test_thread_field_mismatch_disables_threads_for_the_route(tmp_path, monkeypatch):
    import time
    from core.agent_core.ai import message_threads as mt
    from core.agent_core.ai._common import WireRequest
    from core.anthropic_thread_errors import THREAD_FIELDS_DIFFER, thread_error_fields

    message = (
        "thread: these fields differ from the request that created the thread: thinking. "
        "Keep them the same or start a new thread."
    )
    assert thread_error_fields(400, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}})) == {
        "error_type": "invalid_request_error",
        "error_code": THREAD_FIELDS_DIFFER,
    }
    assert thread_error_fields(
        400,
        json.dumps({"error": {"details": {"error_code": THREAD_FIELDS_DIFFER, "upstream_error_type": "invalid_request_error"}}}),
        hub=True,
    ) == {"error_type": "invalid_request_error", "error_code": THREAD_FIELDS_DIFFER}

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(mt, "REFUSED_CONFIGS", set())
    ep = _request(model_id="claude-opus-5-6", source_id="test-source").endpoint
    route = mt.route_key(ep, True)
    history = [
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "fixture", "signature": "fixture"}]},
        {"role": "user", "content": "previous"},
    ]
    wire = WireRequest("https://fixture.invalid/messages", {}, {"model": "claude-opus-5-6", "stream": True, "messages": history, "thinking": {"type": "adaptive"}})
    create = mt.prepare(wire, ep, True, None, route, None)
    assert create.mode == "create"

    assert mt.note_thread_refusal(route, create.fixed) is True
    assert mt.note_thread_refusal(route, create.fixed) is False
    after = mt.prepare(wire, ep, True, None, route, None)
    assert after.mode == "full" and after.reason == "thread_refused"
    assert after.wire.body is wire.body
    answer = {"role": "assistant", "content": "ok"}
    follow = replace(wire, body={**wire.body, "messages": [*history, answer, {"role": "user", "content": "next"}]})
    parent = mt.Parent(
        route,
        create.fixed,
        len(history),
        create.history,
        mt.message_digest([answer]),
        "msg_fixture",
        24000,
        time.monotonic() + 60,
    )
    after_continue = mt.prepare(follow, ep, True, parent, route, None)
    assert after_continue.mode == "full" and after_continue.reason == "thread_refused"
    # A different fixed config (thinking/effort/tools/system) on the same route still uses threads.
    changed = replace(wire, body={**wire.body, "thinking": {"type": "enabled", "budget_tokens": 2048}})
    assert mt.prepare(changed, ep, True, None, route, None).mode == "create"
    # A different route still uses threads.
    other_ep = _request(model_id="claude-opus-5-6", source_id="other-source").endpoint
    other = mt.route_key(other_ep, True)
    assert mt.prepare(wire, other_ep, True, None, other, None).mode == "create"


async def test_thread_fields_differ_switches_route_to_full_requests(tmp_path, monkeypatch):
    from core.agent_core.ai import message_threads as mt

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(mt, "REFUSED_CONFIGS", set())
    seen: list[dict] = []
    good = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_parent","usage":{"input_tokens":23000}')
    refusal = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "thread: these fields differ from the request that created the thread: thinking. Keep them the same or start a new thread.",
        },
    }

    def handle(wire):
        body = json.loads(wire.content)
        seen.append(body)
        if body.get("thread", {}).get("type") == "continue":
            return httpx.Response(400, json=refusal)
        return httpx.Response(200, text=good)

    first = UserMessage((TextBlock("authorized history " * 3000),))
    latest = UserMessage((TextBlock("latest input"),))
    req = replace(_request(messages=(first,)), thread_observation=ThreadObservation("fields-differ"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = AnthropicAdapter(client)
        initial = [event async for event in adapter.stream(req, CancelToken())]
        assert isinstance(initial[-1], Done), initial[-1]
        observation = ThreadObservation("fields-differ")
        follow = replace(req, messages=(first, initial[-1].message, latest), thread_observation=observation)
        events = [event async for event in adapter.stream(follow, CancelToken())]
        assert isinstance(events[-1], Done), events[-1]
        third = replace(follow, messages=(*follow.messages, events[-1].message, UserMessage((TextBlock("after"),))), thread_observation=ThreadObservation("fields-differ-2"))
        events2 = [event async for event in adapter.stream(third, CancelToken())]
        assert isinstance(events2[-1], Done), events2[-1]
    assert [body.get("thread", {}).get("type") for body in seen] == ["create", "continue", None, None]
    assert [body.get("model") for body in seen] == [req.endpoint.model_id] * 4
