"""Negotiated idle playback over the real managed TLS child and kernel UDS."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock
from storage import device_pending, message_deliveries as deliveries
from storage.models import message_deliveries, session_turns
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]
SHORT = "The check is done."
MULTI = "The check is done. Three files passed."
LONG = "The check is done. Three files passed. A third sentence remains."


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


async def playback(ws, *, notify_id=None, drain=True):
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
    (SHORT, "UTC", "2026-12-29T12:00:00", 600, "result"),
    (MULTI, "UTC", "2026-12-29T12:00:00", 600, "notice"),
    (LONG, "UTC", "2026-12-29T12:00:00", 600, "notice"),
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
                assert runtime.speech_texts[-1] == "Vibey is done."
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
            clock[0] = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
            await ready(ws, offer)
            if recent:
                await playback(ws, notify_id=offer["notify_id"])
                await expect_badge(ws, sid, 0)
                assert _pending_window(runtime)["requests"][rid]["settled"]
            else:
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
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00", seconds=1800)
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
            if fault == "busy":
                await wake(ws, sid)
                await ws.send_json({"type": "notify", "state": "busy", "session_id": sid, "notify_id": offer["notify_id"]})
                await _capture(ws, silent=True)
                await playback(ws)  # Device wake, never the refused notify.
                await expect_badge(ws, sid, 0)
                assert _pending_window(runtime)["requests"][rid]["settled"]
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
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=600)
    use_result(runtime, SHORT)
    actual = device_voice.cloud_audio
    entered, cancelled = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def slow(config, action, value):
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
