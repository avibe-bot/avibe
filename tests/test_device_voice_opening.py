"""Signed managed admission through Vibey, local evidence, Web publication and device drain."""
from __future__ import annotations

import hashlib
import json
import os
from time import perf_counter

import aiohttp
import httpx
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, UserMessage
from core.agent_core.tools.read import ReadTool
from core.bots import BotService
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from modules.agents.vibey.models import registry_providers
from storage import message_deliveries as ledger
from storage.models import message_deliveries, messages
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window
from tests.test_device_idle_link_e2e import (
    expect_badge, expect_notification, idle_hello, no_wire, playback, ready, wake,
)
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


@pytest.mark.parametrize("question,record,answer,effort", [
    ("看我今天的 todo？", "today.md", "今天要把分镜发给小林。", "medium"),
    ("视频剪得怎么样了？", "editing.md", "视频粗剪已完成，字幕还没校对。", None),
    ("有没有什么等我的？", "pending.md", "小林在等你确认周五的录音时间。", "medium"),
])
async def test_hardware_opening_wire_and_tool_continuation(device_runtime, monkeypatch, question, record, answer, effort):
    """Script the model and speech providers, not admission, read, publication or playback."""
    from tests import test_device_session_e2e as fixture

    runtime = device_runtime
    # These answers must be spoken as results at any hour. By day a result of more than 12 Chinese
    # characters is announced by a notice instead, and the host's zone decides what "day" is: on a
    # UTC runner two of the three cases changed their road at 08:00. No daytime, so no such hour.
    quiet = runtime.controller.config.runtime
    quiet.voice_hardware_quiet_start = quiet.voice_hardware_quiet_end = "00:00"
    monkeypatch.setattr(fixture, "QUESTION", question)
    with BotService() as bots:
        bots.store.update("main", model="test-model", reasoning_effort="high")
    harness = runtime.harness
    harness.controller.hub_protocol = "openai_responses"
    menu = ("none", "minimal", "low", "medium", "high")
    harness.controller.hub_limits.update(supports_reasoning=True, reasoning_efforts=menu)
    # Use the real adapter for the lookup. Only the command boundary around message.send is fake.
    harness.tools[0] = ReadTool()
    source = runtime.home / record
    source.write_text(answer, encoding="utf-8")
    times = {}
    owner = runtime.controller.device_sessions
    submit, terminal = owner.wakes.submit, owner.after_terminal

    def admitted(*args):
        times["accepted"] = perf_counter()
        return submit(*args)

    def committed(*args):
        times["terminal"] = perf_counter()
        return terminal(*args)

    payloads = []
    handle = harness.agent.handle_message

    async def dispatch(request):
        # The managed controller fixture normally dispatches an unset effort. Give this call an
        # explicit ordinary setting, distinct from the saved high read by the next tool round.
        request.vibe_agent_reasoning_effort = effort
        await handle(request)

    async def gateway(request):
        assert request.url.path == "/vibey/v1/responses"
        payloads.append(json.loads(request.content))
        attempt = len(payloads)
        if attempt == 1:
            times["first_output"] = perf_counter()
            return _call("read", {"path": str(source)})
        if attempt == 2:
            evidence = payloads[-1]["input"][-1]["output"]
            assert evidence == answer
            # Model the tool task outlasting the handoff. The measured total includes this barrier.
            await runtime.release.wait()
            times["answer"] = perf_counter()
            return _call("bash", {"message": evidence})
        assert attempt == 3
        return _stream(
            {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "id": "msg_1"}},
            {"type": "response.output_text.delta", "output_index": 0, "delta": "<silent>Completed.</silent>"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway), trust_env=False) as transport:
        with monkeypatch.context() as scoped:
            scoped.setattr(harness.agent, "handle_message", dispatch)
            scoped.setattr(owner.wakes, "submit", admitted)
            scoped.setattr(owner, "after_terminal", committed)
            scoped.setattr(harness.agent, "_providers", registry_providers(media_loader=None, client=transport))
            rid = await _deliver(runtime, times)
    assert set(times) == {"accepted", "first_output", "handoff", "answer", "terminal", "frame"}
    assert times["accepted"] <= times["first_output"] <= times["answer"] <= times["terminal"] <= times["frame"]
    assert times["accepted"] <= times["handoff"] < times["answer"]
    settled = _pending_window(runtime)["requests"][rid]["settled"]
    print(record, "ms from admission:", {k: round(1000 * (t - times["accepted"]), 1) for k, t in times.items()})
    assert runtime.speech_texts == ["I'll ask Vibey to handle it.", answer]
    assert len(runtime.speech_receipts) == 1
    with runtime.engine.connect() as conn:
        rows = conn.execute(select(messages.c.id, messages.c.type, messages.c.content_text).where(
            messages.c.session_id == runtime.session_id, messages.c.type.in_(("user", "result")),
        ).order_by(messages.c.created_at)).all()
    assert [(r.type, r.content_text) for r in rows] == [("user", question), ("result", answer)]
    assert settled == {rows[-1].id: hashlib.sha256(answer.encode()).hexdigest()}
    assert [p.get("reasoning", {}).get("effort") for p in payloads] == [effort, "high", "high"]
    assert all(p["model"] == "test-model" for p in payloads)
    assert question in json.dumps(payloads[0]["input"], ensure_ascii=False)
    assert payloads[0].get("instructions") == payloads[1].get("instructions")
    assert payloads[0]["input"][:-1] == payloads[1]["input"][:len(payloads[0]["input"]) - 1]
    user = payloads[0]["input"][-1]
    body = user["content"][-1]["text"]
    assert user["role"] == "user" and body.endswith("\n" + question)
    assert body.removesuffix("\n" + question).splitlines()[-1].startswith("For this device question only,")
    assert body.count("one short spoken sentence") == 1 and "[Harness:" not in body
    for payload in payloads[1:]:
        assert payload["input"][len(payloads[0]["input"]) - 1] == user
    assert all(p["tools"] == payloads[0]["tools"] for p in payloads[1:])
    assert {tool.get("name") for tool in payloads[0]["tools"]} >= {"read", "bash"}
    assert answer in json.dumps(payloads[-2]["input"], ensure_ascii=False)
    await _next_web_turn(runtime, question, answer)


async def _next_web_turn(runtime, question, answer):
    harness = runtime.harness
    # Try copying both a display hint and a complete managed admission from the preceding Turn.
    # A new Web row in the very same partner has neither the original Delivery nor its registry claim.
    with runtime.engine.connect() as conn:
        original = conn.execute(select(message_deliveries).where(
            message_deliveries.c.session_id == runtime.session_id)).mappings().one()
    copied = ledger.delivery_admission_context(dict(original))
    with runtime.engine.begin() as conn:
        web = admit_input(conn, InputEnvelope(
            session_id=runtime.session_id, scope_id=None, sender=InputSender("user"), kind="user",
            provenance=InputProvenance(source="web_composer"), dispatch_text="Web follow-up", text="Web follow-up",
            metadata={"input": "voice", "surface_request": copied["surface_request"]}, to_bot=True,
        ), delivery_id=ledger.new_delivery_id(), admission_context=copied).delivery
    harness.provider.scripts.clear()
    harness.provider.scripts.append([Done(assistant("", calls=(ToolCallBlock(
        id="web_1", name="bash", arguments={"message": "Web only."}),)))])
    harness.provider.scripts.append([Done(assistant("<silent>Completed.</silent>"))])
    assert runtime.controller.device_sessions.wakes.submit(runtime.session_id, web["id"])
    await _until(lambda: harness.provider.requests and runtime.session_id not in runtime.controller.session_turns.in_flight,
                 "same-session Web follow-up")
    web, done = harness.provider.requests
    # This controller double supplies no explicit dispatch effort; Session following reads the Bot's high.
    assert web.reasoning_effort is None and done.reasoning_effort == "high"
    assert "one short spoken sentence" not in web.system + done.system
    for request in (web, done):
        voice, followup = [m for m in request.messages if isinstance(m, UserMessage)]
        assert str(voice).count("one short spoken sentence") == 1
        assert "Web follow-up" in str(followup) and "one short spoken sentence" not in str(followup)
    assert answer in str(web.messages) and question in str(web.messages) and "Web follow-up" in str(web.messages)


def _stream(*events):
    end = {"type": "response.completed", "response": {"status": "completed"}}
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          text="".join(f"data: {json.dumps(item)}\n\n" for item in (*events, end)))


def _call(name, args):
    call = {"type": "function_call", "id": f"fc_{name}", "call_id": f"call_{name}", "name": name}
    return _stream(
        {"type": "response.output_item.added", "output_index": 0, "item": {**call, "arguments": ""}},
        {"type": "response.output_item.done", "output_index": 0, "item": {**call, "arguments": json.dumps(args)}},
    )


async def _deliver(runtime, times):
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            rid = await _capture(ws)
            await playback(ws, on_first=lambda: times.update(handoff=perf_counter()))
            await _capture(ws, silent=True)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            runtime.release.set()
            await _until(lambda: "terminal" in times, "terminal write")
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await ready(ws, offer)
            receipt = await playback(ws, notify_id=offer["notify_id"], drain=False,
                                     on_first=lambda: times.update(frame=perf_counter()))
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await ws.send_json(receipt)
            await expect_badge(ws, sid, 0)
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            await no_wire(ws)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await idle_hello(ws, 0)
            await no_wire(ws)
    return rid


async def test_complete_while_listening_uses_silent_recovery_without_second_offer(device_runtime):
    from tests.test_device_idle_link_e2e import SHORT, use_result

    runtime = device_runtime
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            rid = await _capture(ws)
            following = await _drain(ws)
            await _until(runtime.entered.is_set, "first tool")
            runtime.release.set()
            await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight, "fast completion")
            await _capture(ws, silent=True, start=following)
            receipt = await playback(ws, drain=False)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await ws.send_json(receipt)
            following = await ws.receive_json(timeout=8)
            await _capture(ws, silent=True, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            await ws.send_json(end)
            await no_wire(ws)
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]
            first, *rest = runtime.harness.provider.requests
            assert first.reasoning_effort is None and "one short spoken sentence" in str(first.messages)
            assert "one short spoken sentence" not in first.system
            assert all("one short spoken sentence" in str(req.messages) and "one short spoken sentence" not in req.system
                       for req in rest)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as another:
            await idle_hello(another, 0)
            await no_wire(another)

async def test_spoken_question_keeps_refusal_retry_equal_and_does_not_block_web(device_runtime):
    from dataclasses import replace

    from core.agent_input import AgentInputMetadata
    from tests.agent_core.agent.test_loop import make_agent
    from tests.agent_core.fakes import ScriptedProvider, input_row

    refusal = replace(assistant("", stop_reason="refusal"), error_message="category: reasoning_extraction")
    provider = ScriptedProvider([[Done(refusal)]] * 3 + [[Done(assistant("unrelated answer"))]])
    agent = make_agent(provider)
    voice = await device_runtime.harness.agent._render_input(
        device_runtime.session_id, "device question", None, AgentInputMetadata(original_hardware_input=True),
    )
    assert "one short spoken sentence" in str(voice)
    row = replace(input_row("device", "device question"), message=voice)
    _ = [event async for event in agent.run(row, turn_id="a")]
    end = [event async for event in agent.run(input_row("web", "unrelated Web question"), turn_id="b")][-1]
    first, retry, repair, later = provider.requests
    assert first.messages == retry.messages and first.reasoning_effort == retry.reasoning_effort
    assert "device question" not in str(repair.messages) and "device question" not in str(later.messages)
    assert "unrelated Web question" in str(later.messages) and end.reason == "completed"


async def test_spoken_question_preserves_long_anthropic_prefix_after_a_real_read(device_runtime, monkeypatch, tmp_path):
    from dataclasses import replace

    from core.agent_core.ai.anthropic import AnthropicAdapter, threads
    from core.agent_core.harness.cache_metrics import CacheTracker
    from core.agent_core.messages import Usage
    from core.agent_input import AgentInputMetadata
    from tests.agent_core.agent.test_loop import make_agent
    from tests.agent_core.ai import test_hosted_replay as replay
    from tests.agent_core.fakes import SELECTION, FakeModelRouter, input_row

    monkeypatch.setattr(threads, "get_state_dir", lambda: tmp_path)
    (tmp_path / "disable-message-threads").touch()
    record = tmp_path / "editing.txt"
    record.write_text("The rough cut is finished.", encoding="utf-8")
    source = replace(SELECTION.endpoint, model_id="claude-opus-4-6")
    route = replace(SELECTION, endpoint=source, capabilities=replace(SELECTION.capabilities,
        supports_reasoning=True, reasoning_efforts=("low", "medium")))
    bodies, requests = [], []

    def send(request):
        bodies.append(json.loads(request.content))
        events = replay._ANSWERED["anthropic"]
        if len(bodies) == 2:
            events = (
                events[0],
                {"type": "content_block_start", "index": 0,
                 "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "read"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "fixture-signature"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1,
                 "content_block": {"type": "tool_use", "id": "read_1", "name": "read", "input": {"path": str(record)}}},
                {"type": "content_block_stop", "index": 1},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 7}},
                events[-1],
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=replay._sse("anthropic", events))

    voice = await device_runtime.harness.agent._render_input(
        device_runtime.session_id, "How is the edit?", None, AgentInputMetadata(original_hardware_input=True),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
        adapter = AnthropicAdapter(client)

        class Observe:
            async def stream(self, request, cancel):
                requests.append(request)
                async for event in adapter.stream(request, cancel):
                    yield event

        provider = Observe()
        agent = make_agent(provider, tools=[ReadTool()], system="shared", reasoning_effort="medium")
        agent.models = FakeModelRouter(provider, (route,))
        rows = (input_row("warm", " archived" * 120_000),
                replace(input_row("voice", "ignored"), message=voice), input_row("web", "Separate follow-up"))
        for row in rows:
            events = [event async for event in agent.run(row, turn_id=row.message_id)]
            assert events[-1].reason == "completed"
    warm, first, after_tool, web = bodies
    assert all(body["output_config"] == {"effort": "medium"} for body in bodies)

    def text_parts(body):
        # The last cached-message breakpoint can move as a conversation grows.
        return [[{k: v for k, v in block.items() if k != "cache_control"} for block in msg["content"]]
                if isinstance(msg["content"], list) else [{"type": "text", "text": msg["content"]}]
                for msg in body["messages"]]

    prefixes = [text_parts(body) for body in bodies]
    assert prefixes[0] == prefixes[1][:len(prefixes[0])]
    assert prefixes[1] == prefixes[2][:len(prefixes[1])] == prefixes[3][:len(prefixes[1])]
    assert "one short spoken sentence" in str(prefixes[1][-1])
    assert "fixture-signature" in str(after_tool["messages"]) and "fixture-signature" in str(web["messages"])
    assert "The rough cut is finished." in str(after_tool["messages"])
    assert "one short spoken sentence" not in str(prefixes[3][-1])
    tracker = CacheTracker()
    for i, request in enumerate(requests):
        event = tracker.begin(request, (), now=100 + i)
        if i:
            assert not any(cause["kind"] == "route_changed" for cause in event["causes"])
            assert event["reusable_tokens"] > 1000
        reply = replace(assistant(), origin=replace(assistant().origin, model=source.model_id),
                        usage=Usage(input_tokens=120_000))
        tracker.finish(event, reply)


@pytest.mark.parametrize("mode", ["hardware", "batch", "carry", "phone", "web"])
async def test_voice_hint_at_admission_and_recovery(device_runtime, mode):
    from types import SimpleNamespace

    from sqlalchemy import event

    from storage import surface_text

    runtime = device_runtime
    harness = runtime.harness
    sid = runtime.session_id
    manager = runtime.controller.session_turns
    with BotService() as bots:
        bot_agent_id = bots.get_bot("main").agent.id
    kind = "phone" if mode == "phone" else "voice_hardware"
    link = SimpleNamespace(bot="main", bot_agent_id=bot_agent_id, kind=kind,
                           display_name="Fixture", surface_id="fixture:" + kind)
    original = {"origin": "voice_hardware", "policy": "can_act", "launch_id": "fixture"}
    with runtime.engine.begin() as conn:
        if mode == "web":
            row = admit_input(conn, InputEnvelope(
                session_id=sid, scope_id=None, sender=InputSender("user"), kind="user",
                provenance=InputProvenance(source="web_composer"), dispatch_text="Check the edit", text="Check the edit",
                metadata={"input": "voice", "original_hardware_input": True,
                          "surface_request": {**original, "kind": "voice_hardware"}}, to_bot=True,
            ), delivery_id=ledger.new_delivery_id()).delivery
            rows = [row]
        else:
            rows = []
            for i in range(2 if mode == "batch" else 1):
                state, created = surface_text.reserve_in(conn, link, f"request-{i}", "Check the edit",
                                                         origin=original if kind == "voice_hardware" else None)
                assert created
                again, created = surface_text.reserve_in(conn, link, f"request-{i}", "Check the edit",
                                                         origin=original if kind == "voice_hardware" else None)
                assert not created and again["delivery_id"] == state["delivery_id"]
                rows.append(ledger.get_delivery(conn, state["delivery_id"]))
        if mode == "carry":
            # The carry writer preserves the original admission event but gives
            # the copy its own Delivery and a second, trusted provenance event.
            original_row = rows[0]
            carry_id = original_row["id"] + "~carry"
            ledger.insert_delivery(conn, delivery_id=carry_id, session_id=sid, state="queued", priority="p3",
                                   dispatch_text=original_row["dispatch_text"], now=original_row["submitted_at"],
                                   snapshot=json.loads(original_row["snapshot_json"]),
                                   history_event=dict(ledger.initial_delivery_event(original_row)))
            carry = ledger.get_delivery(conn, carry_id)
            assert ledger.cas_delivery(conn, carry_id, expected_version=carry["version"], expected_states=("queued",),
                                       values={}, history_event={"kind": ledger.TURN_CARRY_HISTORY_KIND,
                                                                  "original_id": original_row["id"], "reason": "stopped"})
            rows = [ledger.get_delivery(conn, carry_id)]
        tid = ledger.new_turn_id()
        ledger.claim_start_batch(conn, turn_id=tid, session_id=sid, backend="vibey", deliveries=rows,
                                 dispatch_text="\n".join(row["dispatch_text"] for row in rows))
        turn = ledger.get_turn(conn, tid)
        rows = ledger.initial_deliveries_for_turn(conn, tid)

    lookups = []

    def observe(_conn, _cursor, statement, *_args):
        if "FROM device_surface_requests" in statement:
            lookups.append(statement)

    event.listen(runtime.engine, "before_cursor_execute", observe)
    try:
        metadata = await manager._steer_input_metadata(rows)
        with runtime.engine.begin() as conn:
            assert ledger.bind_native_start(conn, tid, expected_version=turn["version"],
                                            runtime_key="fixture", runtime_turn_id=tid, native_turn_id="fixture:" + tid)
            assert ledger.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "fixture"})
        pending = await harness.agent._recovered_inputs(sid)
    finally:
        event.remove(runtime.engine, "before_cursor_execute", observe)
    assert len(pending) == 1
    started = await harness.agent._render_input(sid, turn["dispatch_text"], None, metadata)
    restored = pending[0]
    # Native acceptance stamps the room number. The instruction and original
    # dispatch text match before and after that existing header update.
    dispatch = turn["dispatch_text"]
    expected = mode == "hardware"
    first_body = started.content[0].text
    recovered_body = restored.message.content[0].text
    assert first_body.endswith(dispatch) and recovered_body.endswith(dispatch)
    if expected:
        hint, recovered_hint = (
            model_body.removesuffix("\n" + dispatch).splitlines()[-1] for model_body in (first_body, recovered_body)
        )
        assert hint == recovered_hint and hint.startswith("For this device question only,")
        assert "one short spoken sentence" in hint
    assert started.content[1:] == restored.message.content[1:] == ()
    assert str(restored.message).count("one short spoken sentence") == int(expected)
    assert len(lookups) == (2 if expected else 0)
    if mode in {"web", "phone"}:
        from core.agent_core.messages import message_to_dict

        raw = json.dumps(message_to_dict(restored.message), sort_keys=True).encode()
        print(f"Ordinary {mode} body: {hashlib.sha256(raw).hexdigest()}, hardware registry queries: {len(lookups)}")
    entry = await harness.agent.store.consume_input(sid, restored.message_id, restored.message)
    decoded = (await harness.new_agent().store.load(sid))[0]
    assert decoded.message == entry.message
    assert await harness.agent._transcript.consume_input(sid, restored.message_id, decoded.message) == decoded
    with runtime.engine.connect() as conn:
        assert "one short spoken sentence" not in conn.scalar(select(messages.c.content_text).where(
            messages.c.id == restored.message_id,
        ))
