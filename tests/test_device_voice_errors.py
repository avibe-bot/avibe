"""Cloud refusals through signed local WSS, the managed child and real UDS."""
import asyncio
import base64
import gzip
import json
import os
from types import SimpleNamespace

import aiohttp
from aiohttp import web
import pytest

from config.v2_config import V2Config
from core.bots import BotService
from core.handlers.device_voice import cloud_audio
from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import (
    SHORT, await_commit, begin_work, clocked, expect_badge, idle_hello, no_wire, playback, use_result, wake,
)
from tests.test_device_session_e2e import (  # noqa: F401 - shared managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_voice import audio, site
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]
ASR = {"error": "asr_not_configured", "code": "model_service_not_configured"}
TTS = {"error": "tts_not_configured", "code": "model_service_not_configured"}
QUOTA = {"error": "model_quota_exhausted", "code": "model_quota_exhausted"}


@pytest.fixture
async def cloud(monkeypatch):
    requests = []
    replies = []

    async def respond(request):
        if request.path == "/v1/audio/transcriptions":
            assert await request.read()
            requests.append("transcribe")
        else:
            requests.append(await request.json())
        reply = replies.pop(0)
        return await reply(request) if callable(reply) else reply

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", respond)
    app.router.add_post("/v1/audio/speech", respond)
    runner, port = await site(app)
    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", cloud_audio)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="synthetic", device_secret="synthetic"))
    try:
        yield requests, replies
    finally:
        await runner.cleanup()


def diagnostics():
    return [json.loads(line) for line in (voicebox_settings.state_dir() / "plugin.log").read_text().splitlines()]


@pytest.mark.parametrize("action,frames,status,body,language,reason,message,retry", [
    ("transcribe", 4, 503, ASR, "zh", "voice_not_configured", "这台 Avibe 还没有开语音", False),
    ("transcribe", 4, 429, QUOTA, "en", "voice_quota_exhausted", "This month's voice is used up.", False),
    ("transcribe", 12, 503, ASR, "en", "voice_not_configured", "Voice is not set up for this Avibe yet.", False),
    ("speech", 4, 503, TTS, "en", "voice_not_configured", "Voice is not set up for this Avibe yet.", True),
    ("speech", 12, 429, QUOTA, "zh", "voice_quota_exhausted", "这个月的语音用完了", True),
    ("speech", 4, 429, QUOTA, "en", "voice_quota_exhausted", "This month's voice is used up.", False),
])
async def test_voice_refusal_ends_old_board_turn_without_retry_or_audio(
    device_runtime, monkeypatch, cloud, action, frames, status, body, language, reason, message, retry,
):
    from core.handlers.device_voice import handle_device_voice

    async def old_wav_host(*args, **kwargs):
        result = await handle_device_voice(*args, **kwargs)
        result["payload"].pop("speech_stream", None)
        return result

    # Keep the old managed-host contract, including its voice-field compatibility retry.
    monkeypatch.setattr("core.handlers.device_voice.handle_device_voice", old_wav_host)
    requests, replies = cloud
    device_runtime.controller.config.language = language
    if action == "speech":
        replies.append(web.json_response({"text": "Hello!"}))
        if retry:
            with BotService() as service:
                service.update_bot("main", voice="xunanchuan_v3.1")
            replies.append(web.Response(status=422, text="private provider text"))
    replies.append(web.json_response(body, status=status))
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, voiced_frames=frames)
            # The first frame after listen/stop must be the existing close, not a prompt or new control.
            assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
    await _until(lambda: not device_runtime.controller.device_sessions.conversations, "conversation cleanup")
    assert not replies and requests[0] == "transcribe"
    if action == "speech":
        voice = "xunanchuan_v3.1" if retry else "longanlingxin_v3.1"
        assert requests[1:] == [{"text": "Hello!", "voice": voice}] + ([{"text": "Hello!"}] if retry else [])
    else:
        assert requests == ["transcribe"]
    calls = observed["calls"]
    assert not any(args["action"] in {"playback", "playback_unavailable"} for _, args, _, _ in calls)
    [payload] = [payload for _, args, _, payload in calls if args["action"] == action]
    assert not payload["ok"] and payload["reason"] == reason and payload["error"] == message
    [turn] = [row for row in diagnostics() if row["action"] == "turn"]
    assert (turn["outcome"], turn["phase"], turn["host_reason"]) == (
        "failed", "stt" if action == "transcribe" else "tts", reason)
    if action == "transcribe":
        assert payload["failure_detail"] == turn["stt_failure"] == status
    assert "private provider text" not in json.dumps([payload, turn])
    assert _durable_rows(device_runtime) == ([], [])


@pytest.mark.parametrize("action,status,body,content_type", [
    ("speech", 503, json.dumps(ASR), "application/json"),
    ("transcribe", 503, json.dumps(TTS), "application/json"),
    ("speech", 429, json.dumps(TTS), "application/json"),
    ("speech", 503, json.dumps(QUOTA), "application/json"),
    ("speech", 502, json.dumps(QUOTA), "application/json"),
    ("speech", 503, '{"error":"private provider text"}', "application/json"),
    ("speech", 429, '{"code":"model_quota_exhausted"}', "application/json"),
    ("speech", 503, json.dumps({**TTS, "extra": "private provider text"}), "application/json"),
    ("speech", 429, json.dumps(QUOTA) + " " * 1024, "application/json"),
    ("speech", 503, json.dumps(TTS), "text/plain"),
    ("speech", 429, "{", "application/json"),
    ("speech", 503, '{"error":"bad",' + json.dumps(TTS)[1:], "application/json"),
    ("speech", 429, "[]", "application/json"),
    ("speech", 503, json.dumps({**TTS, "code": "model_service_key_unavailable"}), "application/json"),
    ("speech", 429, json.dumps({**QUOTA, "error": "private provider text"}), "application/json"),
])
async def test_untrusted_cloud_errors_remain_generic(cloud, action, status, body, content_type):
    requests, replies = cloud
    response = web.Response(status=status, text=body, content_type=content_type)
    if len(body) > 1024:
        response.enable_chunked_encoding()  # No declared length: the reader must enforce the bound.
    replies.append(response)
    value = base64.b64encode(audio(16000)).decode() if action == "transcribe" else "Hello!"
    with pytest.raises(ValueError, match="^voice_upstream_unavailable$") as failure:
        await cloud_audio(V2Config.default(), action, value)
    assert failure.value.detail == status and len(requests) == 1


@pytest.mark.parametrize("status,mode", [(503, "stall"), (429, "truncated"), (503, "bad_gzip")])
async def test_unreadable_error_body_keeps_the_known_http_status(cloud, status, mode):
    requests, replies = cloud
    release = asyncio.Event()

    async def broken(request):
        headers = {"Content-Type": "application/json", "Content-Length": "200"}
        if mode == "bad_gzip":
            headers["Content-Encoding"] = "gzip"
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        await response.write(b' {"error":' if mode != "bad_gzip" else b"not a gzip stream")
        if mode == "stall":
            # Keep the socket alive past the total deadline. A per-chunk timeout would restart here.
            await asyncio.sleep(.8)
            await response.write(b'"partial"')
            await release.wait()
        else:
            request.transport.close()
        return response

    replies.append(broken)
    try:
        with pytest.raises(ValueError, match="^voice_upstream_unavailable$") as failure:
            await asyncio.wait_for(cloud_audio(V2Config.default(), "speech", "Hello!"), 1.6)
        assert failure.value.detail == status
        assert requests == [{"text": "Hello!"}]
    finally:
        release.set()


async def test_compressed_quota_error_is_still_classified(cloud):
    requests, replies = cloud
    replies.append(web.Response(status=429, body=gzip.compress(json.dumps(QUOTA).encode()),
                                headers={"Content-Encoding": "gzip"}, content_type="application/json"))
    with pytest.raises(ValueError, match="^voice_quota_exhausted$") as failure:
        await cloud_audio(V2Config.default(), "speech", "Hello!")
    assert failure.value.detail == 429 and requests == [{"text": "Hello!"}]


async def test_cancelling_error_body_read_propagates_to_the_caller(cloud):
    requests, replies = cloud
    sent, release = asyncio.Event(), asyncio.Event()

    async def stalled(request):
        response = web.StreamResponse(status=503, headers={"Content-Type": "application/json"})
        await response.prepare(request)
        await response.write(b'{"error":')
        sent.set()
        await release.wait()
        return response

    replies.append(stalled)
    task = asyncio.create_task(cloud_audio(V2Config.default(), "speech", "Hello!"))
    try:
        await asyncio.wait_for(sent.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert requests == [{"text": "Hello!"}]
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_short_clip_with_truncated_error_keeps_the_existing_single_retry_cue(device_runtime, monkeypatch, cloud):
    requests, replies = cloud

    async def truncated(request):
        response = web.StreamResponse(status=503, headers={"Content-Type": "application/json", "Content-Length": "200"})
        await response.prepare(request)
        await response.write(b'{"error":')
        request.transport.close()
        return response

    replies.extend([truncated, web.Response(body=audio(), content_type="audio/wav")])
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, voiced_frames=4)
            await _drain(ws)
    await _until(lambda: not device_runtime.controller.device_sessions.conversations, "conversation cleanup")
    [payload] = [payload for _, args, _, payload in observed["calls"] if args["action"] == "transcribe"]
    assert payload["ok"] and payload["outcome"] == "not_heard" and payload["failure_detail"] == 503
    # The next listen can also log a disconnected turn when the test closes the socket.
    [turn] = [row for row in diagnostics() if row["action"] == "turn" and row["turn"] == 1]
    assert (turn["outcome"], turn["stt_failure"]) == ("not_heard", 503)
    assert len(requests) == 2 and requests[0] == "transcribe"
    assert requests[1]["text"] == "I did not catch that. Please say it again."
    assert _durable_rows(device_runtime) == ([], [])


async def test_background_refusal_keeps_the_result_for_explicit_recovery(device_runtime, monkeypatch, cloud):
    requests, replies = cloud
    replies.extend([web.json_response({"text": "Check the file."}), web.Response(body=audio(), content_type="audio/wav"),
                    web.json_response(QUOTA, status=429), web.json_response({"text": "Read the previous result."}),
                    web.Response(body=audio(), content_type="audio/wav")])
    clock, completed = clocked(device_runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(device_runtime, SHORT)
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, device_runtime)
            await await_commit(device_runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await _until(lambda: any(args["action"] == "idle_release" for _, args, _, _ in observed["calls"]),
                         "failed preparation released")
            await no_wire(ws)
            assert not _pending_window(device_runtime)["requests"][rid]["settled"]
            assert not any(args["action"] == "playback" and args["request_id"] != rid
                           for _, args, _, _ in observed["calls"])
            [failure] = [row for row in diagnostics() if row["action"] == "notify"]
            assert (failure["outcome"], failure["host_reason"]) == ("failed", "voice_quota_exhausted")
            await wake(ws, sid)
            await _capture(ws)
            await playback(ws)
            await _until(lambda: bool(_pending_window(device_runtime)["requests"][rid]["settled"]), "matching drain")
            assert len(_durable_rows(device_runtime)[1]) == 1
            assert not replies and requests[-1]["text"] == SHORT
