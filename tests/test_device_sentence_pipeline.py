"""Complete sentences cross the real model -> IPC -> WAV -> Opus path early."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import math
from pathlib import Path
import struct
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

import aiohttp
from aiohttp import web
import pytest
import uvicorn

from core.handlers.device_voice import SentenceProjection, speech_projection
from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_chat import SyntheticHub, served_headers
from tests.test_device_voice import audio, controller, legacy_host, plugin, site  # noqa: F401

pytestmark = pytest.mark.usefixtures("legacy_host")

FIRST = "第一句话。"
SECOND = "第二句话。"


@pytest.mark.parametrize("text", [
    FIRST + SECOND, "Hello! How are you?", "Hello. Next sentence.",
    "**Bold sentence.** Another sentence.", "<silent>Hidden.</silent>Visible.",
    "`code.` Actual prose.", "Go to example.com. Then continue.",
    "# Heading.\n\nBody.", "An unfinished fragment", "长" * 121 + "。", FIRST * 3,
])
def test_sentence_projection_is_complete_bounded_and_chunk_independent(text):
    # The property is checked at every possible two-chunk boundary, not merely
    # provider-friendly splits. Structured content must retain final projection.
    for split in range(len(text) + 1):
        projection = SentenceProjection()
        emitted = projection.feed(text[:split]) + projection.feed(text[split:])
        emitted += projection.finish(text)
        assert "".join(emitted) == speech_projection(text)
        assert len(emitted) <= 2 and len("".join(emitted)) <= 120
        assert all(sentence[-1] in "。！？.!?" for sentence in emitted)


def test_a_changed_final_projection_cannot_append_to_already_spoken_prose():
    projection = SentenceProjection()
    assert projection.feed(FIRST) == [FIRST]
    with pytest.raises(ValueError, match="speech_withheld"):
        projection.finish("<silent>" + FIRST + "</silent>")


class Upstream:
    """Local synthetic providers; no installed credentials or external traffic."""

    def __init__(self, *, fault=None, chunked=False):
        self.fault, self.chunked = fault, chunked
        self.model_tail = 0.6
        self.synthesis_delay = 0.2
        self.model_done = asyncio.Event()
        self.synthesis = []
        self.completed = []

    async def model(self, request):
        body = await request.json()
        assert not body.get("tools") and not body.get("functions")
        response = web.StreamResponse(headers=served_headers())
        await response.prepare(request)

        async def delta(value, finish=None):
            await response.write(("data: " + json.dumps({"choices": [
                {"index": 0, "delta": value, "finish_reason": finish}]}) + "\n\n").encode())

        try:
            await asyncio.sleep(0.03)
            # Splitting the final punctuation exercises actual provider deltas.
            await delta({"content": FIRST[:-1]})
            await delta({"content": FIRST[-1]})
            await asyncio.sleep(self.model_tail)
            if self.fault == "tool":
                await delta({"tool_calls": [{"index": 0, "id": "late-tool", "type": "function",
                                            "function": {"name": "bash", "arguments": "{}"}}]})
            elif self.fault == "model":
                await delta({}, "length")
            else:
                await delta({"content": SECOND})
                await delta({}, "stop")
            await response.write(b"data: [DONE]\n\n")
        except (ConnectionError, RuntimeError):
            pass  # The synthetic peer observes the product cancelling a failed turn.
        finally:
            self.model_done.set()
        return response

    async def speech(self, request):
        body = await request.json()
        assert set(body) == {"text"}  # Both Cloud TTS models use this same contract.
        text = body["text"]
        self.synthesis.append(text)
        if self.fault == "first_tts" or self.fault == "second_tts" and text == SECOND:
            return web.Response(status=503)
        await asyncio.sleep(self.synthesis_delay * (2 if text == FIRST + SECOND else 1))
        if self.fault == "invalid_wav" and text == SECOND:
            return web.Response(body=b"not a wave", content_type="audio/wav")
        wav = audio()
        if not self.chunked:
            self.completed.append(text)
            return web.Response(body=wav, content_type="audio/wav")
        response = web.StreamResponse(headers={"Content-Type": "audio/wav"})
        await response.prepare(request)
        await response.write(wav[:44])
        await asyncio.sleep(0.04)
        await response.write(wav[44:])
        self.completed.append(text)
        return response


@asynccontextmanager
async def serving(controller, monkeypatch, tmp_path, upstream, *, protocol="openai_chat"):
    from avibe_device.host import Host
    from avibe_device.pairing import Pairing
    from avibe_device import server
    from core.control_ipc import PosixUnixSocketHost
    from core.internal_server import create_app, _create_controller_loop_server

    cloud = web.Application()
    if hasattr(upstream, "voice"):
        cloud.router.add_get("/v1/voice/conversations", upstream.voice)
    cloud.router.add_post("/v1/responses" if protocol == "openai_responses" else "/v1/chat/completions", upstream.model)
    cloud.router.add_post("/v1/audio/speech", upstream.speech)
    cloud.router.add_post("/v1/audio/transcriptions",
                          getattr(upstream, "transcribe", lambda _: web.json_response({"text": "Synthetic question"})))
    cloud_runner, cloud_port = await site(cloud)

    class Hub(SyntheticHub):
        async def resolve_hop(self, model, **kwargs):
            return {**(await super().resolve_hop(model, **kwargs)), "protocol": protocol}

    controller.model_hub_runtime = Hub(f"http://127.0.0.1:{cloud_port}/v1")
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{cloud_port}", instance_id="synthetic", device_secret="synthetic"))
    records = []
    original = server.Conversation

    def recording(*args, **kwargs):
        return original(*args, **kwargs, diagnostics=lambda action, **fields: records.append((action, fields)))

    monkeypatch.setattr(server, "Conversation", recording)
    with tempfile.TemporaryDirectory(prefix="avpipe-", dir="/tmp") as directory:
        socket = Path(directory) / "ipc.sock"
        host = PosixUnixSocketHost(socket)
        bound = host.bind()
        host.publish(bound)
        ipc = _create_controller_loop_server(uvicorn.Config(
            create_app(controller, instance_id=host.instance_id, bearer_token=host.bearer_token),
            lifespan="off", log_config=None, log_level="critical"))
        task = asyncio.create_task(ipc.serve(sockets=[bound.listener]))
        device_runner = None
        try:
            async def ready():
                while not ipc.started:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(ready(), 5)
            monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(socket))
            pairing = Pairing(tmp_path / "plugin")
            token = pairing.pair("synthetic-board")
            pairing.enable(True)
            device_runner, port = await site(server.create_app(pairing, Host(), settling=0))
            yield SimpleNamespace(url=f"http://127.0.0.1:{port}/device/ws", records=records,
                                  headers={"Device-Id": "synthetic-board", "Authorization": "Bearer " + token}, host=Host())
        finally:
            if device_runner:
                await device_runner.cleanup()
            ipc.should_exit = True
            await asyncio.wait_for(task, 5)
            host.cleanup(bound)
            await cloud_runner.cleanup()


async def start_turn(client, runtime):
    from avibe_device.codec import Codec
    from avibe_device.server import AUDIO

    ws = await client.ws_connect(runtime.url, headers=runtime.headers)
    await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1}, "audio_params": AUDIO})
    hello = await ws.receive_json(timeout=5)
    await ws.send_json({"type": "listen", "state": "detect", "protocol_version": 1, "route_revision": 4,
                        "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"]})
    start = await ws.receive_json(timeout=5)
    await ws.send_json(start)
    codec = Codec()
    pcm = struct.pack("<960h", *[int(6000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(960)])
    for frame in [pcm] * 4 + [b"\0" * 1920] * 14:
        await ws.send_bytes(codec.encode(frame))
        await asyncio.sleep(0.002)
    stop = await ws.receive_json(timeout=5)
    assert stop == {**start, "state": "stop"}
    stopped = time.monotonic()
    await ws.send_json(stop)
    return ws, stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True])
async def test_first_frame_precedes_model_completion_and_full_reply_synthesis(
        plugin, controller, monkeypatch, tmp_path, caplog, chunked):  # noqa: F811
    from avibe_device.codec import Codec

    upstream = Upstream(chunked=chunked)
    async with serving(controller, monkeypatch, tmp_path, upstream) as runtime:
        # Measure the serial contract with the same synthetic providers: final
        # answer, then a whole-reply WAV, then codec conversion.
        opened = await runtime.host.call("open", device_id="serial-baseline")
        began = time.monotonic()
        text = await runtime.host.answer(opened["conversation_id"], str(uuid4()), "Synthetic question")
        response = await runtime.host.call("speech", text=text)
        import base64

        Codec().output_frames(base64.b64decode(response["audio"]))
        serial = time.monotonic() - began
        await runtime.host.call("close", conversation_id=opened["conversation_id"])
        upstream.model_done.clear()
        upstream.synthesis.clear()
        upstream.completed.clear()
        async with aiohttp.ClientSession() as client:
            ws, stopped = await start_turn(client, runtime)
            try:
                tts = await ws.receive_json(timeout=5)
                assert (tts["type"], tts["state"]) == ("tts", "start")
                await ws.send_json({**tts, "type": "playback", "state": "started"})
                frame = await ws.receive(timeout=5)
                assert frame.type == aiohttp.WSMsgType.BINARY
                first_frame = time.monotonic() - stopped
                assert upstream.completed == [FIRST]
                assert not upstream.model_done.is_set()
                assert first_frame < serial * 0.7, (first_frame, serial)
                decoder = Codec()
                assert len(decoder.decode(frame.data)) == 1920
                frames = 1
                frame_times = [time.monotonic()]
                while True:
                    frame = await ws.receive(timeout=5)
                    if frame.type == aiohttp.WSMsgType.TEXT:
                        assert json.loads(frame.data) == {**tts, "state": "stop"}
                        break
                    assert frame.type == aiohttp.WSMsgType.BINARY
                    assert len(decoder.decode(frame.data)) == 1920
                    frame_times.append(time.monotonic())
                    frames += 1
                assert frames == 4 and upstream.completed == [FIRST, SECOND]
                # An upstream gap cannot make the next sentence burst into the
                # firmware queue; its second packet still follows a frame tick.
                assert frame_times[3] - frame_times[2] >= 0.04
                await ws.send_json({**tts, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                followup = await ws.receive_json(timeout=5)
                assert followup["type"] == "listen" and followup["request_id"] != tts["request_id"]
            finally:
                await ws.close()
        record = next(fields for action, fields in runtime.records if action == "turn" and fields["turn"] == 1)
        assert record["first_text_ms"] <= record["first_sentence_ms"] <= record["first_audio_ms"]
        assert record["first_audio_ms"] <= record["first_audio_ready_ms"] <= record["first_audio_validated_ms"] <= record["first_frame_ms"]
        assert record["first_frame_ms"] < record["answer_complete_ms"]
        assert all(type(value) is int for key, value in record.items() if key.endswith("_ms"))
        assert FIRST not in json.dumps(runtime.records, ensure_ascii=False) and FIRST not in caplog.text
        print(f"synthetic serial={serial:.3f}s first_frame={first_frame:.3f}s saved={serial-first_frame:.3f}s chunked={chunked}")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["first_tts", "second_tts", "invalid_wav", "tool", "model"])
async def test_a_later_failure_closes_without_speaking_the_failed_sentence(
        plugin, controller, monkeypatch, tmp_path, fault):  # noqa: F811
    upstream = Upstream(fault=fault)
    async with serving(controller, monkeypatch, tmp_path, upstream) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            packets = 0
            controls = []
            try:
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}:
                        break
                    if message.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(message.data)
                        controls.append(payload)
                        assert (payload["type"], payload["state"]) == ("tts", "start")
                        await ws.send_json({**payload, "type": "playback", "state": "started"})
                    else:
                        assert message.type == aiohttp.WSMsgType.BINARY
                        packets += 1
                assert packets == (0 if fault == "first_tts" else 2)
                assert len(controls) == (0 if fault == "first_tts" else 1)
            finally:
                await ws.close()
        record = next(fields for action, fields in runtime.records if action == "turn")
        assert record["outcome"] == "failed"
        assert record["phase"] == ("answer" if fault in {"tool", "model"} else "tts")
        assert controller.scheduled_task_service.request_store.list_runs() == []
        assert controller.device_chat.active is None


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["abort", "disconnect", "deadline"])
async def test_pipeline_termination_cancels_model_and_synthesis_before_any_late_playback(
        plugin, controller, monkeypatch, tmp_path, end):  # noqa: F811
    from avibe_device import server
    from core.handlers.device_chat import DeviceChat
    from core.handlers import device_voice

    upstream = Upstream()
    model_started, model_cancelled = asyncio.Event(), asyncio.Event()
    tts_started, tts_cancelled = asyncio.Event(), asyncio.Event()

    async def pending_model(self, conversation, request_id, text, *, on_text=None):
        try:
            model_started.set()
            await on_text(FIRST)
            await asyncio.Event().wait()
        finally:
            model_cancelled.set()

    original_cloud = device_voice.cloud_audio

    async def pending_tts(config, action, value, **_):
        if action != "speech":
            return await original_cloud(config, action, value)
        try:
            tts_started.set()
            await asyncio.Event().wait()
        finally:
            tts_cancelled.set()

    monkeypatch.setattr(DeviceChat, "_generate", pending_model)
    monkeypatch.setattr(device_voice, "cloud_audio", pending_tts)
    if end == "deadline":
        monkeypatch.setattr(server, "PROCESS_SECONDS", 0.3)
    async with serving(controller, monkeypatch, tmp_path, upstream) as runtime:
        async with aiohttp.ClientSession() as client:
            ws, _ = await start_turn(client, runtime)
            try:
                await asyncio.wait_for(model_started.wait(), 5)
                await asyncio.wait_for(tts_started.wait(), 5)
                if end == "abort":
                    await ws.send_json({"type": "abort"})
                if end == "disconnect":
                    # Client close and provider cancellation can precede the interrupted turn's final save.
                    chat_closed = asyncio.Event()
                    close = controller.device_chat.close

                    async def observe_close(conversation_id):
                        await close(conversation_id)
                        chat_closed.set()

                    monkeypatch.setattr(controller.device_chat, "close", observe_close)
                    await ws.close()
                else:
                    closed = await ws.receive(timeout=5)
                    assert closed.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                await asyncio.wait_for(model_cancelled.wait(), 5)
                await asyncio.wait_for(tts_cancelled.wait(), 5)
                if end == "disconnect":
                    await asyncio.wait_for(chat_closed.wait(), 5)
            finally:
                await ws.close()
        assert controller.device_chat.active is None
        record = next(fields for action, fields in runtime.records if action == "turn")
        assert "first_frame_ms" not in record
        assert record["outcome"] in {"deadline", "aborted", "disconnected"}
