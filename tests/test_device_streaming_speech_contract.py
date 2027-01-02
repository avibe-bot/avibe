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
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from config.v2_config import V2Config
from core import audio_asr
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
async def cloud(monkeypatch):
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
        # The resolver now reads the current network snapshot. Keep that
        # lookup isolated to this fixture without replacing credential checks.
        def read_network(*, recover):
            assert recover is False
            return config

        monkeypatch.setattr(audio_asr, "V2Config", SimpleNamespace(read_network=read_network))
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
                          if args["action"] == "playback" and args["request_id"] == rid and args["phase"] != "stream_frame"]
                assert phases == (["started", "drained"] if ending == "done" else ["started"])
        [(body, headers)] = requests
        assert body["text"] == ANSWER and headers["X-Avibe-Speech-Stream"] == "1"
        assert len(_durable_rows(runtime)[1]) == 1
    finally:
        finish.set()


def _install_stream_cloud(runtime, cloud, monkeypatch):
    config, requests, handlers = cloud
    runtime.controller.config.remote_access.vibe_cloud = config.remote_access.vibe_cloud
    monkeypatch.setattr(AudioAsrService, "_runtime_config", RESOLVE_RUNTIME)
    monkeypatch.setattr(device_voice, "cloud_audio", cloud_audio)
    return requests, handlers


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("ending", ["revoked", "upstream_error", "local_revision"])
async def test_staged_pcm_cannot_cross_a_refusal_or_revision_change(device_runtime, cloud, monkeypatch, ending):
    from storage.models import messages
    from tests.test_device_idle_link_e2e import clocked, idle_hello, wake
    from tests.test_device_idle_scan_concurrency import seed_window

    runtime = device_runtime
    clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=0)
    requests, handlers = _install_stream_cloud(runtime, cloud, monkeypatch)
    prefix_sent, reject, terminal_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = _host_observer(monkeypatch)
    pcm = signal(1440)

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        for seq in range(52):
            await response.write(audio(seq, pcm))
        prefix_sent.set()
        await reject.wait()
        if ending == "local_revision":
            # Every PCM byte can already be staged. There need not be any more
            # upstream events to discover that the stored rendering changed.
            await response.write(event("done", total_samples=52 * 1440))
        else:
            await response.write(event("abort", code=ending))
        terminal_sent.set()
        return response

    handlers.append(respond)
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin, [message_id] = await seed_window(client, runtime, (ANSWER,))
            [original] = _pending_window(runtime)["requests"]
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws, 1)
                await wake(ws, sid)
                rid = await _capture(ws, silent=True)
                tts = await ws.receive_json(timeout=6)
                assert (tts["type"], tts["state"], tts["request_id"]) == ("tts", "start", rid)
                await asyncio.wait_for(prefix_sent.wait(), 3)
                if ending == "local_revision":
                    # Once IPC accepts the whole stream, the listener's send
                    # boundary is the only place that can detect this edit.
                    reject.set()
                    await _until(lambda: any(args["action"] == "speech_stream" and payload["ok"]
                                             for _, args, _, payload in observed["calls"]), "stream accepted")
                    await ws.send_json({**tts, "type": "playback", "state": "started"})
                    assert (await ws.receive(timeout=4)).type == aiohttp.WSMsgType.BINARY
                    with runtime.engine.begin() as conn:
                        conn.execute(messages.update().where(messages.c.id == message_id).values(content_text="An edited result."))
                else:
                    reject.set()
                    await asyncio.wait_for(terminal_sent.wait(), 3)
                    await _until(lambda: any(args["action"] == "speech_stream" and not payload["ok"]
                                             for _, args, _, payload in observed["calls"]), "stream failure forwarded")
                # Even when the board belatedly acknowledges start, no PCM may
                # escape after refusal or withdrawal of this selected revision.
                if ending != "local_revision":
                    await ws.send_json({**tts, "type": "playback", "state": "started"})
                message = await ws.receive(timeout=4)
                assert message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert not _pending_window(runtime)["requests"][original]["settled"]
                assert len(requests) == 1
    finally:
        reject.set()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("refusal", ["revoked", "quota"])
async def test_stream_refusal_before_start_keeps_only_withheld_idle_link(device_runtime, cloud, monkeypatch, refusal):
    from tests.test_device_idle_link_e2e import clocked, idle_hello, wake
    from tests.test_device_idle_scan_concurrency import seed_window

    runtime = device_runtime
    clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=0)
    requests, handlers = _install_stream_cloud(runtime, cloud, monkeypatch)
    observed = _host_observer(monkeypatch)

    async def respond(_request):
        if refusal == "quota":
            return web.json_response({"error": "model_quota_exhausted", "code": "model_quota_exhausted"}, status=429)
        return web.Response(body=event("abort", code="revoked"), headers={"Content-Type": PROFILE})

    handlers.append(respond)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, _ = await seed_window(client, runtime, (ANSWER,))
        [original] = _pending_window(runtime)["requests"]
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws, 1)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            message = await ws.receive(timeout=4)
            if refusal == "revoked":
                assert message.type == aiohttp.WSMsgType.TEXT
                end = message.json()
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                [conversation] = runtime.controller.device_sessions.conversations.values()
                assert conversation.envelope is None
                await ws.send_json(end)
                await wake(ws, sid)
                assert (await ws.receive_json(timeout=4))["state"] == "start"
            else:
                assert message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            [failure] = [payload for _, args, _, payload in observed["calls"] if args["action"] == "speech_stream"]
            assert (failure["reason"], failure["failure_detail"]) == (
                ("speech_withheld", "protocol") if refusal == "revoked" else ("voice_quota_exhausted", 429))
            assert not any(args["action"] == "playback" for _, args, _, _ in observed["calls"])
            assert not _pending_window(runtime)["requests"][original]["settled"]
            assert len(requests) == 1 and requests[0][1]["X-Avibe-Speech-Stream"] == "1"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("crosses", ["before_first", "after_first"])
async def test_stream_crosses_recent_cutoff_only_after_first_frame(device_runtime, cloud, monkeypatch, crosses):
    from datetime import timedelta

    from tests.test_device_idle_link_e2e import clocked, expect_badge, idle_hello, wake
    from tests.test_device_idle_scan_concurrency import seed_window

    runtime = device_runtime
    clock, _ = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=0)
    requests, handlers = _install_stream_cloud(runtime, cloud, monkeypatch)
    finish = asyncio.Event()
    pcm = signal(1440)

    async def respond(request):
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        for seq in range(10):
            await response.write(audio(seq, pcm))
        await finish.wait()
        for seq in range(10, 14):
            await response.write(audio(seq, pcm))
        await response.write(event("done", total_samples=14 * 1440))
        return response

    handlers.append(respond)
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin, [message_id] = await seed_window(client, runtime, (ANSWER,))
            [original] = _pending_window(runtime)["requests"]
            clock[0] += timedelta(seconds=179)
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws, 1)
                await wake(ws, sid)
                await _capture(ws, silent=True)
                tts = await ws.receive_json(timeout=5)
                assert tts["type"] == "tts" and tts["state"] == "start"
                if crosses == "before_first":
                    clock[0] += timedelta(seconds=2)
                    await ws.send_json({**tts, "type": "playback", "state": "started"})
                    assert (await ws.receive(timeout=4)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                    assert not _pending_window(runtime)["requests"][original]["settled"]
                    assert len(requests) == 1
                    return
                await ws.send_json({**tts, "type": "playback", "state": "started"})
                assert (await ws.receive(timeout=4)).type == aiohttp.WSMsgType.BINARY
                clock[0] += timedelta(seconds=2)
                finish.set()
                for _ in range(13):
                    assert (await ws.receive(timeout=4)).type == aiohttp.WSMsgType.BINARY
                assert await ws.receive_json(timeout=4) == {**tts, "state": "stop"}
                assert not _pending_window(runtime)["requests"][original]["settled"]
                await ws.send_json({**tts, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
                await expect_badge(ws, sid, 0)
                assert set(_pending_window(runtime)["requests"][original]["settled"]) == {message_id}
            assert len(requests) == 1
    finally:
        finish.set()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("proof", ["overage", "overage_contended", "overage_exhausted", "overage_reconnect_busy",
                                   "untrusted_count"])
async def test_only_measured_stream_overage_retires_its_rendering(device_runtime, cloud, monkeypatch, proof, capsys):
    import time
    from contextlib import ExitStack
    from dataclasses import replace

    from sqlalchemy import event as sqlalchemy_event

    from core.handlers.device_session import WRITE_RETRY_SECONDS, DeviceSessions
    from storage.db import get_cached_sqlite_engine
    from tests.test_device_idle_link_e2e import clocked, expect_badge, idle_hello, playback, wake
    from tests.test_device_idle_scan_concurrency import seed_window

    runtime = device_runtime
    clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=0)
    requests, handlers = _install_stream_cloud(runtime, cloud, monkeypatch)
    observed = _host_observer(monkeypatch)
    finish = asyncio.Event()
    actual_overage = proof != "untrusted_count"
    pcm = signal(1440)
    short = "A different result."
    admission = None
    blocker = None
    lock_scope = ExitStack()
    handle = device_voice.handle_device_voice
    # Diagnostic only. Record the real controller-to-listener boundary and
    # hold just the final sample in one arm until the original clock expires.
    release_last = asyncio.Event()
    counts = {"blocks": 0, "frames": 0, "late": 0}
    times = {}
    timeout = None
    first_cid = None
    remember = DeviceSessions._remember_overage

    def stamp(label):
        times.setdefault(label, round(time.monotonic() - started, 3))

    def observed_retirement(self, binding, selected):
        stamp("retired")
        return remember(self, binding, selected)

    monkeypatch.setattr(DeviceSessions, "_remember_overage", observed_retirement)

    async def short_admission(controller, request, **options):
        nonlocal admission, first_cid
        if request.arguments["action"] == "speech_stream" and admission is None:
            first_cid = request.arguments["conversation_id"]
            emit = options["emit"]

            async def track(event):
                await emit(event)
                if event["event"] == "speech_pcm":
                    counts["blocks"] += 1
                    if counts["blocks"] == 500:
                        stamp("last_valid")

            options["emit"] = track
            # Accelerate the admission clock, keeping real IPC and playback.
            # The overage must have its own bounded writer window afterwards.
            admission = time.time() + 2
            request = replace(request, deadline=admission)
        result = await handle(controller, request, **options)
        if (request.arguments.get("phase") == "stream_frame"
                and request.arguments.get("conversation_id") == first_cid):
            if result["payload"]["ok"]:
                counts["frames"] += 1
                counts["late"] += int("retired" in times)
            else:
                stamp("frame_refused")
        return result

    monkeypatch.setattr(device_voice, "handle_device_voice", short_admission)

    async def respond(request):
        if len(requests) > 1:
            return web.Response(body=audio(0, pcm) + event("done", total_samples=1440), headers={"Content-Type": PROFILE})
        response = web.StreamResponse(headers={"Content-Type": PROFILE})
        await response.prepare(request)
        for seq in range(52):
            await response.write(audio(seq, pcm))
        await finish.wait()
        if actual_overage:
            # 500 full frames + one sample. The done count is unnecessary:
            # the sum of decoded, ordered PCM already proves the overage.
            for seq in range(52, 500):
                await response.write(audio(seq, pcm))
            if proof == "overage_contended":
                await release_last.wait()
            stamp("extra_sent")
            await response.write(audio(500, pcm[:2]))
        else:
            await response.write(event("done", total_samples=720001))
        return response

    handlers.append(respond)
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin, ids = await seed_window(client, runtime, (ANSWER, short))
            long_id, short_id = _pending_window(runtime)["requests"]
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                sid = await idle_hello(ws, 2)
                await wake(ws, sid)
                await _capture(ws, silent=True)
                tts = await ws.receive_json(timeout=5)
                assert tts["type"] == "tts" and tts["state"] == "start"
                await ws.send_json({**tts, "type": "playback", "state": "started"})
                assert (await ws.receive(timeout=4)).type == aiohttp.WSMsgType.BINARY
                await asyncio.sleep(max(0, admission - time.time()) + .05)
                started = time.monotonic()
                if proof in {"overage_contended", "overage_exhausted", "overage_reconnect_busy"}:
                    writer = get_cached_sqlite_engine(synchronous_full=True)
                    writer_busy = asyncio.Event()
                    loop = asyncio.get_running_loop()

                    def saw_busy(context):
                        if (context.statement == "BEGIN IMMEDIATE"
                                and getattr(context.original_exception, "sqlite_errorname", None) == "SQLITE_BUSY"):
                            stamp("busy")
                            loop.call_soon_threadsafe(writer_busy.set)

                    blocker = lock_scope.enter_context(runtime.engine.connect())
                    blocker.exec_driver_sql("BEGIN IMMEDIATE")
                    sqlalchemy_event.listen(writer, "handle_error", saw_busy)
                    lock_scope.callback(sqlalchemy_event.remove, writer, "handle_error", saw_busy)
                    try:
                        stamp("finish")
                        finish.set()
                        try:
                            await asyncio.wait_for(writer_busy.wait(), 5)
                        except asyncio.TimeoutError as error:
                            timeout = error
                            stamp("timeout")
                            counts["blocks_at_timeout"] = counts["blocks"]
                        finally:
                            release_last.set()
                        # Observe the socket independently; the original timeout
                        # remains a failure even if playback retires correctly.
                        binary = 1
                        while True:
                            packet = await ws.receive(timeout=4)
                            if packet.type == aiohttp.WSMsgType.BINARY:
                                binary += 1
                            elif packet.type == aiohttp.WSMsgType.TEXT:
                                assert packet.json()["type"] == "link"
                            else:
                                assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                                break
                        stamp("wire_closed")
                        counts["received"] = binary
                        assert counts["late"] == 0 and counts["frames"] == binary
                        assert blocker.in_transaction() and "retired" in times
                        if proof != "overage_reconnect_busy":
                            # Keep the lock across the next wire admission.
                            await asyncio.sleep(WRITE_RETRY_SECONDS + .20 if proof == "overage_exhausted" else .25)
                            if proof == "overage_exhausted":
                                assert not _pending_window(runtime)["requests"][long_id].get("audio_too_long")
                    finally:
                        if proof != "overage_reconnect_busy":
                            blocker.rollback()
                else:
                    finish.set()
                    if not actual_overage:
                        await _until(lambda: any(args["action"] == "speech_stream" and not payload["ok"]
                                                 for _, args, _, payload in observed["calls"]), "stream failure checked")
                while True:
                    message = await ws.receive(timeout=4)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        continue
                    if message.type == aiohttp.WSMsgType.TEXT and message.json()["type"] == "link":
                        continue
                    assert message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                    break
            entries = _pending_window(runtime)["requests"]
            assert not entries[long_id]["settled"] and not entries[short_id]["settled"]
            assert not entries[short_id].get("audio_too_long")
            if actual_overage:
                owner = runtime.controller.device_sessions
                await _until(lambda: not owner.conversations, "failed owner closed")
                if proof == "overage":
                    await _until(lambda: bool(_pending_window(runtime)["requests"][long_id].get("audio_too_long")),
                                 "overage persisted before replacing the in-memory owner")
                    # Discard the process-local speech ledger. Durable news
                    # must still suppress synthesis of the original result.
                    runtime.controller.device_sessions = DeviceSessions(runtime.controller, owner.listeners, owner.wakes)
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                    sid = await idle_hello(ws, 2)
                    await wake(ws, sid)
                    await _capture(ws, silent=True)
                    def release_on_first():
                        if proof == "overage_reconnect_busy":
                            assert blocker.in_transaction()
                            assert not _pending_window(runtime)["requests"][long_id].get("audio_too_long")
                            assert [body["text"] for body, _ in requests] == [ANSWER, short]
                            blocker.rollback()

                    await playback(ws, on_first=release_on_first)
                    await expect_badge(ws, sid, 1)
                assert [body["text"] for body, _ in requests] == [ANSWER, short], (
                    ("reconnecting requested the measured-overage result again; "
                     f"marker after close: {bool(entries[long_id].get('audio_too_long'))}"))
                await _until(lambda: bool(_pending_window(runtime)["requests"][long_id].get("audio_too_long")),
                             "bound overage marker lands after the socket stops")
                entries_after_wake = _pending_window(runtime)["requests"]
                assert not entries_after_wake[long_id]["settled"]
                assert set(entries_after_wake[short_id]["settled"]) == {ids[1]}
                if blocker is not None:
                    with capsys.disabled():
                        print("OVERAGE-DIAG", proof, counts, times, "reconnected=short-only; long=marked,unsettled", flush=True)
                    assert "busy" in times
                    if timeout is not None:
                        raise timeout
            else:
                assert [body["text"] for body, _ in requests] == [ANSWER]
                assert not entries[long_id].get("audio_too_long")
    finally:
        finish.set()
        release_last.set()
        lock_scope.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")
@pytest.mark.parametrize("callback_late", [False, True])
async def test_live_result_refused_on_wake_is_not_synthesized_again_from_idle(device_runtime, cloud, monkeypatch,
                                                                              callback_late):
    from tests.test_device_idle_link_e2e import await_commit, clocked, expect_badge, idle_hello, playback, ready, use_result, wake

    runtime = device_runtime
    answer = "Ready."
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=1)
    use_result(runtime, answer)
    sessions = runtime.controller.device_sessions
    after_terminal, delayed = sessions.after_terminal, []
    if callback_late:
        monkeypatch.setattr(sessions, "after_terminal", lambda *args: delayed.append(args))
    fixture_audio = device_voice.cloud_audio
    requests, handlers = _install_stream_cloud(runtime, cloud, monkeypatch)

    async def route(config, action, value, **options):
        if action == "speech" and value == answer:
            return await cloud_audio(config, action, value, **options)
        return await fixture_audio(config, action, value, **options)

    monkeypatch.setattr(device_voice, "cloud_audio", route)
    pcm = signal(1440)

    async def respond(request):
        if request.headers.get("X-Avibe-Speech-Stream") != "1":
            return web.Response(body=wav(pcm), content_type="audio/wav")
        if len(requests) == 1:
            return web.Response(body=event("abort", code="revoked"), headers={"Content-Type": PROFILE})
        return web.Response(body=audio(0, pcm) + event("done", total_samples=1440), headers={"Content-Type": PROFILE})

    handlers.append(respond)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            original = await _capture(ws)
            live_capture = await _drain(ws)
            await _until(runtime.entered.is_set, "original request reached the agent")
            await await_commit(runtime, clock, completed)
            await _capture(ws, silent=True, start=live_capture)
            end = {"type": "conversation", "state": "end", "session_id": sid}
            assert await ws.receive_json(timeout=5) == end
            assert [headers.get("X-Avibe-Speech-Stream") for _, headers in requests] == ["1"]
            if callback_late:
                await _until(lambda: len(delayed) == 1, "terminal callback captured")
                after_terminal(*delayed[0])
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            assert not _pending_window(runtime)["requests"][original]["settled"]
            try:
                automatic = await ws.receive_json(timeout=1)
            except asyncio.TimeoutError:
                pass
            else:
                assert automatic["type"] == "notify" and automatic["state"] == "start"
                await ready(ws, automatic)
                await _until(lambda: len(requests) == 2, "unwanted passive synthesis")
                assert [headers.get("X-Avibe-Speech-Stream") for _, headers in requests] == ["1"], (
                    "returning to idle requested the refused result again without a wake")
            await wake(ws, sid)
            await _capture(ws, silent=True)
            await playback(ws)
            await expect_badge(ws, sid, 0)
            assert _pending_window(runtime)["requests"][original]["settled"]
            assert [headers.get("X-Avibe-Speech-Stream") for _, headers in requests] == ["1", "1"]
