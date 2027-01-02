"""Synthetic Cloud replay through private IPC and the unchanged device codec."""
from __future__ import annotations

import asyncio
import base64
import json
import io
import math
import struct
import wave
import time
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import aiohttp
from aiohttp import web
import pytest

from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_voice import audio, controller, legacy_host, plugin, site  # noqa: F401
from tests.test_device_sentence_pipeline import FIRST, SECOND, Upstream, serving, start_turn

pytestmark = pytest.mark.usefixtures("legacy_host")


async def ignore_audio(*_):
    """Protocol-only cases observe terminal metadata separately from PCM."""


class Replay(Upstream):
    def __init__(self, mode="normal"):
        super().__init__()
        self.mode = mode
        self.release_input = asyncio.Event()
        self.release_response = asyncio.Event()
        self.response_sent = asyncio.Event()
        self.response_at = None
        self.input_sent = asyncio.Event()
        self.context_saved = asyncio.Event()
        self.context = []
        self.transitions = []
        self.uploads = []
        self.commits = 0
        self.closed = asyncio.Event()

    async def voice(self, request):
        assert request.headers["X-Vibe-Instance-Id"] == "synthetic"
        assert request.headers["X-Vibe-Device-Secret"] == "synthetic"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        try:
            start = await ws.receive_json()
            assert set(start) == {"type", "instructions"}
            assert start["type"] == "start"
            assert len(start["instructions"].encode()) <= 1024
            await ws.send_json({"type": "ready", "protocol": "avibe-device-voice-v1"})
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                frame = json.loads(message.data)
                turn = frame["turn_id"]
                if frame["type"] == "audio":
                    pcm = base64.b64decode(frame["audio"], validate=True)
                    assert 2 <= len(pcm) <= 49152 and len(pcm) % 2 == 0
                    self.uploads.append(pcm)
                    continue
                if frame["type"] == "handoff_context":
                    self.context.append(frame["text"])
                    self.transitions.append(frame.get("transition"))
                    await ws.send_json({"type": "context_saved", "turn_id": turn})
                    self.context_saved.set()
                    continue
                assert frame["type"] == "commit"
                self.commits += 1
                if self.mode == "early_error":
                    await ws.send_json({"type": "error", "turn_id": turn, "code": "upstream_unavailable"})
                    break
                await asyncio.sleep(0.04)
                if self.mode.startswith("stream"):
                    for _ in range(12 if self.mode == "stream_queued_error" else 4):
                        await ws.send_json({"type": "audio", "turn_id": turn,
                                            "audio": base64.b64encode(b"\0\0" * 3600).decode()})
                        await asyncio.sleep(0.01)
                    await self.release_response.wait()
                    if self.mode in {"stream_error", "stream_queued_error"}:
                        await ws.send_json({"type": "error", "turn_id": turn, "code": "upstream_unavailable"})
                        break
                    await asyncio.sleep(0.5)
                    await ws.send_json({"type": "audio", "turn_id": turn,
                                        "audio": base64.b64encode(b"\0\0" * 14400).decode()})
                elif self.mode != "function_only":
                    await ws.send_json({"type": "audio", "turn_id": turn,
                                        "audio": base64.b64encode(b"\0\0" * 2880).decode()})
                response = {"type": "response", "turn_id": turn,
                            "transcript": "" if self.mode == "function_only" else "A complete reply."}
                if self.mode in {"handoff", "unknown_function", "function_only"}:
                    response["handoff"] = {
                        "name": "shell" if self.mode == "unknown_function" else "ask_vibey",
                        "question": "A synthetic consultation",
                    }
                await ws.send_json(response)
                self.response_at = time.monotonic()
                self.response_sent.set()
                if self.mode == "unknown_function":
                    break
                await self.release_input.wait()
                if self.mode == "late_error":
                    await ws.send_json({"type": "error", "turn_id": turn, "code": "upstream_unavailable"})
                    break
                utterance = {"late_handoff": "Ask Vibey.", "farewell": " Good—bye! "}.get(self.mode, "Hello.")
                await ws.send_json({"type": "turn_done", "turn_id": turn, "input_transcript": utterance})
                self.input_sent.set()
        except (ConnectionError, RuntimeError):
            pass
        finally:
            self.closed.set()
            await ws.close()
        return ws


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "handoff", "function_only", "projected_handoff", "late_handoff",
                                  "early_error", "late_error", "unknown_function", "farewell"])
async def test_replay_routing_and_drained_transcripts(plugin, controller, monkeypatch, tmp_path, mode):  # noqa: F811
    from avibe_device.codec import Codec

    replay = Replay("handoff" if mode == "projected_handoff" else mode)
    original_answer = FIRST + SECOND
    if mode == "projected_handoff":
        from tests.test_device_chat import served_headers, text_stream

        original_answer = "**第一句**话。<silent>Hidden.</silent>" + SECOND

        async def projected_model(request):
            body = await request.json()
            assert not body.get("tools") and not body.get("functions")
            return web.Response(body=text_stream(original_answer), headers=served_headers())

        replay.model = projected_model
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, stopped = await start_turn(client, runtime)
            try:
                tts = await ws.receive_json(timeout=5)
                assert (tts["type"], tts["state"]) == ("tts", "start")
                await ws.send_json({**tts, "type": "playback", "state": "started"})
                frame = await ws.receive(timeout=5)
                assert frame.type == aiohttp.WSMsgType.BINARY
                conversation_id = controller.device_chat.active.id
                first_frame = time.monotonic() - stopped
                assert not replay.input_sent.is_set()
                if mode not in {"early_error", "unknown_function"}:
                    # A blocked final input event cannot hold back complete speech.
                    assert not replay.release_input.is_set()
                    assert first_frame < 1.0
                replay.release_input.set()
                decoder = Codec()
                assert len(decoder.decode(frame.data)) == 1920
                packets = 1
                while True:
                    frame = await ws.receive(timeout=5)
                    if frame.type == aiohttp.WSMsgType.TEXT:
                        assert json.loads(frame.data) == {**tts, "state": "stop"}
                        break
                    assert frame.type == aiohttp.WSMsgType.BINARY
                    assert len(decoder.decode(frame.data)) == 1920
                    packets += 1
                await ws.send_json({**tts, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                followup = await ws.receive(timeout=5)
                if mode == "farewell":
                    # The legacy transcript arrives after PCM can already play.
                    assert followup.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                else:
                    assert followup.type == aiohttp.WSMsgType.TEXT
                    assert json.loads(followup.data)["type"] == "listen"
                record = controller.device_chat.history(conversation_id)
                assert record["version"] == 2
                turn, = record["turns"]
                assert turn["playback_status"] == "drained"
                assert turn["status"] == "completed"
                assert replay.commits == 1 and replay.uploads
                if mode in {"normal", "farewell"}:
                    assert packets == 2 and replay.synthesis == []
                    assert turn["route"] == "realtime" and not turn["handoff"]
                    assert turn["input"] == ("Good—bye!" if mode == "farewell" else "Hello.")
                    assert turn["vibey_output"] is None
                    assert turn["spoken_transcript"] == "A complete reply."
                elif mode in {"handoff", "function_only", "projected_handoff", "late_handoff"}:
                    await asyncio.wait_for(replay.context_saved.wait(), 3)
                    assert replay.context == [original_answer]
                    assert turn["handoff"] and turn["post_response_handoff"] == (mode == "late_handoff")
                    assert turn["vibey_output"] == original_answer
                    if mode == "function_only":
                        assert turn["spoken_transcript"].startswith(replay.transitions[0])
                    else:
                        assert turn["spoken_transcript"].startswith("A complete reply.")
                    assert turn["spoken_transcript"].endswith(FIRST + SECOND)
                    assert "Hidden" not in turn["spoken_transcript"]
                    assert packets == (8 if mode == "late_handoff" else 6)
                    assert bool(replay.transitions[0]) == (mode in {"function_only", "late_handoff"})
                else:
                    assert turn["route"] == "fallback" and turn["fallback"]
                    assert turn["vibey_output"] == FIRST + SECOND
                    assert turn["spoken_transcript"] == (
                        ("A complete reply." if mode == "late_error" else "") + FIRST + SECOND)
                    assert packets == (6 if mode == "late_error" else 4)
                assert controller.scheduled_task_service.request_store.list_runs() == []
                print(f"synthetic mode={mode} first_frame={first_frame:.3f}s packets={packets}")
            finally:
                replay.release_input.set()
                await ws.close()


def _identify_speech(replay, tones):
    """Give each synthetic sentence two distinguishable 60 ms frames."""
    original = replay.speech

    async def speech(request):
        response = await original(request)
        hz = tones[(await request.json())["text"]]
        samples = (int(6000 * math.sin(2 * math.pi * hz * i / 24000)) for i in range(2880))
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(struct.pack("<2880h", *samples))
        response.body = out.getvalue()
        return response

    replay.speech = speech


def _frame_hz(pcm):
    assert len(pcm) == 1920
    # Count rising zero crossings in the last 40 ms, clear of the transition.
    samples = struct.unpack("<960h", pcm)[320:]
    return 25 * sum(a < 0 <= b for a, b in zip(samples, samples[1:]))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stream", "stream_error", "stream_queued_error", "stream_abort"])
async def test_pcm_segments_play_before_response_and_failure_retains_only_sent_segments(
        plugin, controller, monkeypatch, tmp_path, mode):  # noqa: F811
    from avibe_device.codec import Codec

    replay = Replay(mode)
    _identify_speech(replay, {FIRST: 400, SECOND: 800})
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, stopped = await start_turn(client, runtime)
            try:
                start = await ws.receive_json(timeout=5)
                await ws.send_json({**start, "type": "playback", "state": "started"})
                frame = await ws.receive(timeout=5)
                assert frame.type == aiohttp.WSMsgType.BINARY
                first_segment = time.monotonic() - stopped
                assert not replay.response_sent.is_set() and not replay.input_sent.is_set()
                conversation_id = controller.device_chat.active.id
                if mode == "stream_abort":
                    await ws.send_json({"type": "abort", "session_id": start["session_id"]})
                    while (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.BINARY:
                        pass
                    assert replay.synthesis == []
                    return
                replay.release_response.set()
                replay.release_input.set()
                decoder = Codec()
                wire = [_frame_hz(decoder.decode(frame.data))]
                while True:
                    frame = await ws.receive(timeout=5)
                    if frame.type == aiohttp.WSMsgType.TEXT:
                        assert json.loads(frame.data) == {**start, "state": "stop"}
                        break
                    assert frame.type == aiohttp.WSMsgType.BINARY
                    wire.append(_frame_hz(decoder.decode(frame.data)))
                assert len(wire) == (20 if mode == "stream" else 14)
                await ws.send_json({**start, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                assert (await ws.receive_json(timeout=5))["type"] == "listen"
                record = controller.device_chat.history(conversation_id)["turns"][0]
                assert record["playback_status"] == "drained"
                if mode == "stream":
                    complete_response = replay.response_at - stopped
                    assert complete_response - first_segment >= 0.45
                    assert record["spoken_transcript"] == "A complete reply."
                    assert record["spoken_transcript_complete"]
                    timing = next(fields for action, fields in runtime.records if action == "turn")
                    assert timing["first_frame_ms"] < timing["realtime_response_ms"]
                    print(f"synthetic first_segment={first_segment:.3f}s complete_response={complete_response:.3f}s "
                          f"saved={complete_response-first_segment:.3f}s; 600-ms PCM segments")
                else:
                    assert record["fallback"] and record["spoken_transcript"] is None
                    assert not record["spoken_transcript_complete"]
                    assert record["confirmed_spoken_text"] == FIRST + SECOND
                    assert record["played_segments"] == (["s1", "s4", "s5"] if mode == "stream_queued_error"
                                                          else ["s1", "s2", "s3"])
                    assert replay.commits == 1 and Counter(replay.synthesis) == Counter([FIRST, SECOND])
                    assert wire[-4:] == pytest.approx([400, 400, 800, 800], abs=75)
            finally:
                replay.release_response.set()
                replay.release_input.set()
                await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recognition", ["farewell", "new_farewell", "empty", "refusal"])
async def test_partial_realtime_receipt_survives_a_fallback_without_an_answer(
        plugin, controller, monkeypatch, tmp_path, recognition):  # noqa: F811
    replay = Replay("stream_error")

    async def transcribe(_):
        if recognition == "refusal":
            await asyncio.sleep(0.06)
            return web.Response(status=503)
        return web.json_response({"text": {"farewell": "先不聊了", "new_farewell": "退 下吧。"}.get(recognition, "")})

    replay.transcribe = transcribe
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                start = await ws.receive_json(timeout=5)
                await ws.send_json({**start, "type": "playback", "state": "started"})
                assert (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.BINARY
                conversation_id = controller.device_chat.active.id
                replay.release_response.set()
                packets = 1
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.TEXT:
                        assert json.loads(message.data) == {**start, "state": "stop"}
                        break
                    assert message.type == aiohttp.WSMsgType.BINARY
                    packets += 1
                assert packets == 10 and replay.synthesis == []
                await ws.send_json({**start, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                next_event = await ws.receive(timeout=5)
                if recognition in {"farewell", "new_farewell"}:
                    assert next_event.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                else:
                    assert next_event.type == aiohttp.WSMsgType.TEXT
                    assert json.loads(next_event.data)["type"] == "listen"
                if recognition == "refusal":
                    # Playback owns the wire phase; STT still needs its own elapsed time.
                    timing = next(fields for action, fields in runtime.records if action == "turn")
                    assert timing.get("stt_ms", 0) >= 50 and timing["stt_failure"] == 503
                record = controller.device_chat.history(conversation_id)["turns"][0]
                assert record["playback_status"] == "drained"
                assert record["route"] == "fallback" and record["fallback"]
                assert record["status"] == {"farewell": "farewell", "new_farewell": "farewell",
                                            "empty": "not_heard", "refusal": "incomplete"}[recognition]
                assert record["spoken_transcript"] is None and not record["spoken_transcript_complete"]
            finally:
                replay.release_response.set()
                replay.release_input.set()
                await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "expected"), [
    (404, 404), ("model_service_not_configured", "not_configured"),
    (401, 401), (429, 429), (503, 503), ("upstream_unavailable", "upstream"),
    ("closed", "network"), ("bad_json", "protocol"), ("unknown", "protocol"),
    ("wrong_turn", "protocol"), ("after_ready", "upstream"),
])
async def test_only_definitive_start_failures_skip_the_next_connection(
        plugin, controller, monkeypatch, tmp_path, fault, expected):  # noqa: F811
    from avibe_device.host import HostFailure

    attempts = []
    now = 100.0
    monkeypatch.setattr("core.handlers.device_realtime.monotonic", lambda: now, raising=False)
    upstream = Replay()
    upstream.release_input.set()

    async def voice(request):
        attempts.append(request.path)
        if len(attempts) > 1:
            return await Replay.voice(upstream, request)
        if isinstance(fault, int):
            return web.Response(status=fault, text="private error")
        if fault == "after_ready":
            ws, rid = await accepted(request)
            await ws.send_json({"type": "error", "code": "model_service_not_configured", "turn_id": rid})
            await ws.close()
            return ws
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        frame = {"type": "error", "code": fault}
        if fault == "wrong_turn":
            frame.update(code="model_service_not_configured", turn_id="stale")
        if fault == "bad_json":
            await ws.send_str("private error")
        elif fault != "closed":
            await ws.send_json(frame)
        await ws.close()
        return ws

    upstream.voice = voice
    async with serving(controller, monkeypatch, tmp_path, upstream) as runtime:
        host = runtime.host
        wav = base64.b64encode(audio(rate=16000)).decode()

        async def attempt(fallback):
            cid = (await host.call("open", device_id="board"))["conversation_id"]
            rid = str(uuid4())
            try:
                result = host.voice_turn(cid, rid, wav, emit=ignore_audio)
                if not fallback:
                    assert (await result)["outcome"] == "played"
                    return
                with pytest.raises(HostFailure) as failure:
                    await result
                assert failure.value.reason == "voice_upstream_unavailable"
                response = await host.call("transcribe", conversation_id=cid, request_id=rid, audio=wav)
                assert response["text"] == "Synthetic question"
                return getattr(failure.value, "detail", None)
            finally:
                await host.call("close", conversation_id=cid)

        first = await attempt(True)
        if fault in (404, "model_service_not_configured"):
            now += 29
            second = await attempt(True)
            assert len(attempts) == 1 and second == "cooldown"
            now += 1
        await attempt(False)
        assert len(attempts) == 2 and upstream.commits == 1
        assert first == expected


@pytest.mark.asyncio
async def test_cooldown_never_suppresses_a_different_instance_or_endpoint(monkeypatch):
    attempts = []

    async def missing(request):
        attempts.append((request.headers["X-Vibe-Instance-Id"], request.path))
        return web.Response(status=404)

    async with transport(monkeypatch, missing) as session:
        from core.audio_asr import AudioAsrService

        runtime = AudioAsrService(None)._runtime_config()
        monkeypatch.setattr(AudioAsrService, "_runtime_config", lambda _: runtime)
        base = runtime.base_url
        for instance, suffix in [("one", ""), ("two", ""), ("two", "/other")]:
            runtime.instance_id = instance
            runtime.base_url = base + suffix
            with pytest.raises(ValueError, match="voice_upstream_unavailable") as failure:
                await session.turn(str(uuid4()), audio(16000), ignore_audio, ignore_audio)
            assert failure.value.detail == 404
            assert session.client is None and session.socket is None
        # The new endpoint returns the router's own 404, not the cached decision.
        assert [key for key, _ in attempts] == ["one", "two"]


@pytest.mark.asyncio
async def test_failed_stt_keeps_elapsed_time_and_separate_safe_causes(
        plugin, controller, monkeypatch, tmp_path):  # noqa: F811
    from avibe_device import server

    monkeypatch.setattr(server, "SHORT_CLIP_FRAMES", 0)
    upstream = Upstream()  # Missing realtime route, then a distinct delayed STT failure.

    async def transcribe(request):
        await request.read()
        await asyncio.sleep(0.06)
        return web.Response(status=502, text="private provider message")

    upstream.transcribe = transcribe
    async with serving(controller, monkeypatch, tmp_path, upstream) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                assert (await ws.receive(timeout=5)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            finally:
                await ws.close()
        turn, = [fields for action, fields in runtime.records if action == "turn"]
        assert (turn["phase"], turn["host_reason"]) == ("stt", "voice_upstream_unavailable")
        assert turn["stt_ms"] >= 50
        assert (turn["realtime_failure"], turn["stt_failure"]) == (404, 502)
        assert "private provider message" not in json.dumps(runtime.records)


@asynccontextmanager
async def transport(monkeypatch, handler):
    from core.handlers.device_realtime import RealtimeSession

    app = web.Application()
    app.router.add_get("/v1/voice/conversations", handler)
    runner, port = await site(app)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="synthetic", device_secret="synthetic"))
    session = RealtimeSession(None, "Synthetic persona")
    try:
        yield session
    finally:
        await session.close()
        await runner.cleanup()


async def accepted(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    assert (await ws.receive_json())["type"] == "start"
    await ws.send_json({"type": "ready", "protocol": "avibe-device-voice-v1"})
    while True:
        value = await ws.receive_json()
        if value["type"] == "commit":
            return ws, value["turn_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["odd_pcm", "oversized_output", "bad_base64", "wrong_turn", "unknown_function",
                                  "extra_keys", "done_before_response", "missing_done", "duplicate_response"])
async def test_transport_rejects_invalid_replay_and_discards_socket(monkeypatch, fault):
    released = []

    async def handler(request):
        ws, turn = await accepted(request)
        chunk = {"type": "audio", "turn_id": turn, "audio": "AAA="}
        response = {"type": "response", "turn_id": turn, "transcript": "Hi."}
        if fault == "odd_pcm":
            chunk["audio"] = "AA=="
        elif fault == "oversized_output":
            chunk["audio"] = base64.b64encode(b"\0" * (24000 * 2 * 30 + 2)).decode()
        elif fault == "bad_base64":
            chunk["audio"] = "not base64!"
        elif fault == "wrong_turn":
            chunk["turn_id"] = "previous"
        elif fault == "unknown_function":
            response["handoff"] = {"name": "run_tool", "question": "run"}
        elif fault == "extra_keys":
            response["tool"] = "unrequested"
        try:
            if fault == "done_before_response":
                await ws.send_json({"type": "turn_done", "turn_id": turn, "input_transcript": "Hi"})
            else:
                await ws.send_json(chunk)
                await ws.send_json(response)
                if fault == "duplicate_response":
                    await ws.send_json(response)
        finally:
            await ws.close()
        return ws

    async def emit(value):
        released.append(value)

    async with transport(monkeypatch, handler) as session:
        with pytest.raises(ValueError):
            await session.turn(str(uuid4()), audio(rate=16000), emit, ignore_audio)
        assert session.socket is None and session.client is None
    assert len(released) == (1 if fault in {"missing_done", "duplicate_response"} else 0)


@pytest.mark.asyncio
async def test_credentials_do_not_follow_redirects(monkeypatch):
    reached = []

    async def redirected(request):
        reached.append(dict(request.headers))
        return web.Response()

    other = web.Application()
    other.router.add_get("/redirected", redirected)
    runner, port = await site(other)

    async def handler(_):
        raise web.HTTPFound(f"http://127.0.0.1:{port}/redirected")

    async def emit(_):
        pytest.fail("A redirect cannot produce speech")

    try:
        async with transport(monkeypatch, handler) as session:
            with pytest.raises(ValueError, match="voice_unavailable"):
                await session.turn(str(uuid4()), audio(rate=16000), emit, ignore_audio)
        assert reached == []
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_output_chunk_size_is_not_the_upload_frame_limit(monkeypatch):
    pcm = b"\0\0" * 48000  # Cloud preserves provider chunks; only uploads use 49,152 bytes.

    async def handler(request):
        ws, turn = await accepted(request)
        await ws.send_json({"type": "audio", "turn_id": turn, "audio": base64.b64encode(pcm).decode()})
        await ws.send_json({"type": "response", "turn_id": turn, "transcript": "A complete sentence."})
        await ws.send_json({"type": "turn_done", "turn_id": turn, "input_transcript": "Hi"})
        await ws.close()
        return ws

    emitted = []

    async def emit(_):
        pass

    async def collect_audio(wav, _):
        with wave.open(io.BytesIO(wav), "rb") as audio_file:
            assert audio_file.getframerate() == 24000
            emitted.append(audio_file.readframes(audio_file.getnframes()))

    async with transport(monkeypatch, handler) as session:
        await session.turn(str(uuid4()), audio(rate=16000), emit, collect_audio)
    assert len(emitted) == 4 and b"".join(emitted) == pcm


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cancel", "timeout"])
async def test_incomplete_turn_closes_and_joins_transport(monkeypatch, end):
    entered, closed = asyncio.Event(), asyncio.Event()

    async def handler(request):
        ws, _ = await accepted(request)
        entered.set()
        async for _ in ws:
            pass
        closed.set()
        return ws

    async def emit(_):
        pytest.fail("An unfinished turn has no response")

    if end == "timeout":
        monkeypatch.setattr("core.handlers.device_realtime.REALTIME_SECONDS", 0.2)
    async with transport(monkeypatch, handler) as session:
        task = asyncio.create_task(session.turn(str(uuid4()), audio(rate=16000), emit, ignore_audio))
        await asyncio.wait_for(entered.wait(), 3)
        if end == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if end == "cancel" else asyncio.TimeoutError):
            await task
        await asyncio.wait_for(closed.wait(), 3)
        assert session.socket is None and session.client is None


@pytest.mark.asyncio
@pytest.mark.parametrize("save_context", [False, True])
async def test_next_turn_reuses_session_after_context_ack(monkeypatch, save_context):
    replay = Replay("handoff" if save_context else "normal")
    replay.release_input.set()

    async def emit(_):
        pass

    async with transport(monkeypatch, replay.voice) as session:
        first_id = str(uuid4())
        await session.turn(first_id, audio(rate=16000), emit, ignore_audio)
        original = session.socket
        if save_context:
            session.save_context(first_id, "Original Vibey answer.")
        await session.turn(str(uuid4()), audio(rate=16000), emit, ignore_audio)
        assert session.socket is original and replay.commits == 2
        assert replay.context == (["Original Vibey answer."] if save_context else [])


def test_version_one_transcript_remains_readable(controller):  # noqa: F811
    from core.handlers.device_chat import DeviceChat, LEGACY_POLICY

    chat = DeviceChat(controller)
    identity = str(uuid4())
    legacy = {"version": 1, "policy": LEGACY_POLICY, "conversation_id": identity,
              "turns": [{"input": "Hi", "output": "Hello", "status": "completed"}]}
    chat.root.mkdir(parents=True, exist_ok=True)
    (chat.root / f"{identity}.json").write_text(json.dumps(legacy))
    assert chat.history(identity) == legacy and chat.active is None


@pytest.mark.asyncio
async def test_context_update_failure_preserves_answer_and_next_turn_reconnects(monkeypatch):
    connections = 0

    async def handler(request):
        nonlocal connections
        connections += 1
        ws, turn = await accepted(request)
        await ws.send_json({"type": "audio", "turn_id": turn, "audio": "AAA="})
        await ws.send_json({"type": "response", "turn_id": turn, "transcript": "Hello."})
        await ws.send_json({"type": "turn_done", "turn_id": turn, "input_transcript": "Hi"})
        frame = await ws.receive()
        if frame.type == aiohttp.WSMsgType.TEXT:
            assert json.loads(frame.data)["type"] == "handoff_context"
        await ws.close()
        return ws

    emitted = []

    async def emit(value):
        emitted.append(value.transcript)

    async with transport(monkeypatch, handler) as session:
        turn = str(uuid4())
        await session.turn(turn, audio(rate=16000), emit, ignore_audio)
        session.save_context(turn, "Original answer.")
        await session.turn(str(uuid4()), audio(rate=16000), emit, ignore_audio)
        assert emitted == ["Hello.", "Hello."] and connections == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "deadline"])
async def test_consultation_uses_remaining_processing_budget_without_restarting_the_answer(
        plugin, controller, monkeypatch, tmp_path, outcome):  # noqa: F811
    replay = Replay("handoff")
    replay.release_input.set()
    # The successful answer takes longer than the former 15-second combined
    # limit while remaining inside the listener's unchanged 40-second budget.
    replay.model_tail = 15.2 if outcome == "complete" else 1.2
    if outcome == "deadline":
        monkeypatch.setattr("avibe_device.server.PROCESS_SECONDS", 0.8)
    model_calls, transcriptions = [], []
    original_model = replay.model

    async def model(request):
        model_calls.append(True)
        return await original_model(request)

    async def transcribe(_):
        transcriptions.append(True)
        return web.json_response({"text": "Do not restart this consultation."})

    replay.model, replay.transcribe = model, transcribe
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                start = await ws.receive_json(timeout=5)
                await ws.send_json({**start, "type": "playback", "state": "started"})
                conversation_id = controller.device_chat.active.id
                packets = 0
                while True:
                    message = await ws.receive(timeout=20)
                    assert not transcriptions
                    if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}:
                        assert outcome == "deadline"
                        break
                    if message.type == aiohttp.WSMsgType.TEXT:
                        assert outcome == "complete"
                        assert json.loads(message.data) == {**start, "state": "stop"}
                        await ws.send_json({**start, "type": "playback", "state": "drained",
                                            "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                        assert (await ws.receive_json(timeout=5))["type"] == "listen"
                        break
                    assert message.type == aiohttp.WSMsgType.BINARY
                    packets += 1
                assert len(model_calls) == 1 and not transcriptions
                record = controller.device_chat.history(conversation_id)["turns"][0]
                assert record["handoff"] and not record["fallback"]
                if outcome == "complete":
                    assert packets == 6
                    assert record["status"] == "completed" and record["playback_status"] == "drained"
                    assert record["spoken_transcript"] == "A complete reply." + FIRST + SECOND
                else:
                    assert packets == 4
                    assert record["status"] == "incomplete" and record["playback_status"] == "interrupted"
                    assert controller.device_chat.active is None
                    turn = next(fields for action, fields in runtime.records if action == "turn")
                    assert turn["outcome"] == "deadline" and not turn.get("realtime_fallback")
            finally:
                await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "terminal", "language", "prefix", "notice"), [
    ("early_error", {"type": "error", "code": "upstream_http2_stream_error", "message": "PRIVATE"},
     "en", [FIRST], "The reply was interrupted."),
    ("function_only", {"type": "error", "code": "upstream_stream_read_error", "message": "PRIVATE"},
     "zh", ["我问问 Vibey。", FIRST], "回复中断了。"),
    ("early_error", {"type": "response.failed", "response": {"status": "failed", "error": {
        "code": "server_error", "message": "Our servers are currently overloaded. Please try again later.",
    }}}, "en", [FIRST], "The reply was interrupted."),
    ("early_error", None, "en", [], "The reply was interrupted."),
])
async def test_responses_disconnect_drains_playable_prefix_and_speaks_a_short_notice(
        plugin, controller, monkeypatch, tmp_path, route, terminal, language, prefix, notice):  # noqa: F811
    from avibe_device.codec import Codec
    from core.handlers import device_voice

    replay = Replay(route)
    replay.release_input.set()
    release_error = asyncio.Event()
    model_inputs, transcriptions = [], []
    bridge = "我问问 Vibey。"
    tones = {bridge: 400, FIRST: 800, notice: 1200}
    _identify_speech(replay, tones)
    if route == "function_only":
        # Finish the answer's synthesis before even sending the handoff request.
        answer_ready = asyncio.Event()
        cloud = device_voice.cloud_audio

        async def answer_first(config, action, value, **options):
            if action == "speech" and value == bridge:
                await answer_ready.wait()
            result = await cloud(config, action, value, **options)
            if action == "speech" and value == FIRST:
                answer_ready.set()
            return result

        monkeypatch.setattr(device_voice, "cloud_audio", answer_first)

    async def model(request):
        model_inputs.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        start = {"type": "response.output_item.added", "output_index": 0,
                 "item": {"type": "message", "id": "item-1", "role": "assistant", "content": []}}
        await response.write(f"data: {json.dumps(start)}\n\n".encode())
        deltas = [FIRST, "unfinished fragment"] if prefix else ["unfinished fragment"]
        for delta in deltas:
            event = {"type": "response.output_text.delta", "item_id": "item-1", "output_index": 0,
                     "content_index": 0, "delta": delta}
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
        await release_error.wait()
        if terminal:
            await response.write(f"data: {json.dumps(terminal)}\n\n".encode())
        return response

    async def transcribe(_):
        transcriptions.append(True)
        return web.json_response({"text": "A synthetic question"})

    replay.model, replay.transcribe = model, transcribe
    controller.config.language = language
    if not prefix:
        release_error.set()
    async with serving(controller, monkeypatch, tmp_path, replay, protocol="openai_responses") as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                start = await ws.receive_json(timeout=5)
                assert (start["type"], start["state"]) == ("tts", "start")
                await ws.send_json({**start, "type": "playback", "state": "started"})
                # Release the failure only once the first model sentence has
                # reached the device, past any spoken handoff.
                decoder = Codec()
                wire = []
                if prefix:
                    for _ in range(2 * len(prefix) - 1):
                        frame = await ws.receive(timeout=5)
                        assert frame.type == aiohttp.WSMsgType.BINARY
                        wire.append(_frame_hz(decoder.decode(frame.data)))
                    release_error.set()
                while True:
                    frame = await ws.receive(timeout=5)
                    if frame.type != aiohttp.WSMsgType.BINARY:
                        assert frame.type == aiohttp.WSMsgType.TEXT, "Speech closed before the interruption notice"
                        assert json.loads(frame.data) == {**start, "state": "stop"}
                        break
                    wire.append(_frame_hz(decoder.decode(frame.data)))
                assert len(wire) == 2 * (len(prefix) + 1)
                assert wire == pytest.approx([tones[text] for text in [*prefix, notice] for _ in range(2)], abs=75)
                await ws.send_json({**start, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                assert (await ws.receive_json(timeout=5))["type"] == "listen"
                assert Counter(replay.synthesis) == Counter([*prefix, notice])
                assert len(model_inputs) == replay.commits == 1
                assert len(transcriptions) == (1 if route == "early_error" else 0)
                turn = next(fields for action, fields in runtime.records if action == "turn")
                assert turn["outcome"] == "interrupted" and turn["host_reason"] == "chat_interrupted"
                record, = controller.device_chat.active.records
                assert record["status"] == "refused" and record["vibey_output"] is None
                assert record["confirmed_spoken_text"] == "".join(prefix)
                if prefix:
                    assert record["playback_status"] == "drained"
            finally:
                release_error.set()
                await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["tool", "model", "second_tts", "invalid_wav"])
async def test_consultation_failure_keeps_terminal_sentence_behavior(
        plugin, controller, monkeypatch, tmp_path, fault):  # noqa: F811
    replay = Replay("handoff")
    replay.fault = fault
    replay.release_input.set()
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                packets = 0
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}:
                        break
                    if message.type == aiohttp.WSMsgType.TEXT:
                        value = json.loads(message.data)
                        assert (value["type"], value["state"]) == ("tts", "start")
                        await ws.send_json({**value, "type": "playback", "state": "started"})
                    else:
                        assert message.type == aiohttp.WSMsgType.BINARY
                        packets += 1
                assert packets == 4  # Complete transition and first Vibey sentence.
            finally:
                await ws.close()
        turn = next(fields for action, fields in runtime.records if action == "turn")
        assert turn["outcome"] == "failed" and not turn.get("realtime_fallback")
        assert controller.scheduled_task_service.request_store.list_runs() == []
        assert controller.device_chat.active is None


@pytest.mark.asyncio
async def test_synthetic_realtime_first_frame_beats_the_serial_route(
        plugin, controller, monkeypatch, tmp_path):  # noqa: F811
    from avibe_device.codec import Codec

    replay = Replay()
    async with serving(controller, monkeypatch, tmp_path, replay) as runtime:
        opened = await runtime.host.call("open", device_id="synthetic-baseline")
        began = time.monotonic()
        text = await runtime.host.answer(opened["conversation_id"], str(uuid4()), "Synthetic question")
        speech = await runtime.host.call("speech", text=text)
        Codec().output_frames(base64.b64decode(speech["audio"]))
        baseline = time.monotonic() - began
        await runtime.host.call("close", conversation_id=opened["conversation_id"])
        async with aiohttp.ClientSession() as client:
            ws, stopped = await start_turn(client, runtime)
            try:
                start = await ws.receive_json(timeout=5)
                await ws.send_json({**start, "type": "playback", "state": "started"})
                assert (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.BINARY
                realtime = time.monotonic() - stopped
                assert realtime < baseline * 0.5, (baseline, realtime)
                assert not replay.input_sent.is_set()
                print(f"synthetic serial_answer_tts={baseline:.3f}s realtime_frame={realtime:.3f}s "
                      f"saved={baseline-realtime:.3f}s; excludes endpointing and serial ASR")
            finally:
                replay.release_input.set()
                await ws.close()
