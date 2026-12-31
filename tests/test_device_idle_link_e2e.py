"""Negotiated idle playback over the real managed TLS child and kernel UDS."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock
from storage import device_pending, message_deliveries as deliveries
from storage.models import message_deliveries, messages, session_turns
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window, _wake
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]
SHORT = "The check is done."
MULTI = "The check is done. Three files passed."
LONG = "The check is done. Three files passed. A third sentence remains."
NOTICE = "Vibey is done."


def clocked(runtime, monkeypatch, *, zone, completed_at, seconds):
    """Freeze original admission and terminal writers at separate instants."""
    from core.handlers import device_idle

    completed = datetime.fromisoformat(completed_at).replace(tzinfo=timezone.utc)
    now = [completed - timedelta(seconds=seconds)]
    runtime.controller.config.runtime.voice_hardware_timezone = zone

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0].astimezone(tz) if tz is not None else now[0].replace(tzinfo=None)

    monkeypatch.setattr(device_idle, "datetime", Clock)
    monkeypatch.setattr(deliveries, "turn_now_iso", lambda: now[0].isoformat())
    monkeypatch.setattr(deliveries, "utc_now_iso", lambda: now[0].isoformat())
    monkeypatch.setattr(device_pending, "utc_now", lambda: now[0])
    return now, completed


def use_result(runtime, body):
    runtime.harness.provider.scripts[1] = [Done(assistant("", calls=(
        ToolCallBlock(id="send_1", name="bash", arguments={"message": body}),)))]


async def idle_hello(ws, count=0):
    from avibe_device.server import AUDIO

    await ws.send_json({"type": "hello", "version": 2,
                        "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
    hello = await ws.receive_json(timeout=8)
    assert hello["avibe_voice"] == {"version": 1, "route_revision": 4, "idle": 1}
    await expect_badge(ws, hello["session_id"], count)
    return hello["session_id"]


async def expect_badge(ws, sid, count):
    badge = await ws.receive_json(timeout=8)
    assert badge == {"type": "badge", "state": "set" if count else "clear", "session_id": sid,
                     **({"count": count} if count else {})}
    await ws.send_json({"type": "badge", "state": "shown" if count else "cleared", "count": count})


async def wake(ws, sid):
    await ws.send_json({"type": "listen", "state": "detect", "session_id": sid,
                        "protocol_version": 1, "route_revision": 4, "wakeword_id": "xiaowai-xiaowai"})


async def begin_work(ws, sid, runtime):
    await wake(ws, sid)
    rid = await _capture(ws)
    following = await _drain(ws)
    await asyncio.wait_for(runtime.entered.wait(), 8)
    await _capture(ws, silent=True, start=following)
    end = await ws.receive_json(timeout=8)
    assert end == {"type": "conversation", "state": "end", "session_id": sid}
    return rid, end


async def await_commit(runtime, clock, completed):
    clock[0] = completed
    runtime.release.set()
    await asyncio.wait_for(runtime.finished.wait(), 2)
    await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight, "real terminal committed", timeout=2)
    with runtime.engine.connect() as conn:
        original = conn.execute(select(message_deliveries).where(message_deliveries.c.session_id == runtime.session_id)).mappings().one()
        turn = conn.execute(select(session_turns).where(session_turns.c.session_id == runtime.session_id)).mappings().one()
    assert turn["state"] == "terminal" and turn["terminal_outcome"] == "completed"
    return original, turn


async def expect_notification(ws, sid):
    offer = await ws.receive_json(timeout=8)
    assert offer == {"type": "notify", "state": "start", "session_id": sid,
                     "notify_id": offer["notify_id"], "mode": "speak"}
    return offer


async def ready(ws, offer):
    await ws.send_json({k: v for k, v in {**offer, "state": "ready"}.items() if k != "mode"})


async def playback(ws, *, notify_id=None, drain=True, on_first=None):
    tts = await ws.receive_json(timeout=8)
    assert tts["type"] == "tts" and tts["state"] == "start"
    if notify_id is not None:
        assert tts["request_id"] == notify_id
    await ws.send_json({**tts, "type": "playback", "state": "started"})
    frames = 0
    while True:
        packet = await ws.receive(timeout=8)
        if packet.type == aiohttp.WSMsgType.TEXT:
            assert json.loads(packet.data) == {**tts, "state": "stop"}
            break
        assert packet.type == aiohttp.WSMsgType.BINARY
        if not frames and on_first:
            on_first()
        frames += 1
    assert frames
    receipt = {**tts, "type": "playback", "state": "drained", "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80}
    if drain:
        await ws.send_json(receipt)
    return receipt


async def no_wire(ws, timeout=.25):
    with pytest.raises(asyncio.TimeoutError):
        await ws.receive_json(timeout=timeout)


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


@pytest.mark.parametrize("recent", [False, True])
async def test_notify_ready_rechecks_quiet_boundary(device_runtime, monkeypatch, recent):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00", seconds=15 if recent else 1800)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts[-1] == (SHORT if recent else NOTICE)
            clock[0] = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
            await ready(ws, offer)
            cancel = await ws.receive_json(timeout=8)
            assert cancel == {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
            await ws.send_json({**cancel, "state": "cancelled"})
            await no_wire(ws)
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_new_signed_epoch_revokes_old_playback_and_only_recovers_badge(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            old_sid = await idle_hello(old)
            rid, end = await begin_work(old, old_sid, runtime)
            await await_commit(runtime, clock, completed)
            await old.send_json(end)
            await expect_badge(old, old_sid, 1)
            offer = await expect_notification(old, old_sid)
            await ready(old, offer)
            receipt = await playback(old, notify_id=offer["notify_id"], drain=False)
            [old_owner] = runtime.controller.device_sessions.conversations.values()
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                sid = await idle_hello(new, 1)
                assert sid != old_sid and old_owner.closed
                # A real old wire receipt after takeover cannot settle the new
                # epoch's result, even if the close frame is racing it.
                if not old.closed:
                    try:
                        await old.send_json(receipt)
                    except (ConnectionError, RuntimeError):
                        pass
                closed = await old.receive(timeout=8)
                assert closed.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING}
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await no_wire(new)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]
                await wake(new, sid)
                await _capture(new, silent=True)
                await playback(new)
                await expect_badge(new, sid, 0)
                following = await new.receive_json(timeout=8)
                assert runtime.speech_texts[-1] == SHORT
                assert _pending_window(runtime)["requests"][rid]["settled"]
                await _capture(new, silent=True, start=following)
                finish = await new.receive_json(timeout=8)
                assert finish == {"type": "conversation", "state": "end", "session_id": sid}
                await new.send_json(finish)
                assert len(runtime.tool.calls) == 1


async def test_out_of_order_and_failed_handshake_preserve_current_link(device_runtime):
    from avibe_device.server import AUDIO

    runtime = device_runtime
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        # Older admission completes first but its valid hello is delayed.
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as older:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as current:
                sid = await idle_hello(current)
                [owner] = runtime.controller.device_sessions.conversations.values()
                await older.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
                assert (await older.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as bad:
                    await bad.send_json({"type": "hello", "version": 1, "features": {}})
                    assert (await bad.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert runtime.controller.device_sessions.conversations == {owner.id: owner}
                assert not owner.closed and owner.online
                await wake(current, sid)
                await _capture(current, silent=True)
                end = await current.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await current.send_json(end)
                await no_wire(current)
                assert not runtime.tool.calls and not runtime.speech_texts


@pytest.mark.parametrize("loss", ["offline", "tick", "restart"])
async def test_unproven_completion_signal_is_badge_only_after_reconnect(device_runtime, monkeypatch, loss):
    from avibe_device import v2_service

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, end = await begin_work(old, sid, runtime)
            owner = runtime.controller.device_sessions
            if loss == "tick":
                monkeypatch.setattr(owner, "after_terminal", lambda *args: None)
                await await_commit(runtime, clock, completed)
                await old.send_json(end)
                await expect_badge(old, sid, 1)
                await no_wire(old)
            else:
                await old.close()
                await _until(lambda: not owner.conversations, "old owner closed")
                await await_commit(runtime, clock, completed)
        if loss == "restart":
            manager = runtime.controller.device_listeners
            child = manager._launches[voicebox_settings.DEFAULT_MODEL][1]
            await asyncio.to_thread(v2_service.stop, root)
            await asyncio.to_thread(child.wait, timeout=5)
            from core.handlers.device_session import DeviceSessions
            runtime.controller.device_sessions = DeviceSessions(runtime.controller, manager, owner.wakes)
            await manager.ensure_async(voicebox_settings.DEFAULT_MODEL)
            address = v2_service.status(root)["listener"]
            base = f'https://127.0.0.1:{address["port"]}/device/v2'
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            sid = await idle_hello(new, 1)
            await no_wire(new)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await wake(new, sid)
            await _capture(new, silent=True)
            await playback(new)
            await expect_badge(new, sid, 0)
            assert runtime.speech_texts[-1] == SHORT
            assert _pending_window(runtime)["requests"][rid]["settled"]
        assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("fault", ["busy", "premature_drain", "missing_ready", "missing_cancel", "abandoned"])
async def test_notification_phase_failures_preserve_result_or_require_matching_drain(device_runtime, monkeypatch, fault):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00",
                              seconds=1800 if fault == "missing_cancel" else 15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts[-1] == (NOTICE if fault == "missing_cancel" else SHORT)
            if fault == "busy":
                await wake(ws, sid)
                await ws.send_json({"type": "notify", "state": "busy", "session_id": sid, "notify_id": offer["notify_id"]})
                await _capture(ws, silent=True)
                await playback(ws)  # Device wake, never the refused notify.
                await expect_badge(ws, sid, 0)
                assert _pending_window(runtime)["requests"][rid]["settled"]
                log = (voicebox_settings.state_dir() / "plugin.log").read_text().splitlines()
                assert sum(row.get("action") == "conversation" and row.get("trigger") == "wake"
                           for row in map(json.loads, log)) == 2  # Original capture, then the crossing wake.
                return
            if fault == "missing_cancel":
                clock[0] = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
                await ready(ws, offer)
                assert (await ws.receive_json(timeout=8))["state"] == "cancel"
            elif fault == "premature_drain":
                await ready(ws, offer)
                tts = await ws.receive_json(timeout=8)
                assert tts["type"] == "tts" and tts["state"] == "start"
                # Claimed queue drain before even acknowledging tts/start.
                await ws.send_json({**tts, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
            elif fault == "abandoned":
                owner = runtime.controller.device_sessions
                actual = owner.idle_validate
                marker = asyncio.Event()
                release = asyncio.Event()

                async def slow(*args):
                    marker.set()
                    await release.wait()
                    return await actual(*args)

                monkeypatch.setattr(owner, "idle_validate", slow)
                try:
                    await ready(ws, offer)
                    await asyncio.wait_for(marker.wait(), 2)
                    # The device abandons when the host misses its real ready
                    # deadline, using the same notify id. No tts/start was sent.
                    await asyncio.sleep(5)
                    await ws.send_json({"type": "notify", "state": "abandoned", "session_id": sid, "notify_id": offer["notify_id"]})
                    await no_wire(ws, .25)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                finally:
                    release.set()
                return
            packet = await ws.receive(timeout=8)
            assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_wake_during_notification_tts_preparation_is_not_delayed_by_provider(device_runtime, monkeypatch):
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    actual = device_voice.cloud_audio
    entered, cancelled = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def slow(config, action, value, **_):
        nonlocal attempts
        if action == "speech" and value == SHORT:
            attempts += 1
            if attempts == 1:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
        return await actual(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", slow)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await asyncio.wait_for(entered.wait(), 4)
            await wake(ws, sid)
            start = await ws.receive_json(timeout=2)
            assert start["type"] == "listen" and start["state"] == "start"
            await asyncio.wait_for(cancelled.wait(), 2)
            await _capture(ws, silent=True, start=start)
            await playback(ws)
            await expect_badge(ws, sid, 0)
            assert _pending_window(runtime)["requests"][rid]["settled"]


async def test_real_lost_open_and_close_responses_fence_only_failed_candidate(device_runtime, monkeypatch):
    """The real managed peer closes its unfinished candidate, even if replies are lost."""
    import threading
    from contextlib import suppress
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Store
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, end = await begin_work(old, sid, runtime)
            await await_commit(runtime, clock, completed)
            await old.send_json(end)
            await expect_badge(old, sid, 1)
            offer = await expect_notification(old, sid)
            await ready(old, offer)
            stale_receipt = await playback(old, notify_id=offer["notify_id"], drain=False)
            owner = runtime.controller.device_sessions
            [current] = owner.conversations.values()
            entered, closed, answered = (asyncio.Event() for _ in range(3))
            unblock_read = threading.Event()
            unblock_close_response = asyncio.Event()
            loop = asyncio.get_running_loop()
            display_name = owner._display_name
            handle = device_voice.handle_device_voice
            pending = []
            held = True

            def blocked(*args):
                nonlocal held
                if held:
                    held = False
                    loop.call_soon_threadsafe(entered.set)
                    assert unblock_read.wait(5)
                return display_name(*args)

            async def route(controller, request, **kwargs):
                action = request.arguments.get("action")
                if action == "open" and not pending:
                    # A disconnected IPC waiter cannot be relied upon to cancel
                    # the owner worker before the separate close is admitted.
                    task = asyncio.create_task(handle(controller, request, **kwargs))
                    pending.append(task)
                    task.add_done_callback(lambda _: answered.set())
                    return await asyncio.shield(task)
                result = await handle(controller, request, **kwargs)
                if action == "close_epoch":
                    assert result["payload"]["ok"]
                    closed.set()
                    # The actual close mutation has happened; discard its reply
                    # until the real listener's bounded cleanup has timed out.
                    await unblock_close_response.wait()
                return result

            monkeypatch.setattr(owner, "_display_name", blocked)
            monkeypatch.setattr(device_voice, "handle_device_voice", route)
            failed = await client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
            try:
                await failed.send_json({"type": "hello", "version": 2,
                                        "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
                await asyncio.wait_for(entered.wait(), 3)
                # Close while the authenticated worker still holds Store flock.
                closing = asyncio.create_task(failed.close())
                await asyncio.wait_for(closed.wait(), 3)
                assert owner.conversations == {current.id: current} and not current.closed
                unblock_read.set()
                await asyncio.wait_for(answered.wait(), 3)
                assert not (await pending[0])["payload"]["ok"]
                await asyncio.wait_for(closing, 5)
                assert Store(root).active(current.binding.binding_id, current.binding.generation, current.epoch)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                # A subsequent successful acquisition, unlike the failed one,
                # revokes the old playback epoch at the actual Store commit.
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                    newer = await idle_hello(new, 1)
                    with suppress(ConnectionError, RuntimeError):
                        await old.send_json(stale_receipt)
                    await no_wire(new)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                    await wake(new, newer)
                    await _capture(new, silent=True)
                    await playback(new)
                    await expect_badge(new, newer, 0)
                    assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            finally:
                unblock_read.set()
                unblock_close_response.set()
                await failed.close()
                await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("address_device", [False, True])
async def test_real_partner_admission_order_and_shared_turn_attribution(device_runtime, monkeypatch, address_device):
    """The later hardware wake joins the older Web input without borrowing its speech."""
    from types import SimpleNamespace
    from core.handlers import device_idle
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from storage import room_numbers
    from storage.models import messages

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=15)
    # Age the reservation on the same fixture clock that stamped its admission.
    monkeypatch.setattr(deliveries, "datetime", device_idle.datetime)
    manager = runtime.controller.session_turns
    service = runtime.controller.agent_service
    # This fixture substitutes the AgentService shell. Expose its actual Vibey
    # run to the production steering adapter, as a normal runtime gate does.
    native_start = service.mark_runtime_turn_started
    service._turn_gates = {}

    def started(context, **kwargs):
        token = context.platform_specific.setdefault("agent_runtime_turn_token", context.platform_specific["turn_token"])
        service._turn_gates[runtime.session_id] = SimpleNamespace(
            backend="vibey", token=token, runtime_started=True, context=context, agent=runtime.harness.agent)
        return native_start(context, **kwargs)

    service.mark_runtime_turn_started = started
    with runtime.engine.begin() as conn:
        older = admit_input(conn, InputEnvelope(session_id=runtime.session_id, scope_id=None,
            sender=InputSender("user"), kind="user", provenance=InputProvenance(source="web_composer"),
            dispatch_text="Earlier Web question", text="Earlier Web question", to_bot=True),
            delivery_id=deliveries.new_delivery_id()).delivery

    def device_delivery():
        with runtime.engine.connect() as conn:
            return conn.execute(select(message_deliveries).where(
                message_deliveries.c.session_id == runtime.session_id,
                message_deliveries.c.id != older["id"])).mappings().first()

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            rid = await _capture(ws)
            # The later hardware handoff is awakened first. The actual P1
            # admission must wait for the previous durable partner reservation.
            await _until(lambda: older["id"] in manager._input_waiters, "hardware waits for older Web admission")
            assert not runtime.entered.is_set()
            newer = device_delivery()
            assert newer["state"] == "reserved"
            assert runtime.controller.device_sessions.wakes.submit(runtime.session_id, older["id"])
            await asyncio.wait_for(runtime.entered.wait(), 5)
            await _until(lambda: device_delivery()["state"] == "accepted", "actual Vibey steer accepted")
            with runtime.engine.connect() as conn:
                first = deliveries.get_delivery(conn, older["id"])
                second = deliveries.get_delivery(conn, newer["id"])
                turn = deliveries.get_turn(conn, first["turn_id"])
                assert first["state"] == second["state"] == "accepted"
                assert turn["initial_delivery_id"] == first["id"] and first["turn_id"] == second["turn_id"]
                first_number = room_numbers.number_for(conn, runtime.session_id, first["message_id"])
                second_number = room_numbers.number_for(conn, runtime.session_id, second["message_id"])
                assert first_number < second_number
                original_at = deliveries.initial_delivery_event(second)["at"]
            # The real foreground reply command writes the attribution. Shared
            # speech (and speech explicitly addressed to the earlier input)
            # cannot be counted or consumed by the CoreS3 steer.
            replies = [ToolCallBlock(id="send_web", name="bash", arguments={"message": "Web answer.", "address": f"main/{first_number}"}),
                       ToolCallBlock(id="send_shared", name="bash", arguments={"message": "Shared answer."})]
            if address_device:
                replies.append(ToolCallBlock(id="send_device", name="bash", arguments={"message": SHORT, "address": f"main/{second_number}"}))
            assert len(runtime.harness.provider.scripts) == 2  # Held tool consumed the first script.
            runtime.harness.provider.scripts[0] = [Done(assistant("", calls=tuple(replies)))]
            following = await _drain(ws)
            await _capture(ws, silent=True, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            # submitted_at is not the original admission clock. Introduce a
            # later changed presentation time; it may not alter the exception.
            with runtime.engine.begin() as conn:
                conn.execute(message_deliveries.update().where(message_deliveries.c.id == second["id"]).values(
                    submitted_at=(completed + timedelta(hours=1)).isoformat()))
            clock[0] = completed
            runtime.release.set()
            await asyncio.wait_for(runtime.finished.wait(), 3)
            await _until(lambda: runtime.session_id not in manager.in_flight, "shared terminal committed", timeout=5)
            from core.agent_core.messages import UserMessage

            seen_hardware = False
            for request in runtime.harness.provider.requests:
                inputs = [m for m in request.messages if isinstance(m, UserMessage)]
                assert request.reasoning_effort is None
                assert "Earlier Web question" in str(inputs[0]) and "one short spoken sentence" not in str(inputs[0])
                if len(inputs) > 1:
                    assert len(inputs) == 2 and str(inputs[1]).count("one short spoken sentence") == 1
                    seen_hardware = True
            assert seen_hardware
            with runtime.engine.connect() as conn:
                terminal = deliveries.get_turn(conn, turn["id"])
                assert terminal["terminal_outcome"] == "completed"
                assert deliveries.initial_delivery_event(deliveries.get_delivery(conn, second["id"]))["at"] == original_at
                rows = conn.execute(select(messages).where(messages.c.session_id == runtime.session_id,
                    messages.c.type == "result")).mappings().all()
                assert {row["content_text"] for row in rows} >= {"Web answer.", "Shared answer."}
                addressed_ids = {row["id"] for row in rows if json.loads(row["metadata_json"]).get("answer_to") == second["message_id"]}
            await ws.send_json(end)
            if address_device:
                await expect_badge(ws, sid, 1)
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
                await playback(ws, notify_id=offer["notify_id"])
                await expect_badge(ws, sid, 0)
                assert runtime.speech_texts[-1] == SHORT
                assert set(_pending_window(runtime)["requests"][rid]["settled"]) == addressed_ids and len(addressed_ids) == 1
            else:
                await no_wire(ws, .5)
                assert not addressed_ids and not _pending_window(runtime)["requests"][rid]["settled"]
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]


@pytest.mark.skipif(not os.getenv("CORES3_IDLE_SOAK_SECONDS"), reason="Opt-in real-duration managed link soak")
async def test_real_managed_idle_link_soak(device_runtime):
    """Wall-clock acceptance; no shortened heartbeat, timer or mock connection."""
    import time

    runtime = device_runtime
    seconds = int(os.environ["CORES3_IDLE_SOAK_SECONDS"])
    assert seconds >= 60
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            started = last = time.monotonic()
            arrivals = []
            while time.monotonic() - started < seconds:
                event = await ws.receive_json(timeout=30)
                now = time.monotonic()
                assert event == {"type": "link", "state": "alive", "session_id": sid}
                arrivals.append(now - last)
                last = now
            assert max(arrivals) <= 30 and len(arrivals) >= seconds // 30
            print(f"Managed idle soak: {last - started:.1f}s, {len(arrivals)} alive frames, max interval {max(arrivals):.3f}s")
            await wake(ws, sid)
            await _capture(ws, silent=True)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            await ws.send_json(end)
            [current] = runtime.controller.device_sessions.conversations.values()
            await _until(lambda: current.idle, "same negotiated connection returns to idle")
            assert current.epoch == sid and not current.closed and not runtime.tool.calls


@pytest.mark.parametrize("change", ["expiry", "off", "unpair", "aba"])
async def test_live_badge_expires_or_is_invalidated_without_replaying_work(device_runtime, monkeypatch, change):
    from avibe_device import v2_service
    from avibe_device.v2 import Store
    from core.bots import BotService
    from storage import voice_hardware_setting

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=1800)
    use_result(runtime, LONG)  # Web-only news also obeys the 24-hour lifetime.
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await no_wire(ws)
            owner = runtime.controller.device_sessions
            [conversation] = owner.conversations.values()
            if change == "expiry":
                clock[0] = completed + timedelta(hours=24) - timedelta(microseconds=1)
                conversation.signal.set()
                await no_wire(ws, .3)
                clock[0] = completed + timedelta(hours=24)
                await expect_badge(ws, sid, 0)  # Expiry itself schedules the scan.
                assert not _pending_window(runtime)["requests"][rid]["settled"]
            elif change == "off":
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, False)
                conversation.signal.set()
                assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert not _pending_window(runtime)
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, True)
            elif change == "unpair":
                await asyncio.to_thread(Store(root).unpair, conversation.binding.binding_id)
                assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                with pytest.raises(aiohttp.WSServerHandshakeError) as refusal:
                    await client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
                assert refusal.value.status == 401
                board, base, pin = await _pair(client, root)
            else:
                # Exercise the real public target operation with the isolated
                # listener stopped, including both target commits in the ABA.
                listeners = runtime.controller.device_listeners
                child = listeners._launches[voicebox_settings.DEFAULT_MODEL][1]
                await asyncio.to_thread(v2_service.stop, root)
                await asyncio.to_thread(child.wait, timeout=5)
                with BotService() as bots:
                    other = bots.create_bot(display_name="Other", handle="other")
                    bots.store.update(other.agent.name, model="test-model")
                await asyncio.to_thread(v2_service.target, root, bot="other")
                await asyncio.to_thread(v2_service.target, root, bot="main")
                await listeners.ensure_async(voicebox_settings.DEFAULT_MODEL)
                address = v2_service.status(root)["listener"]
                base = f'https://127.0.0.1:{address["port"]}/device/v2'
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            newer = await idle_hello(new, 0)
            await no_wire(new)
            await wake(new, newer)
            await _capture(new, silent=True)
            end = await new.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": newer}
            await new.send_json(end)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
        assert len(runtime.tool.calls) == 1


async def test_localized_notice_stage_timing_and_nonsettling_drain(device_runtime, monkeypatch):
    """The simulated chime ready is measured separately from actual host TTS and first frame."""
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, MULTI)
    root = voicebox_settings.state_dir()
    log_path = root / "plugin.log"

    def notification_log():
        return next((row for line in log_path.read_text().splitlines() if (row := json.loads(line)).get("action") == "notify"), None)

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            runtime.controller.config.language = "zh"
            await ws.send_json(end)
            await await_commit(runtime, clock, completed)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await asyncio.sleep(.2)  # Simulated board chime and drain, not acoustic evidence.
            await ready(ws, offer)
            await playback(ws, notify_id=offer["notify_id"])
            await _until(lambda: notification_log() is not None, "actual child notification diagnostics")
            row = notification_log()
            stages = ["selection_ms", "first_audio_validated_ms", "notify_start_ms", "notify_ready_ms", "playback_started_ms", "first_frame_ms"]
            assert row["kind"] == "notice" and row["outcome"] == "ok"
            assert [row[key] for key in stages] == sorted(row[key] for key in stages)
            print("Actual managed commit-to-notice stage milliseconds (fake TTS, simulated chime):", {key: row[key] for key in stages})
            assert runtime.speech_texts[-1] == "Vibey办好了。"
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await no_wire(ws, .3)


async def test_real_commit_callback_cannot_transfer_opportunity_to_new_epoch(device_runtime, monkeypatch):
    import threading

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    owner = runtime.controller.device_sessions
    observed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    after = owner.after_terminal

    def delayed(token, turn_id):
        # The real writer has already committed. Pause just the optional
        # callback, not the authoritative write or a notification worker.
        with runtime.engine.connect() as conn:
            assert deliveries.get_turn(conn, turn_id)["terminal_outcome"] == "completed"
        loop.call_soon_threadsafe(observed.set)
        assert release.wait(6)
        after(token, turn_id)

    monkeypatch.setattr(owner, "after_terminal", delayed)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, _ = await begin_work(old, sid, runtime)
            clock[0] = completed
            runtime.release.set()
            try:
                await asyncio.wait_for(observed.wait(), 3)
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                    newer = await idle_hello(new, 1)
                    release.set()
                    await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight, "late commit callback finished")
                    assert newer != sid
                    await no_wire(new, .5)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                    await wake(new, newer)
                    await _capture(new, silent=True)
                    await playback(new)
                    await expect_badge(new, newer, 0)
                    assert _pending_window(runtime)["requests"][rid]["settled"]
            finally:
                release.set()


@pytest.mark.parametrize("reconnect_before_commit", [True, False])
async def test_quiet_recent_same_device_uses_epoch_that_spans_commit(device_runtime, monkeypatch, reconnect_before_commit):
    """A new live epoch can hear future work; reconnect never replays a completed offer."""
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=15)
    use_result(runtime, SHORT)
    owner = runtime.controller.device_sessions
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            earlier = await idle_hello(old)
            rid, _ = await begin_work(old, earlier, runtime)
        await _until(lambda: not owner.conversations, "old epoch retired before reconnect")
        if not reconnect_before_commit:
            await await_commit(runtime, clock, completed)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            later = await idle_hello(new, 0 if reconnect_before_commit else 1)
            assert later != earlier
            if reconnect_before_commit:
                original, turn = await await_commit(runtime, clock, completed)
                original_at = datetime.fromisoformat(deliveries.initial_delivery_event(original)["at"])
                assert (datetime.fromisoformat(turn["terminal_at"]) - original_at).total_seconds() == 15
                await expect_badge(new, later, 1)
                offer = await expect_notification(new, later)
                await ready(new, offer)
                receipt = await playback(new, notify_id=offer["notify_id"], drain=False)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await new.send_json(receipt)
            else:
                await no_wire(new, .5)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                await wake(new, later)
                await _capture(new, silent=True)
                await playback(new)
            await expect_badge(new, later, 0)
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            assert runtime.speech_texts[-1] == SHORT
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("response", ["ready", "busy", "stale_ready"])
async def test_busy_without_wake_retries_once_with_its_own_ack(device_runtime, monkeypatch, response):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            first = await expect_notification(ws, sid)
            await ws.send_json({k: v for k, v in {**first, "state": "busy"}.items() if k != "mode"})
            await no_wire(ws, .25)  # Neither audio nor a tight retry.
            retry = await expect_notification(ws, sid)
            assert retry["notify_id"] != first["notify_id"]
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]  # Reuse prepared audio.
            if response == "ready":
                await ready(ws, retry)
                await playback(ws, notify_id=retry["notify_id"])
                await expect_badge(ws, sid, 0)
            elif response == "busy":
                await ws.send_json({k: v for k, v in {**retry, "state": "busy"}.items() if k != "mode"})
                await no_wire(ws, 1.25)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await wake(ws, sid)
                await _capture(ws, silent=True)
                await playback(ws)
                await expect_badge(ws, sid, 0)
            else:
                await ready(ws, first)
                frame = await ws.receive(timeout=4)
                assert frame.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                return
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("point,recent", [("prepared", False), ("ready", False), ("ready", True)])
async def test_host_zone_change_is_checked_before_notify_and_after_ready(device_runtime, monkeypatch, point, recent):
    import tzlocal.unix
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=None, completed_at="2026-12-29T14:00:00", seconds=15 if recent else 600)
    # Exercise the real tzlocal public reload, without altering the host zone or
    # leaving its process-local test cache behind for other tests.
    monkeypatch.setattr(tzlocal.unix, "_cache_tz", tzlocal.unix._cache_tz)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz_name", tzlocal.unix._cache_tz_name)
    monkeypatch.setenv("TZ", "UTC")
    use_result(runtime, SHORT)
    preparing, release = asyncio.Event(), asyncio.Event()
    actual = device_voice.cloud_audio
    expected = SHORT if recent else NOTICE

    async def held(config, action, value, **_):
        if action == "speech" and value == expected and point == "prepared":
            preparing.set()
            await release.wait()
        return await actual(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", held)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if point == "prepared":
                try:
                    await asyncio.wait_for(preparing.wait(), 3)
                    monkeypatch.setenv("TZ", "Asia/Tokyo")  # 14 UTC is 23 local.
                finally:
                    release.set()
            else:
                offer = await expect_notification(ws, sid)
                assert runtime.speech_texts[-1] == expected
                monkeypatch.setenv("TZ", "Asia/Tokyo")
                await ready(ws, offer)
                cancel = await ws.receive_json(timeout=4)
                assert cancel == {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
                await ws.send_json({**cancel, "state": "cancelled"})
            [owner] = runtime.controller.device_sessions.conversations.values()
            await _until(lambda: owner.envelope is None, "old zone's offer retired without playback")
            await no_wire(ws, .4)
            assert runtime.speech_texts[-1] == expected
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            clock[0] = datetime(2026, 12, 29, 23, tzinfo=timezone.utc)  # 08:00 in Tokyo.
            owner.signal.set()
            await no_wire(ws, .5)


async def test_valid_quiet_settings_recover_on_same_connection(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="invalid/zone", completed_at="2026-12-29T12:00:00", seconds=600)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            [owner] = runtime.controller.device_sessions.conversations.values()
            assert owner.quiet_policy is None
            runtime.controller.config.runtime.voice_hardware_timezone = "UTC"
            await _until(lambda: owner.quiet_policy is not None, "idle worker reloads the changed quiet settings", timeout=7)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await ready(ws, offer)
            await playback(ws, notify_id=offer["notify_id"])
            await no_wire(ws, .4)
            assert runtime.speech_texts[-1] == NOTICE
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_quiet_policy_worker_cannot_send_after_voice_off_commits(device_runtime, monkeypatch):
    import threading
    import tzlocal.unix
    from core.handlers import device_session
    from storage import voice_hardware_setting

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=None, completed_at="2026-12-29T14:00:00", seconds=15)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz", tzlocal.unix._cache_tz)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz_name", tzlocal.unix._cache_tz_name)
    monkeypatch.setenv("TZ", "UTC")
    use_result(runtime, SHORT)
    loop = asyncio.get_running_loop()
    resolving, release = asyncio.Event(), threading.Event()
    armed = False
    resolve = device_session.resolve_quiet_hours

    def blocked(settings):
        if armed:
            loop.call_soon_threadsafe(resolving.set)
            assert release.wait(4)
        return resolve(settings)

    monkeypatch.setattr(device_session, "resolve_quiet_hours", blocked)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            _, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            armed = True
            await ready(ws, offer)
            try:
                await asyncio.wait_for(resolving.wait(), 3)
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, False)
            finally:
                release.set()
            reply = await ws.receive(timeout=5)
            if reply.type == aiohttp.WSMsgType.TEXT:
                cancel = {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
                assert json.loads(reply.data) == cancel
                await ws.send_json({**cancel, "state": "cancelled"})
                reply = await ws.receive(timeout=5)
            assert reply.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            assert not _pending_window(runtime)
