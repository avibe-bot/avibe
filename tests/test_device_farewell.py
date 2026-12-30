"""Quiet device exits over signed WSS, the managed child and the host socket."""
import asyncio
import os
import runpy
import sys

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.speaking_texts import asks_for_a_slip
from storage import turn_speech
from storage.models import session_turns
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import idle_hello, no_wire, wake
from tests.test_device_session_e2e import (  # noqa: F401
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed device listener")]


async def test_released_host_fallback_has_the_same_exact_farewells(monkeypatch):
    from avibe_device import farewell
    from core import device_farewell

    assert farewell.is_farewell is device_farewell.is_farewell
    monkeypatch.setitem(sys.modules, "core.device_farewell", None)
    fallback = runpy.run_path(farewell.__file__)["is_farewell"]
    expected = (
        "先不聊了", "拜拜", "白白", "再见", "没事了", "没啥了", "没什么了", "不用了",
        "先这样", "先这样吧", "退下", "退下吧", "bye", "byebye", "goodbye", "nevermind",
    )
    samples = {f"「{' — '.join(words.upper())}」\t": True for words in expected}
    samples.update(dict.fromkeys(("拜拜～", "拜拜~", "BYE~", "bye～"), True))
    samples.update({words: False for words in (
        "", "…", "~～", "行那你忙吧", "跟他说拜拜", "跟他说拜拜～", "拜拜了", "先不聊了明天见", "tell him goodbye",
        "bye🙂", "bye+", "bye1", "good-bye for now", "bye∼",
    )})
    assert tuple({words: matcher(words) for words in samples} for matcher in (
        device_farewell.is_farewell, fallback,
    )) == (samples, samples)


def transcribe_as(monkeypatch, text):
    from core.handlers import device_voice

    original = device_voice.cloud_audio

    async def transcribe(config, action, value, **options):
        result = await original(config, action, value, **options)
        return {**result, "text": text} if action == "transcribe" else result

    monkeypatch.setattr(device_voice, "cloud_audio", transcribe)


@pytest.mark.parametrize(("utterance", "idle"), [(" 先 这样吧！ ", True), ("Good— bye!", False), ("拜拜～", True)])
async def test_exact_farewell_ends_without_chat_or_speech(device_runtime, monkeypatch, utterance, idle):
    runtime = device_runtime
    transcribe_as(monkeypatch, utterance)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            if idle:
                await wake(ws, await idle_hello(ws))
            else:
                await _wake(ws)
            await _capture(ws)
            assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await idle_hello(ws)
            await no_wire(ws)
    assert not runtime.harness.provider.requests
    assert runtime.calls == ["transcribe"]
    assert _durable_rows(runtime) == ([], [])
    assert not _pending_window(runtime).get("requests")


@pytest.mark.parametrize(("utterance", "speaks", "slip"), [
    ("行那你忙吧", True, False),
    ("跟他说拜拜", True, False),
    ("跟他说拜拜～", True, False),
    ("行那你忙吧", True, True),
    ("行那你忙吧", False, False),
])
async def test_real_partner_silence_has_no_result_to_play(device_runtime, monkeypatch, utterance, speaks, slip):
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
                following = await _drain(ws)
                await asyncio.wait_for(entered.wait(), 8)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                assert not finish.is_set()
                finish.set()
                await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight,
                             "silent partner turn reaches terminal")
                await _capture(ws, silent=True, start=following)
                end = await ws.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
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
    assert not runtime.speech_receipts and runtime.speech_texts == ["I'll ask Vibey to handle it."]
    assert not _pending_window(runtime)["requests"][rid]["settled"]
    answer_replies = [payload for _, args, _, payload in observed["calls"] if args["action"] == "chat_stream"]
    assert len(answer_replies) == 2 and all(payload["ok"] for payload in answer_replies)
    assert answer_replies[-1]["outcome"] == "silent"
    first = provider.requests[0]
    assert asks_for_a_slip(first.system) is slip
    body = first.messages[-1].content[-1].text
    assert body.endswith("\n" + utterance)
    if speaks:
        assert "If the user is only saying goodbye or needs no reply, send nothing." in body
        assert "return only an empty closing slip ({})." in body and "<silent>" not in body
    else:
        assert "use <silent>reason</silent>." in body
    if slip:
        again = provider.requests[1]
        assert first.messages[-1] in again.messages
        assert "If there is nothing to say, end again without a word." in again.messages[-1].content[-1].text
