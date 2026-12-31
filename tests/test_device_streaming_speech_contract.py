"""Local red contracts for #7247. The only cloud endpoint is a loopback fixture."""

import asyncio
import base64
import hashlib
import io
import json
import math
import os
import struct
import wave

import aiohttp
import pytest
from aiohttp import web

from config.v2_config import V2Config
from core.audio_asr import AudioAsrService
from core.handlers import device_voice
from core.handlers.device_voice import VoiceUpstreamFailure, cloud_audio
from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _pending_window, _wake
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    ANSWER, _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_voice import plugin  # noqa: F401 - shared real Opus fixture
from vibe import voicebox_settings

PROFILE = "text/event-stream; profile=avibe-speech-v1"
TEXT = "你好，ready."
VOICE = "longanlingxin_v3.1"
USE = "read-aloud"
FIRST = struct.pack("<hhh", -4096, 801, 32767)
SECOND = struct.pack("<hh", -2, 2700)
RESOLVE_RUNTIME = AudioAsrService._runtime_config


def event(kind, **data):
    return f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def audio(seq, pcm):
    return event("audio", seq=seq, pcm_b64=base64.b64encode(pcm).decode("ascii"))


def wav(pcm):
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        f.writeframes(pcm)
    return out.getvalue()


@pytest.fixture
async def cloud():
    requests = []
    handlers = []

    async def speech(request):
        requests.append((await request.json(), request.headers.copy()))
        return await handlers[0](request)

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speech)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.25)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        [(host, port)] = runner.addresses
        config = V2Config.default()
        pairing = config.remote_access.vibe_cloud
        pairing.enabled = True
        pairing.backend_url = f"http://{host}:{port}"
        pairing.instance_id = "fixture-instance"
        pairing.instance_secret = "fixture-secret"
        yield config, requests, handlers
    finally:
        await runner.cleanup()


def assert_request(requests, *, streaming):
    [(body, headers)] = requests
    assert body == {"text": TEXT, "voice": VOICE}
    assert headers["X-Vibe-Instance-Id"] == "fixture-instance"
    assert headers["X-Vibe-Device-Secret"] == "fixture-secret"
    assert headers["X-Avibe-Speech-Use"] == USE
    assert headers.get("X-Avibe-Speech-Stream") == ("1" if streaming else None)
    assert headers.get("Accept") != PROFILE


@pytest.mark.asyncio
async def test_legacy_request_uses_the_existing_wav_response(cloud):
    config, requests, handlers = cloud
    legacy = wav(FIRST + SECOND)

    async def respond(_request):
        return web.Response(body=legacy, content_type="audio/wav")

    handlers.append(respond)
    result = await cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE)
    assert base64.b64decode(result["audio"]) == legacy
    assert_request(requests, streaming=False)


@pytest.mark.asyncio
async def test_audio_arrives_before_completion_and_waits_for_the_consumer(cloud):
    config, requests, handlers = cloud
    first_consumed = asyncio.Event()
    finish_callback = asyncio.Event()
    tail_written = asyncio.Event()
    received = []

    async def consume(pcm):
        received.append(pcm)
        if len(received) == 1:
            first_consumed.set()
            await finish_callback.wait()

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        wire = audio(0, FIRST).replace(b"\n", b"\r\n")
        # Split even the line delimiter; then coalesce two events in one write.
        for piece in (wire[:9], wire[9:-1], wire[-1:]):
            await response.write(piece)
        await first_consumed.wait()
        await response.write(audio(1, SECOND) + event("done", total_samples=5))
        tail_written.set()
        return response

    handlers.append(respond)
    task = asyncio.create_task(cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE, on_pcm=consume))
    tail = asyncio.create_task(tail_written.wait())
    try:
        completed, _ = await asyncio.wait((task, tail), timeout=3, return_when=asyncio.FIRST_COMPLETED)
        if task in completed:
            task.result()
            pytest.fail("speech returned before the consumer released the first block")
        assert tail in completed, "cloud could not send its tail before the host exposed the prefix"
        assert received == [FIRST]
        finish_callback.set()
        assert (await asyncio.wait_for(task, timeout=3))["total_samples"] == 5
        assert received == [FIRST, SECOND]
        assert_request(requests, streaming=True)
    finally:
        first_consumed.set()
        finish_callback.set()
        for pending in (task, tail):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, tail, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("tail", "reason"), [
    pytest.param(b"", "voice_upstream_unavailable", id="missing-terminal"),
    pytest.param(event("done", total_samples=6), "voice_upstream_unavailable", id="wrong-count"),
    pytest.param(event("done", total_samples=3) * 2, "voice_upstream_unavailable", id="duplicate-terminal"),
    pytest.param(event("done", total_samples=3) + audio(1, SECOND), "voice_upstream_unavailable", id="after-terminal"),
    pytest.param(event("done", total_samples=3) + b"event: au", "voice_upstream_unavailable", id="truncated-tail"),
    pytest.param(audio(2, SECOND), "voice_upstream_unavailable", id="gap"),
    pytest.param(audio(0, SECOND), "voice_upstream_unavailable", id="repeat-sequence"),
    pytest.param(audio(1, b"x"), "voice_upstream_unavailable", id="split-sample"),
    pytest.param(audio(1, b"x" * 9602), "voice_upstream_unavailable", id="oversize-block"),
    pytest.param(event("audio", seq=1, pcm_b64="***"), "voice_upstream_unavailable", id="invalid-base64"),
    pytest.param(event("abort", code="revoked"), "speech_withheld", id="revoked"),
    pytest.param(event("abort", code="upstream_error"), "voice_upstream_unavailable", id="upstream-abort"),
])
async def test_only_a_valid_complete_stream_can_succeed(cloud, tail, reason):
    config, requests, handlers = cloud
    received = []

    async def consume(pcm):
        received.append(pcm)

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        await response.write(audio(0, FIRST) + tail)
        return response

    handlers.append(respond)
    with pytest.raises(VoiceUpstreamFailure, match=f"^{reason}$"):
        await cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE, on_pcm=consume)
    assert received == [FIRST]
    assert_request(requests, streaming=True)  # An abort must not fall back to a second POST.


@pytest.mark.asyncio
async def test_opt_in_accepts_a_legacy_wav_on_the_same_request(cloud):
    config, requests, handlers = cloud
    legacy = wav(FIRST)

    async def consume(_pcm):
        pytest.fail("a legacy WAV must use the complete-audio path")

    async def respond(_request):
        return web.Response(body=legacy, content_type="audio/wav")

    handlers.append(respond)
    result = await cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE, on_pcm=consume)
    assert base64.b64decode(result["audio"]) == legacy
    assert_request(requests, streaming=True)


@pytest.mark.asyncio
async def test_stream_opt_in_does_not_use_or_save_fixed_prompt_audio_on_wav_fallback(cloud, monkeypatch):
    from core.handlers import device_prompt_cache

    config, requests, handlers = cloud
    legacy = wav(FIRST)

    async def unexpected(*_):
        pytest.fail("the streaming request entered a fixed-prompt path")

    async def respond(_request):
        return web.Response(body=legacy, content_type="audio/wav",
                            headers={device_prompt_cache.HEADER: "a" * 64})

    handlers.append(respond)
    monkeypatch.setattr(device_prompt_cache, "load", unexpected)
    monkeypatch.setattr(device_prompt_cache, "save", unexpected)
    result = await cloud_audio(config, "speech", TEXT, prompt_key="fixture", on_pcm=unexpected)
    assert base64.b64decode(result["audio"]) == legacy
    [(_, headers)] = requests
    assert headers["X-Avibe-Speech-Stream"] == "1" and device_prompt_cache.HEADER not in headers


@pytest.mark.asyncio
async def test_an_unrecognized_profile_never_reaches_the_pcm_consumer(cloud):
    config, requests, handlers = cloud

    async def consume(_pcm):
        pytest.fail("an unrecognized stream exposed audio")

    async def respond(_request):
        return web.Response(body=audio(0, FIRST) + event("done", total_samples=3),
                            headers={"Content-Type": "text/event-stream; profile=avibe-speech-v2"})

    handlers.append(respond)
    with pytest.raises(VoiceUpstreamFailure, match="^voice_upstream_unavailable$"):
        await cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE, on_pcm=consume)
    assert_request(requests, streaming=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "reason"), [
    (422, {"error": "invalid_voice"}, "voice_upstream_unavailable"),
    (429, {"error": "model_quota_exhausted", "code": "model_quota_exhausted"}, "voice_quota_exhausted"),
])
async def test_opt_in_does_not_retry_and_preserves_http_failure(cloud, status, body, reason):
    config, requests, handlers = cloud

    async def consume(_pcm):
        pytest.fail("an HTTP error exposed audio")

    async def respond(_request):
        return web.json_response(body, status=status)

    handlers.append(respond)
    with pytest.raises(VoiceUpstreamFailure, match=f"^{reason}$") as failure:
        await cloud_audio(config, "speech", TEXT, voice=VOICE, use=USE, on_pcm=consume)
    assert failure.value.detail == status
    assert_request(requests, streaming=True)


def signal(samples):
    return b"".join(struct.pack("<h", round(8000 * math.sin(i * 0.13))) for i in range(samples))


@pytest.mark.asyncio
async def test_codec_preserves_samples_across_arbitrary_pcm_block_boundaries(plugin):
    from avibe_device.codec import Codec

    pcm = signal(3053)
    expected = Codec().output_frames(wav(pcm))

    async def chunks():
        # Each split is sample aligned, but neither is a 60 ms boundary.
        yield pcm[:2878]
        yield pcm[2878:2884]
        yield pcm[2884:]

    assert len(expected) == 3
    assert [frame async for frame in Codec().output_stream(chunks())] == expected


@pytest.mark.asyncio
async def test_failed_input_never_flushes_a_padded_codec_tail(plugin):
    from avibe_device.codec import Codec

    pcm = signal(1700)
    first, _padded_tail = Codec().output_frames(wav(pcm))
    received = []

    async def chunks():
        yield pcm
        raise VoiceUpstreamFailure("protocol")

    with pytest.raises(VoiceUpstreamFailure, match="^voice_upstream_unavailable$"):
        async for frame in Codec().output_stream(chunks()):
            received.append(frame)
    assert received == [first]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("ending", ["done", "revoked", "underrun"])
async def test_managed_core_speaks_prefix_but_only_complete_drain_settles(
    device_runtime, cloud, monkeypatch, ending,
):
    from avibe_device.codec import Codec

    runtime = device_runtime
    config, requests, handlers = cloud
    finish = asyncio.Event()
    tail_sent = asyncio.Event()
    pcm = signal(12 * 1440)
    source_blocks = [pcm[offset:offset + 2880] for offset in range(0, len(pcm), 2880)]
    expected = Codec().output_frames(wav(pcm))
    original_audio = device_voice.cloud_audio
    recovery = False

    async def mock_cloud(current, action, value, **options):
        if not recovery:
            return await original_audio(current, action, value, **options)
        if action == "transcribe":
            return {"text": "Read the previous result."}
        assert action == "speech" and value == ANSWER
        return await cloud_audio(config, action, value, **options)

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        for seq, block in enumerate(source_blocks[:10]):
            await response.write(audio(seq, block))
        await finish.wait()
        if ending == "done":
            for seq, block in enumerate(source_blocks[10:], start=10):
                await response.write(audio(seq, block))
            await response.write(event("done", total_samples=len(pcm) // 2))
        elif ending == "revoked":
            await response.write(event("abort", code="revoked"))
        tail_sent.set()
        return response

    handlers.append(respond)
    runtime.controller.config.remote_access.vibe_cloud = config.remote_access.vibe_cloud
    monkeypatch.setattr(AudioAsrService, "_runtime_config", RESOLVE_RUNTIME)
    monkeypatch.setattr(device_voice, "cloud_audio", mock_cloud)
    observed = _host_observer(monkeypatch)
    runtime.release.set()
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin = await _pair(client, voicebox_settings.state_dir())
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await _wake(ws)
                original = await _capture(ws)
                following = await _drain(ws)
                await _until(lambda: runtime.finished.is_set()
                             and runtime.session_id not in runtime.controller.session_turns.in_flight,
                             "committed result")
                recovery = True
                rid = await _capture(ws, start=following)
                tts = await ws.receive_json(timeout=6)
                assert (tts["type"], tts["state"], tts["request_id"]) == ("tts", "start", rid)
                await ws.send_json({**tts, "type": "playback", "state": "started"})
                first = await ws.receive(timeout=4)
                assert first.type == aiohttp.WSMsgType.BINARY and first.data == expected[0]
                assert not tail_sent.is_set() and not _pending_window(runtime)["requests"][original]["settled"]
                if ending != "underrun":
                    finish.set()
                received = [first.data]
                while True:
                    message = await ws.receive(timeout=6)
                    if message.type != aiohttp.WSMsgType.BINARY:
                        break
                    received.append(message.data)
                if ending == "done":
                    assert received == expected
                    assert message.type == aiohttp.WSMsgType.TEXT and message.json() == {**tts, "state": "stop"}
                    assert not _pending_window(runtime)["requests"][original]["settled"]
                    await ws.send_json({**tts, "type": "playback", "state": "drained",
                                        "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                    next_capture = await ws.receive_json(timeout=6)
                    assert (next_capture["type"], next_capture["state"]) == ("listen", "start")
                    [row] = [row for row in _durable_rows(runtime)[0] if row["type"] == "result"]
                    assert _pending_window(runtime)["requests"][original]["settled"] == {
                        row["id"]: hashlib.sha256(ANSWER.encode()).hexdigest()}
                else:
                    assert received == expected[:len(received)]
                    assert len(received) <= 10
                    assert message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                    assert not _pending_window(runtime)["requests"][original]["settled"]
                phases = [args["phase"] for _, args, _, _ in observed["calls"]
                          if args["action"] == "playback" and args["request_id"] == rid]
                assert phases == (["started", "drained"] if ending == "done" else ["started"])
        [(body, headers)] = requests
        assert body["text"] == ANSWER and headers["X-Avibe-Speech-Stream"] == "1"
        assert len(_durable_rows(runtime)[1]) == 1
    finally:
        finish.set()
