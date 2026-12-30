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
from core.agent_core.messages import ToolCallBlock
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


@pytest.mark.parametrize("question,record,answer,lowest,rejected", [
    ("看我今天的 todo？", "today.md", "今天要把分镜发给小林。", "minimal", False),
    ("视频剪得怎么样了？", "editing.md", "视频粗剪已完成，字幕还没校对。", "none", False),
    ("有没有什么等我的？", "pending.md", "小林在等你确认周五的录音时间。", "low", False),
    ("看我今天的 todo？", "today.md", "今天要把分镜发给小林。", "minimal", True),
])
async def test_hardware_opening_wire_and_tool_continuation(device_runtime, monkeypatch, question, record, answer, lowest, rejected):
    """Script the model and speech providers, not admission, read, publication or playback."""
    from tests import test_device_session_e2e as fixture

    runtime = device_runtime
    monkeypatch.setattr(fixture, "QUESTION", question)
    with BotService() as bots:
        bots.store.update("main", model="test-model", reasoning_effort="high")
    harness = runtime.harness
    harness.controller.hub_protocol = "openai_responses"
    menu = ("minimal", "low", "medium", "high") if rejected else ("high", lowest, "medium")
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
        request.vibe_agent_reasoning_effort = "medium"
        await handle(request)

    async def gateway(request):
        assert request.url.path == "/vibey/v1/responses"
        payloads.append(json.loads(request.content))
        if rejected and len(payloads) == 1:
            return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": "Unsupported reasoning effort"}})
        attempt = len(payloads) - int(rejected)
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
    assert [p.get("reasoning", {}).get("effort") for p in payloads] == [lowest, *(["medium"] if rejected else []), "high", "high"]
    assert all(p["model"] == "test-model" for p in payloads)
    assert question in json.dumps(payloads[0]["input"], ensure_ascii=False)
    assert ["one short spoken sentence" in json.dumps(p) for p in payloads] == [True] + [False] * (len(payloads) - 1)
    assert payloads[0].get("instructions") == payloads[1].get("instructions")
    assert payloads[0]["input"][:-1] == payloads[1]["input"][:len(payloads[0]["input"]) - 1]
    user = payloads[0]["input"][-1]
    assert user["role"] == "user" and any(question in block["text"] for block in user["content"][:-1])
    assert "one short spoken sentence" in user["content"][-1]["text"]
    if rejected:
        assert payloads[1]["input"][-1] == {**user, "content": user["content"][:-1]}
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
    assert "one short spoken sentence" not in str(web.messages + done.messages)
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
            assert all("one short spoken sentence" not in str(req.messages) + req.system for req in rest)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as another:
            await idle_hello(another, 0)
            await no_wire(another)
