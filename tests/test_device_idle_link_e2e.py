"""Negotiated idle playback delivery, budget, and read-back over the real managed TLS child and kernel UDS."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os

import aiohttp
import pytest
from sqlalchemy import select

from storage import message_deliveries as deliveries
from storage.models import message_deliveries, messages
from tests.device_idle_link_helpers import (
    LONG, MULTI, NOTICE, SHORT, await_commit, begin_work, clocked, expect_badge, expect_notification,
    idle_hello, no_wire, playback, ready, use_result, wake,
)
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window, _wake
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


@pytest.mark.parametrize("body,zone,completed_at,seconds,choice", [
    (SHORT, "UTC", "2026-12-29T12:00:00", 180, "result"),
    (MULTI, "UTC", "2026-12-29T12:00:00", 15, "notice"),
    (LONG, "UTC", "2026-12-29T12:00:00", 15, "notice"),
    (SHORT, "UTC", "2026-12-29T23:00:00", 15, "result"),
    (SHORT, "UTC", "2026-12-29T23:00:00", 180, "result"),
    (SHORT, "UTC", "2026-12-29T23:00:00", 180.001, "badge"),
    (SHORT, "UTC", "2026-12-29T23:00:00", 1800, "badge"),
    (MULTI, "invalid/zone", "2026-12-29T23:00:00", 15, "notice"),
    (SHORT, "invalid/zone", "2026-12-29T12:00:00", 181, "badge"),
])
async def test_real_commit_notification_and_badge_use_original_request_age(device_runtime, monkeypatch, body, zone, completed_at, seconds, choice):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=zone, completed_at=completed_at, seconds=seconds)
    use_result(runtime, body)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            original, turn = await await_commit(runtime, clock, completed)
            admitted = datetime.fromisoformat(deliveries.initial_delivery_event(original)["at"].replace("Z", "+00:00"))
            terminal = datetime.fromisoformat(turn["terminal_at"].replace("Z", "+00:00"))
            assert (terminal - admitted).total_seconds() == seconds
            # The terminal write completed while conversation/end was waiting.
            # The current device must acknowledge that phase before any notify.
            await no_wire(ws, .1)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if choice == "badge":
                await no_wire(ws)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                if zone == "UTC":
                    clock[0] = datetime(2026, 12, 30, 8, tzinfo=timezone.utc)
                    [conversation] = runtime.controller.device_sessions.conversations.values()
                    conversation.signal.set()  # A later tick is not a new completion.
                    await no_wire(ws, .5)
                    assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                return
            offer = await expect_notification(ws, sid)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await ready(ws, offer)
            await playback(ws, notify_id=offer["notify_id"])
            if choice == "result":
                await expect_badge(ws, sid, 0)
                assert runtime.speech_texts[-1] == body
                assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            else:
                await no_wire(ws)
                assert runtime.speech_texts[-1] == NOTICE
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await wake(ws, sid)
                await _capture(ws, silent=True)
                if body == LONG:
                    assert await ws.receive_json(timeout=8) == end
                    await ws.send_json(end)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                else:
                    await playback(ws)
                    await expect_badge(ws, sid, 0)
                    following = await ws.receive_json(timeout=8)
                    assert runtime.speech_texts[-2:] == ["The check is done.", "Three files passed."]
                    assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
                    await _capture(ws, silent=True, start=following)
                    assert await ws.receive_json(timeout=8) == end
                    await ws.send_json(end)
            assert len(runtime.tool.calls) == 1


ZH_12 = "检查已完毕，请查看结果。"
ZH_13 = "检查已完毕，请查看新结果。"
EN_55 = "The check passed, and all files are ready for download."
EN_56 = "The checks passed, and all files are ready for download."


@pytest.mark.parametrize("spoken,chars,zone,hour,direct", [
    pytest.param(ZH_12, 12, "UTC", 12, True, id="chinese-12"),
    pytest.param(ZH_13, 13, "UTC", 12, False, id="chinese-13"),
    pytest.param(EN_55, 55, "UTC", 12, True, id="english-55"),
    pytest.param(EN_56, 56, "UTC", 12, False, id="english-56"),
    pytest.param("Ａｌｌ ｉｓ ｒｅａｄｙ.", 13, "UTC", 12, True, id="fullwidth-english-13"),
    pytest.param("Ａｌｌ ｉｓ ｄｏｎｅ啊。", 13, "UTC", 12, False, id="fullwidth-mixed-13"),
    pytest.param("Build 已经完成了。", 12, "UTC", 12, True, id="mixed-12"),
    pytest.param("Build is OK啊。", 13, "UTC", 12, False, id="mixed-13"),
    pytest.param("Проверка уже завершена.", 23, "UTC", 12, False, id="other-script"),
    pytest.param(ZH_13, 13, "UTC", 23, True, id="quiet"),
    pytest.param(EN_56, 56, "invalid/zone", 12, True, id="unknown-zone"),
])
async def test_daytime_notification_budget_keeps_the_original_result(
    device_runtime, monkeypatch, spoken, chars, zone, hour, direct,
):
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=zone, completed_at=f"2026-12-29T{hour}:00:00", seconds=15)
    assert len(spoken) == chars
    # Markdown and a hidden Han code block must not affect the spoken length or script.
    body = f"**{spoken}**\n\n```text\n仅供测试的代码块，不进入口播。\n```"
    use_result(runtime, body)
    base_audio = device_voice.cloud_audio
    reading = False

    async def audio(config, action, value, **kwargs):
        response = await base_audio(config, action, value, **kwargs)
        return {"text": "Read it."} if action == "transcribe" and reading else response

    monkeypatch.setattr(device_voice, "cloud_audio", audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            if spoken == EN_55:
                runtime.controller.config.language = "zh"
            await await_commit(runtime, clock, completed)
            with runtime.engine.connect() as conn:
                output_id, original = conn.execute(select(messages.c.id, messages.c.content_text).where(
                    messages.c.session_id == runtime.session_id, messages.c.type == "result",
                )).one()
            assert original == body
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await ready(ws, offer)
            receipt = await playback(ws, notify_id=offer["notify_id"], drain=False)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            assert runtime.speech_texts[-1] == (spoken if direct else NOTICE)
            await ws.send_json(receipt)
            if not direct:
                await no_wire(ws)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                reading = True
                await wake(ws, sid)
                await _capture(ws)
                receipt = await playback(ws, drain=False)
                assert runtime.speech_texts[-1] == spoken
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await ws.send_json(receipt)
            await expect_badge(ws, sid, 0)
            assert _pending_window(runtime)["requests"][rid]["settled"] == {
                output_id: hashlib.sha256(body.encode()).hexdigest(),
            }
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("zone,hour,seconds,command", [
    ("UTC", 12, 180.000001, "读一下。"),
    ("UTC", 12, 1800, "Read it."),
    ("UTC", 23, 1800, "读一下"),
    ("invalid/zone", 12, 1800, "读一下"),
    ("UTC", 23, 1800, None),  # Reconnect without idle negotiation.
])
async def test_older_result_requires_a_spoken_read_on_idle_link(device_runtime, monkeypatch, zone, hour, seconds, command):
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=zone, completed_at=f"2026-12-29T{hour}:00:00", seconds=seconds)
    use_result(runtime, SHORT)
    base_audio = device_voice.cloud_audio
    reading = False

    async def audio(config, action, value, **_):
        response = await base_audio(config, action, value)
        return {"text": command} if action == "transcribe" and reading else response

    monkeypatch.setattr(device_voice, "cloud_audio", audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            original, turn = await await_commit(runtime, clock, completed)
            admitted = datetime.fromisoformat(deliveries.initial_delivery_event(original)["at"])
            assert datetime.fromisoformat(turn["terminal_at"]) - admitted == timedelta(seconds=seconds)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if zone == "UTC" and hour == 12:
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
                await playback(ws, notify_id=offer["notify_id"])
                assert runtime.speech_texts[-1] == NOTICE
            await no_wire(ws, .4)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            before = list(runtime.speech_texts)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            assert await ws.receive_json(timeout=8) == end
            await ws.send_json(end)
            await no_wire(ws, .25)
            assert runtime.speech_texts == before
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            if command:
                reading = True
                await wake(ws, sid)
                await _capture(ws)
                receipt = await playback(ws, drain=False)
                assert receipt["session_id"] == sid and runtime.speech_texts == [*before, SHORT]
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await ws.send_json(receipt)
                await expect_badge(ws, sid, 0)
        if command is None:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as legacy:
                await _wake(legacy)
                await _capture(legacy, silent=True)
                await _drain(legacy)
                assert runtime.speech_texts == [*before, SHORT]
        settled = _pending_window(runtime)["requests"][rid]["settled"]
        assert list(settled.values()) == [hashlib.sha256(SHORT.encode()).hexdigest()]
        assert len(runtime.tool.calls) == 1
        with runtime.engine.connect() as conn:
            assert conn.execute(select(message_deliveries.c.id).where(
                message_deliveries.c.session_id == runtime.session_id)).scalars().all() == [original["id"]]
