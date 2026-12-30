"""Replay cloud frames against the isolated host parser with no network or device."""
import asyncio

import pytest

from core.handlers.device_voice import VoiceUpstreamFailure
from core.handlers.device_voice_route_v2 import PROTOCOL, PROTOCOL_HEADER, read_turn, require_ready

READY = {"type": "ready", "protocol": "avibe-device-voice-route-v2"}
TEXT = "  Check my calendar.  "
FINAL = {"type": "input_transcript", "turn_id": "t1", "transcript": TEXT}
DIRECT = {"type": "route", "turn_id": "t1", "decision": "direct", "route_ms": 210}
DELEGATE = {**DIRECT, "decision": "delegate", "question": "Send to another partner"}
AUDIO = {"type": "audio", "turn_id": "t1", "audio": "AAECAw=="}
RESPONSE = {"type": "response", "turn_id": "t1", "transcript": "Good morning."}
DONE = {"type": "turn_done", "turn_id": "t1", "input_transcript": TEXT}


def test_exact_ready_echo_required():
    assert PROTOCOL_HEADER == "X-Avibe-Device-Voice-Protocol"
    assert PROTOCOL == READY["protocol"]
    require_ready(READY)
    for old in [None, {"type": "ready"}, {**READY, "protocol": "avibe-device-voice-v1"}, {**READY, "extra": True}]:
        with pytest.raises(VoiceUpstreamFailure):
            require_ready(old)


async def replay(*frames):
    source = iter(frames)

    async def receive():
        return next(source, None)

    return await read_turn("t1", receive, deadline=asyncio.get_running_loop().time() + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [(DELEGATE, FINAL, DONE), (FINAL, DELEGATE, DONE)])
async def test_delegate_only_exposes_the_final_transcript(frames):
    turn = await replay(*frames)
    assert turn.decision == "delegate" and turn.transcript == TEXT and turn.response is None
    assert turn.route_ms == 210 and not hasattr(turn, "question")


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [(FINAL, DIRECT, AUDIO, RESPONSE, DONE), (DIRECT, AUDIO, RESPONSE, FINAL, DONE)])
async def test_direct_accepts_a_late_transcript_and_no_handoff(frames):
    turn = await replay(*frames)
    assert turn.decision == "direct" and turn.transcript == TEXT and turn.response == "Good morning."


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [
    (), (DELEGATE, DONE), (FINAL,), (FINAL, DONE), (DELEGATE, FINAL), (DELEGATE, {**DONE, "input_transcript": ""}),
    (DELEGATE, FINAL, {**DONE, "input_transcript": TEXT.strip()}),
    (DELEGATE, FINAL, AUDIO, DONE), (DELEGATE, FINAL, RESPONSE, DONE), (AUDIO, DIRECT, FINAL, DONE),
    (FINAL, DIRECT, RESPONSE, DONE), (FINAL, DIRECT, AUDIO, DONE),
    (FINAL, DIRECT, AUDIO, {**RESPONSE, "handoff": {}}, DONE),
    (FINAL, DIRECT, {**AUDIO, "audio": "AA=="}, RESPONSE, DONE), (FINAL, DIRECT, AUDIO, RESPONSE, AUDIO, DONE),
    (FINAL, FINAL, DELEGATE, DONE), (FINAL, DIRECT, DELEGATE, DONE), (FINAL, {**DIRECT, "decision": "other"}, DONE),
    (FINAL, {**DELEGATE, "route_ms": 1000}, DONE), (FINAL, {**DELEGATE, "route_ms": False}, DONE),
    (FINAL, {**DELEGATE, "destination": "other"}, DONE), ({**FINAL, "turn_id": "old"}, DELEGATE, DONE),
    ({**DELEGATE, "turn_id": "old"}, FINAL, DONE), (DELEGATE, FINAL, {**DONE, "turn_id": "old"}),
    ({"type": "error", "turn_id": "t1", "code": "route_timeout"},),
])
async def test_invalid_or_incomplete_turn_requires_fallback(frames):
    with pytest.raises(VoiceUpstreamFailure):
        await replay(*frames)


@pytest.mark.asyncio
async def test_incomplete_turn_deadline_cancels_receive():
    cancelled = asyncio.Event()

    async def receive():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(VoiceUpstreamFailure):
        await asyncio.wait_for(read_turn("t1", receive, deadline=asyncio.get_running_loop().time() + .1), 2)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_early_direct_pcm_expires_without_the_final_transcript(monkeypatch):
    from core.handlers import device_voice_route_v2

    monkeypatch.setattr(device_voice_route_v2, "ROUTE_WINDOW", .05)
    events = iter((DIRECT, AUDIO))
    exposed = []

    async def receive():
        next_frame = next(events, None)
        if next_frame is not None:
            return next_frame
        await asyncio.Event().wait()

    async def expose(value):
        exposed.append(value)
        return True

    with pytest.raises(VoiceUpstreamFailure) as caught:
        await read_turn("t1", receive, deadline=asyncio.get_running_loop().time() + 2,
                        on_direct=expose, on_audio=expose)
    assert caught.value.detail == "timeout" and exposed == []
