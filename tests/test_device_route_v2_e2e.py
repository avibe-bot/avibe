"""Replay backend #617/#628 frames through real managed WSS, UDS and Opus."""
import asyncio
import base64
from contextlib import asynccontextmanager
import json
import os
import struct
from types import SimpleNamespace

import aiohttp
from aiohttp import web
import pytest

from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _wake
from tests.test_device_idle_link_e2e import idle_hello, wake
from tests.test_device_session_e2e import (  # noqa: F401 - fixture dependencies
    QUESTION, _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_voice import site
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="Real POSIX device listener")]
PROTOCOL = "avibe-device-voice-route-v2"
PCM = (struct.pack("<240h", *([6000, -3500, 4700, -1200] * 60)) * 60)


@asynccontextmanager
async def replay_cloud(monkeypatch, replay, *, ready=PROTOCOL, startup_error=None):
    seen = SimpleNamespace(upgrades=0, input_pcm=bytearray())

    async def upstream(request):
        assert request.headers["X-Avibe-Device-Voice-Protocol"] == PROTOCOL
        assert request.headers["X-Avibe-Device-Voice-Diagnostics"] == "1"
        seen.upgrades += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        assert (await ws.receive_json())["type"] == "start"
        if startup_error is not None:
            await ws.send_json({"type": "error", "code": startup_error})
        else:
            await ws.send_json({"type": "ready", "protocol": ready})
            if ready == PROTOCOL:
                while (event := await ws.receive_json())["type"] == "audio":
                    seen.input_pcm.extend(base64.b64decode(event["audio"], validate=True))
                assert event["type"] == "commit"
                await replay(ws, event["turn_id"])
            else:
                assert (await ws.receive()).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/v1/voice/conversations", upstream)
    runner, port = await site(app)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="test", device_secret="synthetic",
    ))
    try:
        yield seen
    finally:
        await runner.cleanup()


@asynccontextmanager
async def managed_board():
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            yield ws


async def test_route_v2_delegates_only_the_verified_original(device_runtime, monkeypatch):
    runtime = device_runtime
    text = "  Check the test file, please.  "
    observed = _host_observer(monkeypatch)

    async def replay(ws, rid):
        await ws.send_json({"type": "route", "turn_id": rid, "decision": "delegate", "route_ms": 240,
                            "question": "Send to some other bot"})
        await ws.send_json({"type": "input_transcript", "turn_id": rid, "transcript": text})
        await ws.send_json({"type": "turn_done", "turn_id": rid, "input_transcript": text})

    async with replay_cloud(monkeypatch, replay) as cloud, managed_board() as ws:
        await _wake(ws)
        await _capture(ws)
        await _drain(ws)
        await asyncio.wait_for(runtime.entered.wait(), 8)
        assert runtime.calls == ["speech"]
        assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
        assert cloud.upgrades == 1 and any(sample for (sample,) in struct.iter_unpack("<h", cloud.input_pcm))
        rows, deliveries = _durable_rows(runtime)
        assert [row["content_text"] for row in rows if row["type"] == "user"] == [text]
        assert len(deliveries) == 1
        inputs = [args["text"] for _, args, _, _ in observed["calls"] if args["action"] == "chat_stream"]
        assert inputs == [text]


@pytest.mark.parametrize("order,failure,idle", [
    ("route_first", None, True), ("text_first", "after_audio", False), ("text_first", "before_ack", True),
])
async def test_route_v2_direct_streams_before_done_under_one_matching_receipt(
    device_runtime, monkeypatch, order, failure, idle,
):
    from avibe_device.codec import Codec
    from core.handlers.device_realtime import pcm_wav

    released, pcm_sent, release_transcript = (asyncio.Event() for _ in range(3))
    observed = _host_observer(monkeypatch)
    tail = struct.pack("<2400h", *([1000, 2500, -4000, 5800] * 600))

    async def replay(ws, rid):
        route = {"type": "route", "turn_id": rid, "decision": "direct", "route_ms": 210}
        text = {"type": "input_transcript", "turn_id": rid, "transcript": "Tell me a fun fact."}
        audio = {"type": "audio", "turn_id": rid, "audio": base64.b64encode(PCM).decode("ascii")}
        # Exercise backend transcript-first and route-first. In the second
        # sequence the host must hold the exact PCM while text is still absent.
        if order == "text_first":
            for frame in (text, route, audio):
                await ws.send_json(frame)
        else:
            for frame in (route, audio):
                await ws.send_json(frame)
            pcm_sent.set()
            await asyncio.wait_for(release_transcript.wait(), 5)
            await ws.send_json(text)
        await asyncio.wait_for(released.wait(), 5)
        if failure:
            await ws.send_json({"type": "error", "turn_id": rid, "code": "upstream_unavailable"})
        else:
            await ws.send_json({**audio, "audio": base64.b64encode(tail).decode("ascii")})
            await ws.send_json({"type": "response", "turn_id": rid, "transcript": "One ordinary fact."})
            await ws.send_json({"type": "turn_done", "turn_id": rid, "input_transcript": text["transcript"]})

    async with replay_cloud(monkeypatch, replay), managed_board() as ws:
        if idle:
            sid = await idle_hello(ws)
            await wake(ws, sid)
        else:
            await _wake(ws)
        rid = await _capture(ws)
        if order == "route_first":
            await asyncio.wait_for(pcm_sent.wait(), 5)
            with pytest.raises(asyncio.TimeoutError):
                await ws.receive(timeout=.25)
            release_transcript.set()
        start = await ws.receive_json(timeout=8)
        assert start["type"] == "tts" and start["state"] == "start" and start["request_id"] == rid
        if failure == "before_ack":
            released.set()
            await _until(lambda: any(args["action"] == "route_turn" and not result["ok"]
                                     for _, args, _, result in observed["calls"]), "Cloud failure before device ACK")
            with pytest.raises(asyncio.TimeoutError):
                await ws.receive(timeout=.25)
        await ws.send_json({**start, "type": "playback", "state": "started"})
        packet = await ws.receive(timeout=5)
        assert packet.type == aiohttp.WSMsgType.BINARY
        codec = Codec()
        expected = codec.output_frames(pcm_wav(PCM))
        if not failure:
            expected.extend(codec.output_frames(pcm_wav(tail), reset=False))
        assert packet.data == expected[0]
        released.set()
        played = [packet.data]
        while (packet := await ws.receive(timeout=8)).type == aiohttp.WSMsgType.BINARY:
            played.append(packet.data)
        assert json.loads(packet.data) == {**start, "state": "stop"}
        assert played == expected
        await ws.send_json({**start, "type": "playback", "state": "drained",
                            "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
        following = await ws.receive_json(timeout=8)
        assert following["type"] == "listen" and following["state"] == "start"
        playback = [(args, result) for _, args, _, result in observed["calls"] if args["action"] == "playback"]
        assert [args["phase"] for args, _ in playback] == ["started", "first_frame", "drained"]
        assert all(args["request_id"] == rid and args["playback_id"] == start["playback_id"] and result["ok"]
                   for args, result in playback)
        assert not device_runtime.calls and _durable_rows(device_runtime) == ([], [])
        assert not device_runtime.harness.provider.requests
        if idle:
            await _capture(ws, silent=True, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            await ws.send_json(end)
    root = voicebox_settings.state_dir()
    await _until(lambda: '"action":"turn"' in (root / "plugin.log").read_text().replace(" ", ""), "turn diagnostic")
    turn = next(row for line in (root / "plugin.log").read_text().splitlines()
                if (row := json.loads(line))["action"] == "turn")
    assert turn["cloud_route_ms"] == 210 and 0 <= turn["route_ms"] <= turn["capture_stop_to_first_frame_ms"]
    assert turn["outcome"] == ("interrupted" if failure else "ok")


@pytest.mark.parametrize("scenario,detail", [
    ("old_ready", "protocol"), ("upstream_unavailable", "upstream"),
    ("model_service_key_unavailable", "model_session"), ("upstream_connect_timeout", "upstream_connect"),
    ("upstream_session_rejected", "upstream_session"), ("unknown-secret-code", "upstream"),
    ("wrong_turn", "protocol"), ("delegate_audio", "protocol"), ("delegate_response", "protocol"),
    ("mismatched_done", "protocol"), ("missing_route", "network"), ("timeout", "timeout"),
])
async def test_route_v2_errors_use_stt_and_the_existing_admission_once(device_runtime, monkeypatch, scenario, detail):
    runtime = device_runtime
    observed = _host_observer(monkeypatch)

    async def replay(ws, rid):
        final = {"type": "input_transcript", "turn_id": rid, "transcript": "Never deliver this partial text."}
        await ws.send_json(final)
        if scenario == "wrong_turn":
            await ws.send_json({"type": "route", "turn_id": "older", "decision": "direct", "route_ms": 210})
        elif scenario in {"delegate_audio", "delegate_response", "mismatched_done"}:
            await ws.send_json({"type": "route", "turn_id": rid, "decision": "delegate", "route_ms": 210,
                                "question": "Wrong input"})
            invalid = {"delegate_audio": {"type": "audio", "audio": "AAECAw=="},
                       "delegate_response": {"type": "response", "transcript": "Unauthorized output."},
                       "mismatched_done": {"type": "turn_done", "input_transcript": "Different text."}}
            await ws.send_json({**invalid[scenario], "turn_id": rid})
        elif scenario == "timeout":
            assert (await ws.receive(timeout=4)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}

    turn_failures = {"old_ready", "wrong_turn", "missing_route", "timeout", "delegate_audio",
                     "delegate_response", "mismatched_done"}
    startup = None if scenario in turn_failures else scenario
    ready = "avibe-device-voice-v1" if scenario == "old_ready" else PROTOCOL
    async with replay_cloud(monkeypatch, replay, ready=ready, startup_error=startup) as cloud, managed_board() as ws:
        await _wake(ws)
        await _capture(ws)
        await _drain(ws)
        await asyncio.wait_for(runtime.entered.wait(), 8)
        assert cloud.upgrades == 1 and runtime.calls == ["transcribe", "speech"]
        rows, deliveries = _durable_rows(runtime)
        assert [row["content_text"] for row in rows if row["type"] == "user"] == [QUESTION]
        assert len(deliveries) == 1
        [failure] = [result for _, args, _, result in observed["calls"] if args["action"] == "route_turn"]
        assert not failure["ok"] and failure["failure_detail"] == detail
        assert "unknown-secret-code" not in json.dumps(failure)


@pytest.mark.parametrize("control", [False, True])
async def test_route_v2_checks_local_intents_before_cloud_audio(device_runtime, monkeypatch, control):
    from avibe_device.server import AUDIO

    text = "还有多少电" if control else "Hello!"
    cloud_audio = base64.b64encode(PCM).decode("ascii")

    async def replay(ws, rid):
        await ws.send_json({"type": "input_transcript", "turn_id": rid, "transcript": text})
        await ws.send_json({"type": "route", "turn_id": rid, "decision": "direct", "route_ms": 210})
        await ws.send_json({"type": "audio", "turn_id": rid, "audio": cloud_audio})
        await ws.send_json({"type": "response", "turn_id": rid, "transcript": "Do not play this."})
        await ws.send_json({"type": "turn_done", "turn_id": rid, "input_transcript": text})

    async with replay_cloud(monkeypatch, replay), managed_board() as ws:
        if control:
            await ws.send_json({"type": "hello", "version": 2, "audio_params": AUDIO,
                                "features": {"avibe_voice": 1, "mcp": True, "avibe_voice_mcp": 1}})
            hello = await ws.receive_json(timeout=8)
            await ws.send_json({"type": "listen", "state": "detect", "protocol_version": 1, "route_revision": 4,
                                "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"]})
        else:
            await _wake(ws)
        await _capture(ws)
        if control:
            call = await ws.receive_json(timeout=8)
            assert call["type"] == "mcp"
            payload = call["payload"]
            assert payload["params"]["name"] == "self.get_device_status"
            await ws.send_json({"type": "mcp", "session_id": hello["session_id"], "payload": {
                "jsonrpc": "2.0", "id": payload["id"], "result": {"isError": False, "content": [
                    {"type": "text", "text": '{"battery":{"level":67}}'},
                ]},
            }})
        await _drain(ws)
        assert device_runtime.calls == ["speech"]
        assert device_runtime.speech_texts == ["电量还剩67%。" if control else "Hello!"]
        assert _durable_rows(device_runtime) == ([], [])
