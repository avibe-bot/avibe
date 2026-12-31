"""Local controls cross real managed pairing, WSS, UDS and playback ownership."""
from __future__ import annotations

import base64
import json
import os

import aiohttp
import pytest

from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair
from tests.test_device_session_e2e import (  # noqa: F401 - fixture dependencies
    _until,
    device_codec,
    device_home,
    device_runtime,
    published,
    voice_codec,
)
from tests.test_device_voice import audio
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="Real POSIX device listeners")]


@pytest.mark.parametrize("case,question,reply", [
    ("greeting", "Hello!", "Hello!"),
    ("volume", "声音大一点", "音量调到55了。"),
    ("mute", "静音", "已静音。"),
    ("battery", "还有多少电", "电量还剩67%。"),
    ("timeout", "还有多少电", "设备响应超时，暂时无法确认结果。"),
    ("unsupported", "还有多少电", "这台设备不支持查询状态。"),
    ("ambiguous_date", "What’s the date?", None),
    ("ambiguous_date_full", "What is the date?", None),
    ("miss", "请检查测试文件，然后告诉我结果。", None),
    ("old_firmware", "声音大一点", None),
])
async def test_managed_controls_keep_local_results_out_of_partner_delivery(
    device_runtime, monkeypatch, case, question, reply,
):
    """Negotiated hits stay local; misses and older firmware use the ordinary Session."""
    from avibe_device.server import AUDIO
    from core.handlers import device_voice

    runtime = device_runtime
    runtime.release.set()
    spoken, tool_calls = [], []

    async def provider(config, action, value, **_):
        if action == "transcribe":
            return {"text": question}
        assert action == "speech"
        spoken.append(value)
        return {"audio": base64.b64encode(audio()).decode()}

    monkeypatch.setattr(device_voice, "cloud_audio", provider)
    observed = _host_observer(monkeypatch)
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            features = {"avibe_voice": 1}
            if case != "old_firmware":
                features.update(mcp=True, avibe_voice_mcp=1)
            await ws.send_json({"type": "hello", "version": 2, "features": features, "audio_params": AUDIO})
            hello = await ws.receive_json(timeout=8)
            await ws.send_json({
                "type": "listen", "state": "detect", "protocol_version": 1, "route_revision": 4,
                "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"],
            })
            rid = await _capture(ws)
            if reply is not None and case != "greeting":
                expected = ["self.get_device_status"]
                if case in {"volume", "mute"}:
                    expected.append("self.audio_speaker.set_volume")
                for name in expected:
                    call = await ws.receive_json(timeout=8)
                    assert call["type"] == "mcp" and call["session_id"] == hello["session_id"], call
                    payload = call["payload"]
                    assert payload["method"] == "tools/call" and payload["params"]["name"] == name
                    tool_calls.append(payload["params"])
                    if case == "timeout":
                        continue
                    response = {"jsonrpc": "2.0", "id": payload["id"]}
                    if case == "unsupported":
                        response["error"] = {"code": -32601, "message": "tool_not_available"}
                    else:
                        value = {"battery": {"level": 67}, "audio_speaker": {"volume": 40},
                                 "screen": {"brightness": 70}, "wifi": {"ssid": "PRIVATE-SSID"}}
                        if name != "self.get_device_status":
                            assert payload["params"]["arguments"] == {"volume": 0 if case == "mute" else 55}
                            value = True
                        response["result"] = {"isError": False, "content": [{"type": "text", "text": json.dumps(value)}]}
                    await ws.send_json({"type": "mcp", "session_id": hello["session_id"], "payload": response})
            if reply is not None:
                await _until(lambda: bool(spoken), "local confirmation reached speech")
                [conversation] = runtime.controller.device_sessions.conversations.values()
                envelope = conversation.envelope
                assert envelope.request_id == rid
                assert envelope.source_request_id is None and envelope.outputs == ()
            await _drain(ws)
            sessions = runtime.controller.device_sessions
            [conversation] = sessions.conversations.values()
            assert conversation.envelope is None
            from storage import voice_hardware_setting
            from storage.db import get_cached_sqlite_engine
            from storage.models import state_meta
            from sqlalchemy import select

            with get_cached_sqlite_engine().connect() as conn:
                raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == voice_hardware_setting.PENDING_KEY))
            assert set(json.loads(raw)["requests"] if raw else {}) == (set() if reply else {rid})
            calls = observed["calls"]
            _, transcribe, peer, result = next(call for call in calls if call[1]["action"] == "transcribe")
            assert result["ok"] and peer.pid == conversation.binding.launch.pid
            assert transcribe["conversation_id"] == conversation.id and transcribe["request_id"] == rid
            receipts = [(args, result) for _, args, _, result in calls if args["action"] == "playback"]
            assert [args.get("phase", "drained") for args, _ in receipts] == ["started", "drained"]
            assert all(args["request_id"] == rid and args["segment_ids"] == ["s1"] and result["ok"]
                       for args, result in receipts)
            assert spoken == [reply or "I'll ask Vibey to handle it."]
            rows, deliveries = _durable_rows(runtime)
            if reply is not None:
                assert not rows and not deliveries and not runtime.tool.calls
                assert not runtime.harness.provider.requests
                assert sum(args["action"] == "chat_stream" for _, args, _, _ in calls) == int(case == "greeting")
                assert runtime.controller.device_chat is None
            else:
                await _until(lambda: runtime.finished.is_set(), "partner tool finished")
                rows, deliveries = _durable_rows(runtime)
                assert len(deliveries) == 1 and len(runtime.tool.calls) == 1
                assert [row["content_text"] for row in rows if row["type"] == "user"] == [question]
                assert not tool_calls
            assert "PRIVATE-SSID" not in json.dumps([args for _, args, _, _ in calls])
    await _until(lambda: not runtime.controller.device_sessions.conversations, "control conversation closed")
    assert "PRIVATE-SSID" not in (root / "plugin.log").read_text()
