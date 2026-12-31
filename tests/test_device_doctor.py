"""Actual CLI/Host diagnostics against new and released handlers, without IPC.

The transport alone is substituted; bot resolution uses isolated SQLite. A
doctor must not negotiate managed authority or recover/write pairing files.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import json

import pytest

from core.control_requests import new_request
from core.handlers import device_voice
from tests.test_device_voice import controller  # noqa: F401


class Content:
    def __init__(self, response):
        self.data = json.dumps(response).encode()

    async def iter_chunked(self, size):
        yield self.data


@pytest.mark.parametrize("host_version", ["new", "legacy"])
@pytest.mark.parametrize("condition", ["healthy", "unpaired", "host_down", "target_missing", "codec_missing"])
def test_doctor_is_readonly_and_compatible(controller, monkeypatch, tmp_path, capsys, host_version, condition):
    from avibe_device import cli, codec

    root = tmp_path / "doctor"
    if condition != "unpaired":
        root.mkdir()
        # An unfinished provision deliberately exercises the read-only boundary:
        # Pairing.status() would recover this marker and create state.lock.
        stage = root / "stage"
        stage.write_text("pending artifact")
        (root / "device.json").write_text(json.dumps({
            "enabled": True, "device_id": "board", "bot": "missing" if condition == "target_missing" else "main",
            "provision_stage": str(stage), "token": "never-print-this",
        }))
    before = {p.name: p.read_bytes() for p in root.iterdir()} if root.exists() else {}
    calls = []

    def load_codec():
        if condition == "codec_missing":
            raise OSError("not installed")
        return object()

    monkeypatch.setattr(codec, "Codec", load_codec)
    handler = (device_voice.handle_device_voice if host_version == "new"
               else device_voice._handle_legacy_device_voice)

    @asynccontextmanager
    async def transport(action, arguments, **options):
        calls.append((action, arguments))
        if condition == "host_down":
            raise OSError("private socket detail")
        response = await handler(controller, new_request("device.voice", {"action": action, **arguments}))
        yield "application/json", Content(response)

    monkeypatch.setattr("vibe.internal_client.device_voice_stream", transport)
    exit_code = cli.main(["--state-dir", str(root), "doctor"])
    raw = capsys.readouterr().out
    checks = json.loads(raw)
    assert calls == [("target", {"bot": "missing" if condition == "target_missing" else "main"})]
    assert checks["host_available"] is (condition != "host_down")
    assert checks["target_available"] is (condition not in {"host_down", "target_missing"})
    assert checks["paired"] is (condition != "unpaired")
    assert checks["codec_available"] is (condition != "codec_missing")
    assert exit_code == (0 if condition == "healthy" else 1)
    if condition == "target_missing":
        assert checks["code"] == "device_target_missing"
    assert not {"conversation_id", "execution_policy", "asr_available", "tts_available"} & checks.keys()
    assert "never-print-this" not in raw and "private socket detail" not in raw
    assert ({p.name: p.read_bytes() for p in root.iterdir()} if root.exists() else {}) == before
    assert root.exists() is (condition != "unpaired")
    if host_version == "new":
        assert getattr(controller, "device_chat", None) is None


@pytest.mark.parametrize("action", ["status", "open", "speech", "ensure"])
async def test_diagnostic_does_not_grant_ordinary_cli_managed_actions(controller, action):
    from core.delivery_wakes import DeliveryWakes
    from core.device_listener import ManagedListeners
    from core.handlers.device_session import DeviceSessions

    async def dispatch(_payload):
        pytest.fail("diagnostics must not dispatch")

    wakes = DeliveryWakes(dispatch)
    listeners = ManagedListeners()
    controller.device_sessions = DeviceSessions(controller, listeners, wakes)
    try:
        target = await device_voice.handle_device_voice(
            controller, new_request("device.voice", {"action": "target", "bot": "main"}))
        assert target["payload"]["ok"]
        args = {"action": action}
        if action == "open":
            args.update(device_id="board", binding_id="board", generation=1)
        elif action == "speech":
            args["text"] = "Done."
        if action == "ensure":
            from core.handlers.cli_requests import handle_control_request

            response = await handle_control_request(controller, new_request(
                "device.voice.listener", {"action": "ensure", "model": "m5stack-cores3"}).to_payload())
        else:
            response = await device_voice.handle_device_voice(controller, new_request("device.voice", args))
        assert not response["payload"]["ok"]
        assert not controller.device_sessions.conversations
    finally:
        await wakes.close()
