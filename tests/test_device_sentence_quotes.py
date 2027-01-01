"""Projection and plugin parsing must agree on complete quoted sentences.

The owner fixture uses real committed output storage, with explicit doubles for
listener identity and completed execution. Transport below delivers the actual
handler's NDJSON to Host; it is not kernel-peer or device playback evidence.
"""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import hashlib
import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.control_requests import new_request, result
from core.handlers.device_voice import handle_device_voice
from tests.test_device_session_receipts import receipt_owner  # noqa: F401


class Lines:
    def __init__(self, events):
        self.lines = [json.dumps(event).encode() + b"\n" for event in events]

    async def __aiter__(self):
        for line in self.lines:
            yield line

    async def iter_chunked(self, size):
        for line in self.lines:
            yield line


@pytest.mark.skipif(os.name == "nt", reason="POSIX pairing Store")
@pytest.mark.parametrize("text", [
    'She said "Done."',
    "结果是“已完成。”",
    "He said ‘Done.’",
    "结果是「已完成。」",
    "结果是『已完成。』",
    'She said “He said 「Done!」”',
    '"Done." “Ready?”',
])
async def test_committed_quotes_reach_plugin_unchanged_and_settle(receipt_owner, monkeypatch, text):
    from avibe_device.host import Host
    from avibe_device.server import Conversation

    h = receipt_owner
    original = await h.reserve()
    output = h.complete(original, text)
    emitted, synthesized, wire = [], [], []

    async def speech(_config, action, value, **_):
        assert action == "speech"
        synthesized.append(value)
        return {"audio": base64.b64encode(b"fixture waveform").decode()}

    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", speech)

    @asynccontextmanager
    async def transport(action, arguments, **options):
        events = []

        async def emit(event):
            events.append(event)
            emitted.append(event)

        response = await handle_device_voice(
            h.controller, new_request("device.voice", {"action": action, **arguments}),
            peer=h.peer, emit=emit,
        )
        if action == "chat_stream":
            yield "application/x-ndjson", Lines([*events, {"event": "result", "result": response}])
        else:
            yield "application/json", Lines([response])

    monkeypatch.setattr("vibe.internal_client.device_voice_stream", transport)
    conversation = object.__new__(Conversation)
    conversation.host = Host()
    conversation.conversation_id, conversation.request_id = h.conversation.id, str(uuid4())
    conversation.session_mode, conversation.epoch_receipts, conversation.idle_link = True, False, False
    conversation.speech_stream = False
    conversation._timing = lambda *_: None

    # Only audio encoding and firmware are doubles. The actual plugin collects,
    # validates, synthesizes, starts, plays and receipts the selected envelope.
    conversation.codec = SimpleNamespace(output_frames=lambda audio, **kwargs: [b"fixture frame"])

    async def send(kind, state, **kwargs):
        wire.append((kind, state))
        assert h.conversation.envelope.phase == "started"

    async def ack(kind, state, **kwargs):
        assert not h.pending_entries[original]["settled"]
        wire.append((kind, state))

    async def send_bytes(frame):
        wire.append(frame)

    conversation.send, conversation.ack = send, ack
    conversation.scope = SimpleNamespace(send_bytes=send_bytes)
    outcome = await conversation._session_answer_and_play(
        SimpleNamespace(started=False), time.monotonic() + 40, lambda _: None, {})
    expected = ['"Done."', '“Ready?”'] if text == '"Done." “Ready?”' else [text]
    assert outcome == "played"
    assert [event["text"] for event in emitted] == expected
    assert synthesized == expected
    assert wire == [("tts", "start"), ("playback", "started"),
                    *([b"fixture frame"] * len(expected)), ("tts", "stop"), ("playback", "drained")]
    assert h.pending_entries[original]["settled"] == {output["id"]: hashlib.sha256(text.encode()).hexdigest()}
    await h.answer()
    assert h.speech == []


@pytest.mark.parametrize(("texts", "accepted"), [
    (['She said "Done."'], True),
    (["结果是“已完成。”"], True),
    (["Done.  "], True),
    (["Unfinished”"], False),
    (["Done.'"], False),
    (["Done.)"], False),
    (['"' * 3], False),
    (["x" * 118 + '."'], True),
    (["x" * 119 + '."'], False),
    (["One.", "Two.", "Three."], False),
    ([None], False),
])
async def test_host_sentence_boundary_preserves_quotes_and_limits(monkeypatch, texts, accepted):
    from avibe_device.host import Host

    events = [{"event": "sentence", "at_ns": 1, "segment_id": f"s{i}", "text": text}
              for i, text in enumerate(texts, 1)]
    events.append({"event": "result", "result": result({"ok": True, "request_id": "request"})})

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield "application/x-ndjson", Lines(events)

    monkeypatch.setattr("vibe.internal_client.device_voice_stream", transport)
    emitted = []

    async def emit(event):
        emitted.append(event["text"])

    if accepted:
        await Host().call("chat_stream", _emit=emit)
        assert emitted == texts
    else:
        with pytest.raises(ValueError, match="host_voice_unavailable"):
            await Host().call("chat_stream", _emit=emit)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pairing Store")
@pytest.mark.parametrize("text", [
    '"Done." unfinished',
    '"One." “Two.” 「Three.」',
    '"' + "x" * 118 + '."',
    '"' + "x" * 58 + '." "' + "y" * 58 + '."',
])
async def test_quoted_output_keeps_whole_package_bounds(receipt_owner, text):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, text)
    await h.answer()
    assert h.speech == []
    assert not h.pending_entries[original]["settled"]


async def test_quoted_stream_retains_byte_budget(monkeypatch):
    from avibe_device.host import Host

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield "application/x-ndjson", Lines([
            {"event": "sentence", "at_ns": 1, "text": '"Done."', "padding": "x" * 32_000},
            {"event": "result", "result": result({"ok": True})},
        ])

    monkeypatch.setattr("vibe.internal_client.device_voice_stream", transport)
    emitted = []

    async def emit(event):
        emitted.append(event)

    with pytest.raises(ValueError, match="host_response_too_large"):
        await Host().call("chat_stream", _emit=emit)
    assert emitted == []
