"""Released-host negotiation and launch continuity over real child/WSS/UDS.

The retained legacy handler is the released d86e4013 handler with its name
changed. Switching that handler at the real UDS route models a host-version
switch; it does not claim an installed-package or OS-process restart. Kernel
peers, managed launches, pairing, codecs and transport remain real.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import struct
from types import SimpleNamespace

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.bots import BotService
from core.handlers.device_voice import cloud_audio
from storage import voice_hardware_setting
from storage.models import message_deliveries, messages, state_meta
from tests.agent_core.fakes import assistant
from tests.test_device_chat import SyntheticHub
from tests.test_device_pairing_v2 import Device, _pinned_context
from tests.test_device_session_e2e import (  # noqa: F401 - shared fixture dependencies
    ANSWER,
    _until,
    device_codec,
    device_home,
    device_runtime,
    published,
    voice_codec,
)
from tests.test_device_voice import audio, site
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="Real POSIX device listeners")]


def _host_observer(monkeypatch, *, legacy=False):
    """Observe only server-owned peers; never replace or synthesize one."""
    from core.handlers import device_voice

    current = device_voice.handle_device_voice
    observed = {"legacy": legacy, "calls": []}

    async def route(controller, request, *, run_sync=asyncio.to_thread, emit=None, peer=None):
        old = observed["legacy"]
        if old:
            result = await device_voice._handle_legacy_device_voice(
                controller, request, run_sync=run_sync, emit=emit,
            )
        else:
            result = await current(controller, request, run_sync=run_sync, emit=emit, peer=peer)
        observed["calls"].append((old, dict(request.arguments), peer, result["payload"]))
        return result

    monkeypatch.setattr(device_voice, "handle_device_voice", route)
    return observed


async def _pair(client, root):
    from avibe_device import v2_service
    from avibe_device.v2 import Identity

    address = v2_service.status(root)["listener"]
    assert address is not None, "No live listener at pairing after setup"
    base = f'https://127.0.0.1:{address["port"]}/device/v2'
    board = Device(Identity(root).fingerprint())
    pin = _pinned_context(root)
    async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as response:
        assert response.status == 200
        claimed = await response.json()
    assert v2_service.bind(root, code=claimed["code"], bot="main")["paired"]
    return board, base, pin


async def _wake(ws):
    from avibe_device.server import AUDIO

    await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1}, "audio_params": AUDIO})
    hello = await ws.receive_json(timeout=8)
    assert hello["type"] == "hello"
    await ws.send_json({
        "type": "listen", "state": "detect", "protocol_version": 1, "route_revision": 4,
        "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"],
    })


async def _capture(ws, *, silent=False, voiced_frames=4, start=None):
    from avibe_device.codec import Codec, NO_SPEECH_FRAMES

    if start is None:
        start = await ws.receive_json(timeout=8)
    assert start["type"] == "listen" and start["state"] == "start"
    await ws.send_json(start)
    codec = Codec()
    pcm = struct.pack("<960h", *[int(6000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(960)])
    frames = [bytes(1920)] * NO_SPEECH_FRAMES if silent else [pcm] * voiced_frames + [bytes(1920)] * 14
    for frame in frames:
        await ws.send_bytes(codec.encode(frame))
        await asyncio.sleep(.002)
    stop = await ws.receive_json(timeout=8)
    assert stop == {**start, "state": "stop"}
    await ws.send_json(stop)
    return start["request_id"]


async def _drain(ws):
    tts = await ws.receive_json(timeout=8)
    assert tts["type"] == "tts" and tts["state"] == "start"
    await ws.send_json({**tts, "type": "playback", "state": "started"})
    frames = 0
    while True:
        packet = await ws.receive(timeout=8)
        if packet.type == aiohttp.WSMsgType.TEXT:
            assert json.loads(packet.data) == {**tts, "state": "stop"}
            break
        assert packet.type == aiohttp.WSMsgType.BINARY
        frames += 1
    assert frames > 0
    await ws.send_json({**tts, "type": "playback", "state": "drained",
                        "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
    # Receipt acceptance precedes the next capture, not merely the socket write.
    following = await ws.receive_json(timeout=8)
    assert following["type"] == "listen" and following["state"] == "start"
    return following


def _durable_rows(runtime):
    with runtime.engine.connect() as conn:
        rows = conn.execute(select(messages).where(messages.c.session_id == runtime.session_id)).mappings().all()
        deliveries = conn.execute(select(message_deliveries).where(
            message_deliveries.c.session_id == runtime.session_id)).mappings().all()
    return rows, deliveries


async def test_detached_bundled_listener_renegotiates_old_new_old_hosts(device_runtime, monkeypatch):
    """Old strict open stays isolated; the same surviving child has no new-host authority."""
    from avibe_device import v2_service
    from avibe_device.host import Host, HostFailure
    from avibe_device.v2_server import verified_listener
    from core.handlers import device_chat, device_realtime, device_voice

    runtime = device_runtime
    root = voicebox_settings.state_dir()
    manager = runtime.controller.device_listeners
    managed = await manager.ensure_async(voicebox_settings.DEFAULT_MODEL)
    managed_child = manager._launches[managed.model][1]
    await asyncio.to_thread(v2_service.stop, root)
    await asyncio.to_thread(managed_child.wait, timeout=5)
    observed = _host_observer(monkeypatch, legacy=True)
    provider_requests = []
    runtime.controller.model_hub_runtime = SyntheticHub()

    class Provider:
        async def stream(self, request, cancel):
            provider_requests.append(request)
            yield Done(assistant("旧宿主的独立回答。"))

        async def aclose(self):
            pass

    async def unavailable_realtime(*args, **kwargs):
        raise ValueError("voice_unavailable")

    async def local_audio(config, action, value, **_):
        if action == "transcribe":
            return {"text": "你好，请用一句话回答。"}
        assert action == "speech"
        return {"audio": base64.b64encode(audio()).decode()}

    monkeypatch.setattr(device_chat, "create_adapter", lambda *a, **kw: Provider())
    monkeypatch.setattr(device_realtime.RealtimeSession, "turn", unavailable_realtime)
    monkeypatch.setattr(device_voice, "cloud_audio", local_audio)
    # This is the released detached launch path, intentionally outside the new
    # Controller registry. Hold its real Popen for cleanup, never register its PID.
    detached = await asyncio.to_thread(
        v2_service.launch, root, bind="127.0.0.1", port=voicebox_settings.LISTENER_PORT,
    )
    try:
        await _until(lambda: verified_listener(root) is not None or detached.poll() is not None,
                     "detached listener readiness")
        assert detached.poll() is None
        lease = verified_listener(root)
        assert lease["pid"] == detached.pid
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin = await _pair(client, root)
            # The old handler's strict schema really refuses Session fields;
            # successful WSS negotiation below must send its released field set.
            with pytest.raises(HostFailure, match="invalid_device_request"):
                await Host().call("open", device_id="board", binding_id="board", generation=1)

            for phase in ("old", "new", "old_again"):
                observed["legacy"] = phase != "new"
                offset = len(observed["calls"])
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                    await _wake(ws)
                    if phase == "new":
                        packet = await ws.receive(timeout=8)
                        assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                    else:
                        await _capture(ws)
                        await _drain(ws)
                    await ws.close()
                await _until(lambda: not runtime.controller.device_chat or runtime.controller.device_chat.active is None,
                             "old conversation cleanup")
                calls = observed["calls"][offset:]
                child_calls = [(args, peer, result) for _, args, peer, result in calls
                               if peer is not None and peer.pid == detached.pid]
                statuses = [result for args, _, result in child_calls if args["action"] == "status"]
                assert len(statuses) == 1
                if phase == "new":
                    assert statuses[0]["ok"] is False and statuses[0]["code"] == "device_voice_unavailable"
                    assert not any(args["action"] in {"open", "voice_turn", "transcribe", "chat_stream", "speech"}
                                   for args, _, _ in child_calls)
                    with pytest.raises(HostFailure, match="device_voice_unavailable"):
                        await Host().call("status")  # Real ordinary UDS caller, no listener identity.
                else:
                    assert statuses[0]["execution_policy"] == "device_voice_chat_v2"
                    [opened] = [(args, result) for args, _, result in child_calls if args["action"] == "open"]
                    args, response = opened
                    assert set(args) == {"action", "device_id", "bot"} and args["bot"] == "main"
                    history = runtime.controller.device_chat.history(response["conversation_id"])
                    assert history["policy"] == "device_voice_chat_v2"
                    assert history["turns"][0]["output"] == "旧宿主的独立回答。"
                    assert history["turns"][0]["playback_status"] == "drained"
                assert detached.poll() is None and verified_listener(root) == lease
                assert _durable_rows(runtime) == ([], [])
                assert not runtime.tool.calls and not runtime.controller.device_sessions.conversations
        assert len(provider_requests) == 2
        assert all(request.tools == () and request.endpoint.hosted_tools == {} for request in provider_requests)
    finally:
        await asyncio.to_thread(manager._end_child, detached)
        await asyncio.to_thread(detached.wait, timeout=5)


def _pending_window(runtime):
    with runtime.engine.connect() as conn:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == voice_hardware_setting.PENDING_KEY))
    return json.loads(raw) if raw else {}


async def test_retarget_round_trip_does_not_restore_prior_launch_playback(device_runtime, monkeypatch):
    """The same final target cannot resurrect a retired durable window."""
    from avibe_device import v2_service
    from avibe_device.v2 import Store

    runtime = device_runtime
    root = voicebox_settings.state_dir()
    manager = runtime.controller.device_listeners
    sessions = runtime.controller.device_sessions
    first = await manager.ensure_async(voicebox_settings.DEFAULT_MODEL)
    observed = _host_observer(monkeypatch)
    with BotService() as bots:
        other = bots.create_bot(display_name="Other", handle="other")
        bots.store.update(other.agent.name, model="test-model")
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            original = await _capture(ws)
            await _drain(ws)
            await asyncio.wait_for(runtime.entered.wait(), 8)
            [old_conversation] = sessions.conversations.values()
            assert old_conversation.binding.launch == first
            await ws.close()
        await _until(lambda: not sessions.conversations, "old audio waiter closed")
        runtime.release.set()
        await asyncio.wait_for(runtime.finished.wait(), 8)
        await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight,
                     "ordinary Session committed")
        window = _pending_window(runtime)
        assert original in window["requests"] and not window["requests"][original]["settled"]
        rows, deliveries = _durable_rows(runtime)
        assert [row["content_text"] for row in rows if row["type"] == "result"] == [ANSWER]
        assert len(deliveries) == 1
        await asyncio.to_thread(v2_service.stop, root)
        await asyncio.to_thread(manager._launches[first.model][1].wait, timeout=5)
        store = Store(root)
        from avibe_device.continuity import verified_revision

        before = store.status()
        with store._locked():
            first_revision = verified_revision(store.path, store._read())
        store.set_bot("other", running=False)
        store.set_bot("main", running=False)
        assert store.status() == before
        with store._locked():
            assert verified_revision(store.path, store._read()) not in {None, first_revision}

        second = await manager.ensure_async(voicebox_settings.DEFAULT_MODEL)
        assert second.launch_id != first.launch_id and second.pid != first.pid
        offset = len(observed["calls"])
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, silent=True)
            packet = await ws.receive(timeout=8)
            assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        await _until(lambda: not sessions.conversations, "new empty capture closed")
        calls = observed["calls"][offset:]
        new_child = [(args, peer, result) for _, args, peer, result in calls
                     if peer is not None and peer.pid == second.pid]
        [recovery] = [result for args, _, result in new_child if args["action"] == "chat_stream"]
        assert recovery["ok"] is True and recovery["outcome"] == "silent"
        assert not any(args["action"] in {"speech", "playback", "transcribe"} for args, _, _ in new_child)
        assert _pending_window(runtime) == window  # Physical old rows are logically ineligible.
        assert _durable_rows(runtime) == (rows, deliveries)
        assert len(runtime.tool.calls) == 1 and runtime.calls == ["transcribe", "speech"]


async def test_managed_reply_plays_and_matching_wire_drain_settles_it(device_runtime, monkeypatch):
    """New Session playback uses real codec/WSS and its actual host receipt owner."""
    from core.handlers import device_voice

    runtime = device_runtime
    original_audio = device_voice.cloud_audio
    spoken = []

    async def audio_provider(config, action, value, **_):
        if action == "transcribe":
            if spoken:
                return {"text": "Read the previous result."}
            return await original_audio(config, action, value)
        assert action == "speech"
        spoken.append(value)
        return {"audio": base64.b64encode(audio()).decode()}

    monkeypatch.setattr(device_voice, "cloud_audio", audio_provider)
    observed = _host_observer(monkeypatch)
    runtime.release.set()
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            rid = await _capture(ws)
            following = await _drain(ws)
            sessions = runtime.controller.device_sessions
            [conversation] = sessions.conversations.values()
            assert conversation.envelope is None
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            assert spoken == ["I'll ask Vibey to handle it."]
            await _until(lambda: runtime.finished.is_set() and runtime.session_id not in runtime.controller.session_turns.in_flight,
                         "Session result committed")
            recovery = await _capture(ws, start=following)
            await _drain(ws)
            import hashlib

            [result_row] = [row for row in _durable_rows(runtime)[0] if row["type"] == "result"]
            assert _pending_window(runtime)["requests"][rid]["settled"] == {
                result_row["id"]: hashlib.sha256(ANSWER.encode()).hexdigest()}
            assert spoken[1:] == [ANSWER]
            assert len(_durable_rows(runtime)[1]) == 1
            receipts = [(args, result) for _, args, _, result in observed["calls"] if args["action"] == "playback"]
            assert [args["request_id"] for args, _ in receipts] == [rid, rid, recovery, recovery]
            assert [args.get("phase", "drained") for args, _ in receipts] == ["started", "drained"] * 2
            assert all(args["segment_ids"] == ["s1"] and result["ok"]
                       for args, result in receipts)
            await ws.close()
    await _until(lambda: not runtime.controller.device_sessions.conversations, "managed playback closed")
    assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize(("short", "status"), [(False, 502), (True, 502), (True, 200)])
async def test_managed_stt_failure_reaches_plugin_without_changing_short_clip_policy(
    device_runtime, monkeypatch, short, status,
):
    """A real managed peer carries safe STT diagnostics; only the host recovers short clips."""
    runtime = device_runtime
    requests, spoken = [], []

    async def transcribe(request):
        requests.append(await request.read())
        await asyncio.sleep(.06)
        if status == 200:
            return web.json_response({"text": ""})
        return web.Response(status=502, text="private provider failure body")

    async def speech(request):
        spoken.append(await request.json())
        return web.Response(body=audio(), content_type="audio/wav")

    # The cloud is asked for the voice of the partner the box talks with: the chosen one, else the default.
    from core.bots import BotService

    voice = "xunanchuan_v3.1" if status == 502 else "longanlingxin_v3.1"
    if status == 502:
        with BotService() as service:
            service.update_bot("main", voice=voice)
    upstream = web.Application()
    upstream.router.add_post("/v1/audio/transcriptions", transcribe)
    upstream.router.add_post("/v1/audio/speech", speech)
    runner, port = await site(upstream)
    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", cloud_audio)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="synthetic", device_secret="synthetic",
    ))
    runtime.controller.config.audio_asr.enabled = True
    observed = _host_observer(monkeypatch)
    root = voicebox_settings.state_dir()
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin = await _pair(client, root)
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await _wake(ws)
                await _capture(ws, voiced_frames=4 if short else 12)
                if short:
                    await _drain(ws)
                else:
                    assert (await ws.receive(timeout=8)).type in {
                        aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                    }
        await _until(lambda: not runtime.controller.device_sessions.conversations, "STT conversation closed")
        calls = observed["calls"]
        _, args, peer, payload = next(call for call in calls if call[1]["action"] == "transcribe")
        assert peer is not None and args["short_clip"] is short
        assert len(requests) == 1 and requests[0]
        rows = [json.loads(line) for line in (root / "plugin.log").read_text().splitlines()]
        turn = next(row for row in rows if row["action"] == "turn")
        if short:
            assert payload["ok"] and payload["outcome"] == "not_heard"
            assert turn["outcome"] == "not_heard"
            assert [(set(said), said["voice"]) for said in spoken] == [({"text", "voice"}, voice)]
        else:
            assert not payload["ok"] and payload["reason"] == "voice_upstream_unavailable"
            assert payload.get("failure_detail") == 502
            assert (turn["phase"], turn["host_reason"], turn["stt_failure"]) == (
                "stt", "voice_upstream_unavailable", 502,
            )
            assert turn["stt_ms"] >= 50 and spoken == []
        if status == 502:
            assert payload.get("failure_detail") == turn.get("stt_failure") == 502
        else:
            assert "failure_detail" not in payload and "stt_failure" not in turn
        assert "private provider failure body" not in json.dumps(rows)
        assert "private provider failure body" not in json.dumps([call[3] for call in calls])
        assert runtime.tool.calls == []
        assert not any(args["action"] == "voice_turn" for _, args, _, _ in calls)
    finally:
        await runner.cleanup()
