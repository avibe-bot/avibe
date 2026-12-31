"""Quiet device exits over signed WSS, the managed child and the host socket."""
import asyncio
import hashlib
import os
import runpy
import sys
from types import SimpleNamespace

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, UserMessage
from core.speaking_texts import asks_for_a_slip
from storage import message_deliveries, turn_speech
from storage.models import session_turns
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import (
    SHORT, await_commit, clocked, expect_badge, expect_notification, idle_hello, no_wire, playback, ready,
    use_result, wake,
)
from tests.test_device_session_e2e import (  # noqa: F401
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed device listener")]

HANDOFF = "I'll ask Vibey to handle it."


async def test_released_host_fallback_has_the_same_exact_farewells(monkeypatch):
    from avibe_device import farewell
    from core import device_farewell

    assert farewell.is_farewell is device_farewell.is_farewell
    monkeypatch.setitem(sys.modules, "core.device_farewell", None)
    fallback = runpy.run_path(farewell.__file__)["is_farewell"]
    expected = (
        "先不聊了", "拜拜", "白白", "再见", "先这样", "先这样吧",
        "退下", "退下吧", "bye", "byebye", "goodbye",
    )
    withdrawals = {
        "不用了", "没事了", "没啥了", "没什么了", "never mind", "不用了？", "没 什么了。", "NEVER MIND～",
    }
    samples = {f"「{' — '.join(words.upper())}」\t": True for words in expected}
    samples.update(dict.fromkeys(("拜拜～", "拜拜~", "BYE~", "bye～"), True))
    samples.update({words: False for words in (
        "", "…", "~～", "行那你忙吧", "跟他说拜拜", "跟他说拜拜～", "拜拜了", "先不聊了明天见", "tell him goodbye",
        "bye🙂", "bye+", "bye1", "good-bye for now", "bye∼",
        "不用了，改到八点", "谢谢，对了明天几点开会？", *withdrawals,
    )})
    assert tuple({words: matcher(words) for words in samples} for matcher in (
        device_farewell.is_farewell, fallback,
    )) == (samples, samples)
    assert {words for words in samples if device_farewell.is_quiet_handoff(words)} == withdrawals


def transcribe_as(monkeypatch, *texts):
    from core.handlers import device_voice

    original = device_voice.cloud_audio
    inputs = iter(texts)

    async def transcribe(config, action, value, **options):
        result = await original(config, action, value, **options)
        return {**result, "text": next(inputs)} if action == "transcribe" else result

    monkeypatch.setattr(device_voice, "cloud_audio", transcribe)


def assert_spoken_guidance(body, utterance, *, speaks):
    assert body.endswith("\n" + utterance)
    guidance = body.removesuffix("\n" + utterance).splitlines()[-1]
    silence = ("send nothing and end without a word." if speaks else "use <silent>reason</silent>.")
    assert guidance.endswith("If the user only says goodbye or thanks and asks for nothing, " + silence)


@pytest.mark.parametrize(("utterance", "idle"), [(" 先 这样吧！ ", True), ("Good— bye!", False), ("拜拜", True), ("拜拜～", True)])
async def test_exact_farewell_ends_without_chat_or_speech(device_runtime, monkeypatch, utterance, idle):
    runtime = device_runtime
    transcribe_as(monkeypatch, utterance)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            if idle:
                sid = await idle_hello(ws)
                conversations = runtime.controller.device_sessions.conversations
                [owner] = conversations.values()
                await wake(ws, sid)
            else:
                await _wake(ws)
            await _capture(ws)
            if idle:
                end = {"type": "conversation", "state": "end", "session_id": sid}
                assert await ws.receive_json(timeout=8) == end
                assert not owner.idle
                await ws.send_json(end)
                await _until(lambda: owner.idle, "farewell returns this owner to idle")
                await no_wire(ws)
                await wake(ws, sid)
                await _capture(ws, silent=True)
                assert await ws.receive_json(timeout=8) == end
                await ws.send_json(end)
                await _until(lambda: owner.idle, "next wake returns the same owner to idle")
                assert conversations == {owner.id: owner} and owner.epoch == sid and owner.online and not owner.closed
                await no_wire(ws)
            else:
                assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        if not idle:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await idle_hello(ws)
                await no_wire(ws)
    assert not runtime.harness.provider.requests
    assert runtime.calls == ["transcribe"]
    assert _durable_rows(runtime) == ([], [])
    assert not _pending_window(runtime).get("requests")


@pytest.mark.parametrize("wrong_ack", [False, True], ids=["missing-ack", "wrong-epoch-ack"])
async def test_farewell_keeps_the_existing_end_ack_fence(device_runtime, monkeypatch, wrong_ack):
    runtime = device_runtime
    transcribe_as(monkeypatch, "拜拜")
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            await _capture(ws)
            end = {"type": "conversation", "state": "end", "session_id": sid}
            assert await ws.receive_json(timeout=8) == end
            if wrong_ack:
                await ws.send_json({**end, "session_id": "different-epoch"})
            assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
    await _until(lambda: not runtime.controller.device_sessions.conversations, "invalid end ACK closes its owner")
    assert "idle_end" not in [args["action"] for _, args, _, _ in observed["calls"]]
    assert runtime.calls == ["transcribe"] and _durable_rows(runtime) == ([], [])


@pytest.mark.parametrize("complete_before_farewell", [True, False], ids=["before-farewell", "after-idle"])
async def test_farewell_keeps_prior_work_and_its_result_on_the_same_epoch(
        device_runtime, monkeypatch, complete_before_farewell):
    runtime = device_runtime
    question = "Check the build."
    transcribe_as(monkeypatch, question, "拜拜")
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-30T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            conversations = runtime.controller.device_sessions.conversations
            [owner] = conversations.values()
            await wake(ws, sid)
            rid = await _capture(ws)
            following = await _drain(ws)
            await asyncio.wait_for(runtime.entered.wait(), 8)
            if complete_before_farewell:
                original, turn = await await_commit(runtime, clock, completed)
            farewell = await _capture(ws, start=following)
            end = {"type": "conversation", "state": "end", "session_id": sid}
            assert await ws.receive_json(timeout=8) == end
            assert not owner.idle and runtime.speech_texts == [HANDOFF]
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await no_wire(ws)  # The badge and notification cannot precede the end ACK.
            await ws.send_json(end)
            await _until(lambda: owner.idle, "farewell returns the original epoch to idle")
            if not complete_before_farewell:
                await no_wire(ws)
                original, turn = await await_commit(runtime, clock, completed)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await ready(ws, offer)
            receipt = await playback(ws, notify_id=offer["notify_id"], drain=False)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await ws.send_json(receipt)
            await expect_badge(ws, sid, 0)
            assert conversations == {owner.id: owner} and owner.epoch == sid and not owner.closed
            await no_wire(ws)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            assert await ws.receive_json(timeout=8) == end
            await ws.send_json(end)
            await no_wire(ws)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await idle_hello(ws)
            await no_wire(ws)

    rows, saved = _durable_rows(runtime)
    assert [row["content_text"] for row in rows if row["type"] == "user"] == [question]
    [answer] = [row for row in rows if row["type"] == "result"]
    assert answer["content_text"] == SHORT
    assert [(row["id"], row["turn_id"]) for row in saved] == [(original["id"], turn["id"])]
    requests = _pending_window(runtime)["requests"]
    assert farewell != rid and set(requests) == {rid}
    assert requests[rid]["settled"] == {answer["id"]: hashlib.sha256(SHORT.encode()).hexdigest()}
    assert runtime.calls == ["transcribe", "speech", "transcribe", "speech"]
    assert runtime.speech_texts == [HANDOFF, SHORT]
    assert len(runtime.tool.calls) == len(runtime.speech_receipts) == 1


@pytest.mark.parametrize(("utterance", "speaks", "slip", "handoff"), [
    ("行那你忙吧", True, False, True),
    ("行那你忙吧", True, True, True),
    ("行那你忙吧", False, False, True),
    ("没啥了", True, False, False),
])
async def test_real_partner_silence_has_no_result_to_play(device_runtime, monkeypatch, utterance, speaks, slip, handoff):
    runtime = device_runtime
    transcribe_as(monkeypatch, utterance)
    observed = _host_observer(monkeypatch)
    entered, finish = asyncio.Event(), asyncio.Event()
    with runtime.engine.begin() as conn:
        turn_speech.set_slip(conn, slip)
    if not speaks:
        # Exercise admission without the send capability; leave Turn execution
        # and the closing logic alone.
        monkeypatch.setattr(turn_speech, "_ready", lambda: False)

    final = "{}" if slip else "" if speaks else "<silent>No answer needed.</silent>"

    async def answer(request, cancel):
        entered.set()
        await finish.wait()
        yield Done(assistant(final))

    provider = runtime.harness.provider
    provider.scripts.clear()
    provider.scripts.append(answer)
    if slip:
        provider.scripts.append([Done(assistant("{}"))])
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin = await _pair(client, voicebox_settings.state_dir())
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws)
                await wake(ws, sid)
                rid = await _capture(ws)
                if handoff:
                    following = await _drain(ws)
                    await _capture(ws, silent=True, start=following)
                end = await ws.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await asyncio.wait_for(entered.wait(), 8)
                assert runtime.speech_texts == ([HANDOFF] if handoff else [])
                assert not finish.is_set()
                finish.set()
                await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight,
                             "silent partner turn reaches terminal")
                await ws.send_json(end)
                await no_wire(ws)
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await idle_hello(ws)
                await no_wire(ws)
    finally:
        finish.set()
    with runtime.engine.connect() as conn:
        turn = conn.execute(select(session_turns).where(session_turns.c.session_id == runtime.session_id)).mappings().one()
        facts = turn_speech.facts(conn, turn["id"])
    assert (facts.get("speaks_by_send") is True) is speaks
    assert (facts.get("slip") is True) is slip
    assert turn["state"] == "terminal" and turn["terminal_outcome"] == "completed"
    rows, deliveries = _durable_rows(runtime)
    assert [(row["type"], row["content_text"]) for row in rows if row["type"] in {"user", "result", "error"}] == [
        ("user", utterance),
    ]
    assert len(deliveries) == 1 and len(provider.requests) == (2 if slip else 1)
    assert not runtime.speech_receipts and runtime.speech_texts == ([HANDOFF] if handoff else [])
    assert runtime.calls == (["transcribe", "speech"] if handoff else ["transcribe"])
    assert not _pending_window(runtime)["requests"][rid]["settled"]
    answer_replies = [payload for _, args, _, payload in observed["calls"] if args["action"] == "chat_stream"]
    assert len(answer_replies) == (2 if handoff else 1) and all(payload["ok"] for payload in answer_replies)
    assert answer_replies[-1]["outcome"] == "silent"
    first = provider.requests[0]
    assert asks_for_a_slip(first.system) is slip
    assert_spoken_guidance(first.messages[-1].content[-1].text, utterance, speaks=speaks)
    if slip:
        again = provider.requests[1]
        assert first.messages[-1] in again.messages
        assert "If there is nothing to say, end again without a word." in again.messages[-1].content[-1].text


async def test_withdrawal_joins_the_same_busy_partner_without_a_second_handoff(device_runtime, monkeypatch):
    from core.handlers import device_idle

    runtime = device_runtime
    original, withdrawal = "帮我看看这个文件。", "不用了"
    transcribe_as(monkeypatch, original, withdrawal)
    clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-30T12:00:00", seconds=0)
    monkeypatch.setattr(message_deliveries, "datetime", device_idle.datetime)
    service = runtime.controller.agent_service
    start = service.mark_runtime_turn_started
    service._turn_gates = {}

    # The fixture provides an AgentService stand-in. Its gate should expose the real
    # Vibey run, while the ordinary steering adapter still admits the second input.
    def native_start(context, **kwargs):
        token = context.platform_specific.setdefault("agent_runtime_turn_token", context.platform_specific["turn_token"])
        service._turn_gates[runtime.session_id] = SimpleNamespace(
            backend="vibey", token=token, runtime_started=True, context=context, agent=runtime.harness.agent)
        return start(context, **kwargs)

    service.mark_runtime_turn_started = native_start
    provider = runtime.harness.provider
    # Keep the original isolated tool call, but don't manufacture a result or cancellation.
    first_script = provider.scripts[0]
    provider.scripts.clear()
    provider.scripts.extend((first_script, [Done(assistant(""))]))
    with runtime.engine.begin() as conn:
        turn_speech.set_slip(conn, False)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            first = await _capture(ws)
            following = await _drain(ws)
            await asyncio.wait_for(runtime.entered.wait(), 8)
            assert runtime.speech_texts == [HANDOFF]
            second = await _capture(ws, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}

            def admitted():
                _, deliveries = _durable_rows(runtime)
                return len(deliveries) == 2 and all(row["state"] == "accepted" for row in deliveries)

            await _until(admitted, "withdrawal accepted before the original work finishes")
            runtime.release.set()
            await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight,
                         "both inputs reach terminal")
            await ws.send_json(end)
            await no_wire(ws)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await idle_hello(ws)
            await no_wire(ws)
    rows, deliveries = _durable_rows(runtime)
    assert len({row["turn_id"] for row in deliveries}) == 1
    assert sorted((row["content_text"] for row in rows if row["type"] == "user")) == sorted([original, withdrawal])
    assert not any(row["type"] in {"result", "error"} for row in rows)
    assert runtime.calls == ["transcribe", "speech", "transcribe"]
    assert runtime.speech_texts == [HANDOFF] and not runtime.speech_receipts
    requests = _pending_window(runtime)["requests"]
    assert set(requests) == {first, second} and not any(row["settled"] for row in requests.values())
    opened, continuation = provider.requests
    assert_spoken_guidance(opened.messages[-1].content[-1].text, original, speaks=True)
    [body] = [msg.content[-1].text for msg in continuation.messages
              if isinstance(msg, UserMessage) and msg.content[-1].text.endswith("\n" + withdrawal)]
    assert_spoken_guidance(body, withdrawal, speaks=True)


@pytest.mark.parametrize(("question", "answer", "handoff", "reconnect"), [
    ("把明天的闹钟改到八点", "明天的闹钟改到八点了。", True, False),
    ("跟他说拜拜", "我会替你跟他说拜拜。", True, False),
    ("谢谢，对了明天几点开会？", "明天十点开会。", True, False),
    ("不用了", "明白，保留现状。", False, False),
    ("never mind", "Understood, I'll leave it as is.", False, True),
])
async def test_spoken_answer_still_uses_the_original_result_and_drain(
        device_runtime, monkeypatch, question, answer, handoff, reconnect):
    runtime = device_runtime
    transcribe_as(monkeypatch, question)
    clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-30T12:00:00", seconds=0)
    with runtime.engine.begin() as conn:
        turn_speech.set_slip(conn, False)
    release = asyncio.Event()

    async def respond(request, cancel):
        await release.wait()
        # The stand-in sends only the scripted answer to isolated SQLite.
        # It never executes the requested action.
        yield Done(assistant("", calls=(ToolCallBlock(
            id="answer", name="bash", arguments={"message": answer}),)))

    provider = runtime.harness.provider
    provider.scripts.clear()
    provider.scripts.extend((respond, [Done(assistant(""))]))
    owner = runtime.controller.device_sessions

    async def completed():
        release.set()
        await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight
                     and bool(runtime.speech_receipts), "spoken result committed")

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            rid = await _capture(ws)
            if handoff:
                following = await _drain(ws)
                await _capture(ws, silent=True, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            assert runtime.speech_texts == ([HANDOFF] if handoff else [])
            await ws.send_json(end)
            if not reconnect:
                await completed()
                await expect_badge(ws, sid, 1)
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
                receipt = await playback(ws, notify_id=offer["notify_id"], drain=False)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await ws.send_json(receipt)
                await expect_badge(ws, sid, 0)
                await no_wire(ws)
        if reconnect:
            await _until(lambda: not owner.conversations, "old owner is gone before terminal")
            await completed()
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws, 1)
                await no_wire(ws)
                await wake(ws, sid)
                await _capture(ws, silent=True)
                receipt = await playback(ws, drain=False)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await ws.send_json(receipt)
                await expect_badge(ws, sid, 0)
                following = await ws.receive_json(timeout=8)
                await _capture(ws, silent=True, start=following)
                end = await ws.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await ws.send_json(end)
                await no_wire(ws)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await idle_hello(ws)
            await no_wire(ws)
    rows, deliveries = _durable_rows(runtime)
    [user] = [row for row in rows if row["type"] == "user"]
    [result] = [row for row in rows if row["type"] == "result"]
    assert user["content_text"] == question and result["content_text"] == answer
    assert not any(row["type"] == "error" for row in rows)
    assert len(deliveries) == len(runtime.speech_receipts) == 1
    assert runtime.speech_texts == ([HANDOFF, answer] if handoff else [answer])
    assert _pending_window(runtime)["requests"][rid]["settled"] == {
        result["id"]: hashlib.sha256(answer.encode()).hexdigest(),
    }
    first, continuation = provider.requests
    assert_spoken_guidance(first.messages[-1].content[-1].text, question, speaks=True)
    assert first.messages[-1] in continuation.messages
