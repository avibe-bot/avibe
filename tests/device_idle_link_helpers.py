"""Shared helpers and constants for negotiated idle-link E2E tests."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock
from storage import device_pending, message_deliveries as deliveries
from storage.models import message_deliveries, session_turns
from tests.agent_core.fakes import assistant
from tests.test_device_host_compatibility import _capture, _drain
from tests.test_device_session_e2e import _until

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
