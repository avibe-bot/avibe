"""The negotiated slow path reserves synthesis time and owns one drained envelope.

Legacy sentence pipeline tests cover paced wire playback, but not the new STT /
Session budget split. A slow transcript must never use the reserved TTS budget
for a late admission or fall back to a second model route.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("stt_seconds,answer_seconds,expected", [
    (0, 0, "played"), (23.9, 4, "played"), (24, 0, "expired"), (24.1, 0, "expired"),
])
async def test_capture_budget_has_one_admission_deadline(monkeypatch, stt_seconds, answer_seconds, expected):
    from avibe_device import server

    now = [100.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0] + 1000))
    calls, plays = [], []
    conversation = object.__new__(server.Conversation)
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation._timing = lambda *_: None
    async def transcribe(utterance, deadline):
        assert deadline == 124
        now[0] += stt_seconds
        return "Question", "played"
    conversation._transcribe = transcribe
    async def call(action, **args):
        calls.append(action)
        if action == "chat_stream":
            assert args["_admission_deadline"] == pytest.approx(1124)
            now[0] += answer_seconds
            await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": "s1", "text": "Done."})
            return {"request_id": "request"}
        assert action == "speech"
        assert now[0] <= 128
        return {"audio": base64.b64encode(b"test audio").decode()}
    async def play(queue, deadline, enter, log):
        assert deadline == 140
        segment = queue.get_nowait()
        assert await segment.audio == b"test audio"
        assert queue.get_nowait() is None
        plays.append(segment.id)
    conversation.host = SimpleNamespace(call=call)
    conversation._play_complete = play
    work = conversation._session_answer_and_play(SimpleNamespace(started=True), 140, lambda _: None, {})
    if expected == "expired":
        with pytest.raises(asyncio.TimeoutError):
            await work
        assert calls == [] and plays == []
    else:
        assert await work == "played"
        assert calls == ["chat_stream", "speech"] and plays == ["s1"]


async def test_silent_recovery_has_no_audio_or_transcription(monkeypatch):
    from avibe_device import server

    calls = []
    conversation = object.__new__(server.Conversation)
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    async def call(action, **args):
        calls.append(action)
        assert action == "chat_stream" and args["text"] == ""
        return {"request_id": "request", "outcome": "silent"}
    conversation.host = SimpleNamespace(call=call)
    assert await conversation._session_answer_and_play(SimpleNamespace(started=False),
        server.time.monotonic() + 40, lambda _: None, {}) == "silent"
    assert calls == ["chat_stream"]


@pytest.mark.parametrize(("stage", "ending"), [
    ("transcribe", "cancel"), ("chat_stream", "cancel"), ("speech", "cancel"),
    ("chat_stream", "timeout"), ("speech", "timeout"),
])
async def test_session_exit_joins_the_actual_host_stream_and_scope_task(monkeypatch, stage, ending):
    """Real asyncio cancellation through Scope -> Host; the IPC byte stream is a double.

    Only the server's clock is synthetic. asyncio.wait_for/timeout and cleanup
    waits run on the real event loop; no elapsed wall-time assertion is needed.
    """
    from avibe_device import server
    from avibe_device.host import Host
    from core.control_requests import result

    now = [127.95 if (stage, ending) == ("chat_stream", "timeout") else 100.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0] + 1000))
    entered, cleaning, release_cleanup, cleaned = (asyncio.Event() for _ in range(4))
    calls, exited, played = [], [], []
    never = asyncio.Event()

    class Content:
        def __init__(self, action):
            self.action = action

        async def lines(self):
            yield json.dumps({"event": "sentence", "at_ns": 0, "segment_id": "s1",
                              "text": "Finished."}).encode()
            if self.action == stage:
                entered.set()
                await never.wait()
            if (stage, ending) == ("speech", "timeout"):
                # The actual TTS timeout gets 50 ms of the remaining +40 budget.
                now[0] = 139.95
            yield json.dumps({"event": "result", "result": result({"ok": True, "request_id": "request"})}).encode()

        def __aiter__(self):
            return self.lines()

        async def iter_chunked(self, size):
            assert self.action == stage
            entered.set()
            await never.wait()
            yield b""  # Keep the same async-iterator contract as aiohttp content.

    @asynccontextmanager
    async def stream(action, arguments, **options):
        calls.append(action)
        try:
            yield ("application/x-ndjson" if action == "chat_stream" else "application/json"), Content(action)
        finally:
            if action == stage:
                cleaning.set()
                await release_cleanup.wait()
                cleaned.set()
            exited.append(action)

    monkeypatch.setattr("vibe.internal_client.device_voice_stream", stream)
    scope = server.ConnectionScope(
        SimpleNamespace(accepts=lambda *args, **kwargs: True), 1, "board", "test-only",
        SimpleNamespace(prepared=False), Host(),
    )
    conversation = object.__new__(server.Conversation)
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation.host = scope
    conversation._timing = lambda *_: None

    async def play(*args):
        played.append(True)

    conversation._play = play
    utterance = SimpleNamespace(started=stage == "transcribe", voiced_frames=100, wav=lambda: b"fixture audio")
    task = asyncio.create_task(conversation._session_answer_and_play(utterance, 140, lambda _: None, {}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        owned_tasks = tuple(scope.tasks)
        assert len(owned_tasks) == 1
        if ending == "cancel":
            task.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not task.done() and not cleaned.is_set()
        assert all(not child.done() for child in owned_tasks)
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError if ending == "cancel" else asyncio.TimeoutError):
            await asyncio.wait_for(task, 2)
        assert cleaned.is_set() and all(child.done() for child in owned_tasks)
        assert not scope.tasks and played == []
        expected = ["chat_stream", "speech"] if stage == "speech" else [stage]
        assert calls == expected and exited == expected
    finally:
        release_cleanup.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await scope.close()


@pytest.mark.parametrize(("finish_at", "encoding_seconds", "allowed"), [
    (139.9, 0, True), (140, 0, False), (140.1, 0, False), (139.9, .1, False),
])
async def test_tts_and_encoding_must_finish_before_playback_deadline(
    monkeypatch, finish_at, encoding_seconds, allowed,
):
    """Synthetic clock boundary test; real queue and complete-envelope gate."""
    from avibe_device import server

    now = [100.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0] + 1000))
    calls, decoded, played = [], [], []
    conversation = object.__new__(server.Conversation)
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation._timing = lambda *_: None

    async def call(action, **args):
        calls.append(action)
        if action == "chat_stream":
            await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": "s1", "text": "Finished."})
            return {"request_id": "request"}
        assert action == "speech"
        now[0] = finish_at
        return {"audio": base64.b64encode(b"fixture audio").decode()}

    def frames(audio, **kwargs):
        decoded.append(audio)
        now[0] += encoding_seconds
        return [b"fixture frame"]

    async def play(frames, log, segments):
        played.extend([frame async for frame in frames])
        assert segments == ["s1"]

    conversation.host = SimpleNamespace(call=call)
    conversation.codec = SimpleNamespace(output_frames=frames)
    conversation._play = play
    work = conversation._session_answer_and_play(SimpleNamespace(started=False), 140, lambda _: None, {})
    if allowed:
        assert await work == "played"
        assert played == [b"fixture frame"]
    else:
        with pytest.raises(ValueError, match="^deadline$"):
            await work
        assert played == []
    assert calls == ["chat_stream", "speech"]
    if allowed or encoding_seconds:
        assert decoded == [b"fixture audio"]


@pytest.mark.parametrize("oversized", [False, True])
async def test_complete_envelope_is_encoded_and_sized_before_any_playback(monkeypatch, oversized):
    """Processing ends before playback's separate clock; the final sentence is indivisible."""
    from avibe_device import server

    now = [100.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0] + 1000))
    conversation = object.__new__(server.Conversation)
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation._timing = lambda *_: None
    encoded, played = [], []

    async def call(action, **args):
        if action == "chat_stream":
            for i, sentence in enumerate(["The test finished.", "Do not deploy."]):
                await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": f"s{i+1}", "text": sentence})
            return {"request_id": "request"}
        now[0] = 139
        return {"audio": base64.b64encode(args["text"].encode()).decode()}

    def frames(audio, **kwargs):
        encoded.append(audio)
        return [audio] * (server.MAX_PLAYBACK_FRAMES if oversized else 1)

    async def play(stream, log, segments):
        async for frame in stream:
            played.append(frame)
            now[0] = 145  # Valid playback can continue beyond the processing deadline.
        assert segments == ["s1", "s2"]

    conversation.host = SimpleNamespace(call=call)
    conversation.codec = SimpleNamespace(output_frames=frames)
    conversation._play = play
    work = conversation._session_answer_and_play(SimpleNamespace(started=False), 140, lambda _: None, {})
    if oversized:
        with pytest.raises(ValueError, match="invalid_audio"):
            await work
        assert played == []
    else:
        assert await work == "played"
        assert played == [b"The test finished.", b"Do not deploy."]
    assert encoded == [b"The test finished.", b"Do not deploy."]
