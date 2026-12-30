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
    conversation.route_v2 = False
    conversation.epoch_receipts = False
    conversation.idle_link = False
    conversation.controls = server.DeviceControls("test-session", None)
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
    conversation.route_v2 = False
    conversation.epoch_receipts = False
    conversation.idle_link = False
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
    conversation.route_v2 = False
    conversation.epoch_receipts = False
    conversation.idle_link = False
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation.host = scope
    conversation.controls = server.DeviceControls("test-session", scope.send_json)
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
    conversation.route_v2 = False
    conversation.epoch_receipts = False
    conversation.idle_link = False
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation._timing = lambda *_: None

    async def call(action, **args):
        calls.append(action)
        if action == "chat_stream":
            await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": "s1", "text": "Finished."})
            return {"request_id": "request"}
        if action == "playback":
            assert args["phase"] == "started" and args["segment_ids"] == ["s1"]
            return {}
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
    assert calls == ["chat_stream", "speech"] + (["playback"] if allowed else [])
    if allowed or encoding_seconds:
        assert decoded == [b"fixture audio"]


@pytest.mark.parametrize("oversized", [False, True])
async def test_complete_envelope_is_encoded_and_sized_before_any_playback(monkeypatch, oversized):
    """Processing ends before playback's separate clock; the final sentence is indivisible."""
    from avibe_device import server

    now = [100.0]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0] + 1000))
    conversation = object.__new__(server.Conversation)
    conversation.route_v2 = False
    conversation.epoch_receipts = False
    conversation.idle_link = False
    conversation.conversation_id, conversation.request_id = "conversation", "request"
    conversation._timing = lambda *_: None
    encoded, played, receipts = [], [], []

    async def call(action, **args):
        if action == "chat_stream":
            for i, sentence in enumerate(["The test finished.", "Do not deploy."]):
                await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": f"s{i+1}", "text": sentence})
            return {"request_id": "request"}
        if action in {"playback", "playback_unavailable"}:
            receipts.append((action, args))
            return {}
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
        assert await work == "silent"
        assert played == []
        assert receipts == [("playback_unavailable", {
            "conversation_id": "conversation", "request_id": "request",
            "segment_ids": ["s1", "s2"], "reason": "audio_too_long",
        })]
    else:
        assert await work == "played"
        assert played == [b"The test finished.", b"Do not deploy."]
    assert encoded == [b"The test finished.", b"Do not deploy."]


@pytest.fixture
async def session_pipeline(monkeypatch):
    """Real Session player, Scope and wire ACK parser; codec and host are doubles."""
    from avibe_device import server
    from avibe_device.host import HostFailure

    h = SimpleNamespace(
        now=100.0, fault=None, feedback_error=None, marker_error=None, after_marker=None, after_encoding=None,
        auto_drain=True, calls=[], wire=[], audio=[], encoded=[], outcome=None,
        marker_entered=asyncio.Event(), marker_release=asyncio.Event(), stop_sent=asyncio.Event(),
        feedback_entered=asyncio.Event(), feedback_release=asyncio.Event(),
    )
    h.marker_release.set()
    h.feedback_release.set()
    monkeypatch.setattr(server, "time", SimpleNamespace(
        monotonic=lambda: h.now, time=lambda: h.now + 1000, monotonic_ns=lambda: int(h.now * 1e9),
    ))
    c = object.__new__(server.Conversation)
    c.route_v2 = False
    c.epoch_receipts = False
    c.idle_link = False
    h.conversation = c
    c.conversation_id, c.request_id, c.session_id = "conversation", "request", "session"
    c.session_mode, c.closed_by = True, None
    c.incoming = asyncio.Queue()
    c._timing = lambda *_: None

    def echo(frame):
        return {**frame, "type": "playback", "state": "started" if frame["state"] == "start" else "drained",
                "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80}

    h.echo = echo

    async def send_json(frame):
        h.wire.append(frame)
        if frame["type"] == "tts":
            if frame["state"] == "stop":
                h.stop_sent.set()
                if not h.auto_drain:
                    return
            c.incoming.put_nowait(echo(frame))
        else:
            c.incoming.put_nowait(frame)

    async def send_bytes(frame):
        h.audio.append(frame)

    async def call(action, **args):
        h.calls.append((action, args))
        if action == "transcribe":
            return {"text": "", "outcome": "not_heard"}
        if action == "chat_stream":
            if h.outcome == "silent":
                return {"outcome": "silent"}
            for index, text in enumerate(("The check finished.", "Do not deploy."), 1):
                await args["_emit"]({"event": "sentence", "at_ns": 0, "segment_id": f"s{index}", "text": text})
            return {"outcome": h.outcome} if h.outcome else {}
        if action == "speech":
            if args["text"] == "Do not deploy.":
                if h.fault in {"invalid_speech", "provider"}:
                    raise HostFailure("device_voice_unavailable",
                                      "invalid_speech" if h.fault == "invalid_speech" else "voice_upstream_unavailable")
                if h.fault == "timeout":
                    raise asyncio.TimeoutError
                if h.fault == "disconnect":
                    raise ConnectionError("test disconnect")
                if h.fault == "bad_audio":
                    return {"audio": "!"}
            return {"audio": base64.b64encode(args["text"].encode()).decode()}
        if action == "playback_unavailable":
            h.feedback_entered.set()
            await h.feedback_release.wait()
            if h.feedback_error:
                raise h.feedback_error
            return {}
        assert action == "playback"
        if args.get("phase") == "started":
            h.marker_entered.set()
            await h.marker_release.wait()
            if h.marker_error:
                raise h.marker_error
            if h.after_marker is not None:
                h.now = h.after_marker
        return {}

    def frames(audio, **kwargs):
        h.encoded.append(audio)
        if len(h.encoded) == 2:
            if h.fault in {"codec", "oversized_then_codec", "codec_invalid_speech"}:
                raise ValueError("invalid_speech" if h.fault == "codec_invalid_speech" else "invalid_audio")
            if h.after_encoding is not None:
                h.now = h.after_encoding
        if h.fault == "oversized_then_codec":
            return [audio] * (server.MAX_PLAYBACK_FRAMES + 1)
        return [audio] * (server.MAX_PLAYBACK_FRAMES if h.fault == "oversized" else 1)

    c.codec = SimpleNamespace(output_frames=frames, decoder=SimpleNamespace(reset_state=lambda: None))
    c.scope = c.host = server.ConnectionScope(
        SimpleNamespace(accepts=lambda *args, **kwargs: True), 1, "board", "test-only",
        SimpleNamespace(prepared=False, send_json=send_json, send_bytes=send_bytes), SimpleNamespace(call=call),
    )

    async def run():
        return await c._session_answer_and_play(SimpleNamespace(started=False), 140, lambda _: None, {})

    h.run = run
    try:
        yield h
    finally:
        h.marker_release.set()
        h.feedback_release.set()
        await c.scope.close()


@pytest.mark.parametrize(("fault", "reason"), [
    ("oversized", "audio_too_long"), ("invalid_speech", "invalid_speech"),
    ("codec", None), ("oversized_then_codec", None), ("codec_invalid_speech", None),
    ("provider", None), ("timeout", None), ("disconnect", None), ("bad_audio", None),
])
async def test_only_deterministic_unplayability_reports_the_whole_unstarted_envelope(session_pipeline, fault, reason):
    h = session_pipeline
    h.fault = fault
    if reason:
        assert await h.run() == "silent"
    else:
        with pytest.raises((ValueError, TimeoutError, ConnectionError)):
            await h.run()
    feedback = [(action, args) for action, args in h.calls if action == "playback_unavailable"]
    assert feedback == ([] if reason is None else [("playback_unavailable", {
        "conversation_id": "conversation", "request_id": "request",
        "segment_ids": ["s1", "s2"], "reason": reason,
    })])
    assert not h.wire and not h.audio
    assert not any(action == "playback" for action, _ in h.calls)


@pytest.mark.parametrize("action", ["playback_unavailable", "started"])
@pytest.mark.parametrize("failure", ["refused", "timeout", "cancel"])
async def test_failed_host_feedback_cannot_claim_retirement_or_start_wire(session_pipeline, action, failure):
    """Remaining budget uses a synthetic clock; expiry/cancellation and Scope join are real."""
    h = session_pipeline
    unavailable = action == "playback_unavailable"
    h.fault = "oversized" if unavailable else None
    entered = h.feedback_entered if unavailable else h.marker_entered
    release = h.feedback_release if unavailable else h.marker_release
    if failure == "refused":
        h.feedback_error = h.marker_error = ValueError("test refusal")
    else:
        release.clear()
        h.after_encoding = 139.95 if failure == "timeout" else None
    task = asyncio.create_task(h.run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if failure == "cancel":
            task.cancel()
        error = {"refused": ValueError, "timeout": asyncio.TimeoutError, "cancel": asyncio.CancelledError}[failure]
        with pytest.raises(error):
            await asyncio.wait_for(task, 1)
        assert not h.wire and not h.audio and not h.conversation.scope.tasks
        receipts = [kind for kind, _ in h.calls if kind in {"playback", "playback_unavailable"}]
        assert receipts == ["playback_unavailable" if unavailable else "playback"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("after_marker", [None, 140, 140.1])
async def test_no_wire_start_before_host_marker_ack_or_after_processing_deadline(session_pipeline, after_marker):
    h = session_pipeline
    h.marker_release.clear()
    h.after_marker = after_marker
    task = asyncio.create_task(h.run())
    try:
        await asyncio.wait_for(h.marker_entered.wait(), 1)
        assert len(h.encoded) == 2 and not h.wire and not h.audio
        assert not task.done()
        h.marker_release.set()
        if after_marker is None:
            assert await asyncio.wait_for(task, 1) == "played"
            receipts = [args for action, args in h.calls if action == "playback"]
            assert receipts == [
                {"conversation_id": "conversation", "request_id": "request",
                 "segment_ids": ["s1", "s2"], "phase": "started"},
                {"conversation_id": "conversation", "request_id": "request", "segment_ids": ["s1", "s2"],
                 "_admission_deadline": 1140.0},
            ]
        else:
            with pytest.raises(ValueError, match="^deadline$"):
                await asyncio.wait_for(task, 1)
            assert not h.wire and not h.audio
        assert not any(action == "playback_unavailable" for action, _ in h.calls)
    finally:
        h.marker_release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("session_mode", [False, True])
@pytest.mark.parametrize("short", [False, True])
async def test_transcribe_short_clip_is_session_only_and_session_errors_are_not_locally_recovered(
    monkeypatch, session_mode, short,
):
    from avibe_device import server
    from avibe_device.host import HostFailure

    calls = []
    c = object.__new__(server.Conversation)
    c.route_v2 = False
    c.epoch_receipts = False
    c.idle_link = False
    c.conversation_id, c.request_id, c.session_mode = "conversation", "request", session_mode
    c.controls = server.DeviceControls("test-session", None)

    async def call(action, **args):
        calls.append((action, args))
        raise HostFailure("device_voice_unavailable", "voice_upstream_unavailable")

    c.host = SimpleNamespace(call=call)
    utterance = SimpleNamespace(voiced_frames=1 if short else server.SHORT_CLIP_FRAMES, wav=lambda: b"test audio")
    work = c._transcribe(utterance, server.time.monotonic() + 1)
    if short and not session_mode:
        assert await work == ("", "not_heard")
    else:
        with pytest.raises(HostFailure):
            await work
    assert calls == [("transcribe", {
        "conversation_id": "conversation", "request_id": "request",
        "audio": base64.b64encode(b"test audio").decode(),
        **({"short_clip": short} if session_mode else {}),
    })]


@pytest.mark.parametrize("receipt", ["drained", "invalid", "lost"])
async def test_not_heard_listens_again_only_after_the_matching_drained_receipt(session_pipeline, monkeypatch, receipt):
    from avibe_device import server

    h, c = session_pipeline, session_pipeline.conversation
    h.outcome, h.auto_drain = "not_heard", False
    c.room, c.threshold, c.phase, c.settling = None, 600, "open", 0
    logs, captures = [], []
    c.diagnostics = lambda action, **fields: logs.append(fields)
    monkeypatch.setattr(server, "Utterance", lambda *args: SimpleNamespace(
        started=False, quiet=[], voiced_frames=1, wav=lambda: b"test audio", stats=lambda: {},
    ))

    async def capture(utterance):
        captures.append(True)
        utterance.started = len(captures) == 1
        if len(captures) > 1:
            h.outcome = "silent"
        return "test_capture"

    c._capture = capture
    task = asyncio.create_task(c._turns())
    try:
        await asyncio.wait_for(h.stop_sent.wait(), 1)
        assert len(captures) == 1 and not task.done()
        assert not any(action == "playback" and "phase" not in args for action, args in h.calls)
        if receipt == "lost":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            drained = h.echo(h.wire[-1])
            if receipt == "invalid":
                drained["tail_guard_ms"] = 0
            c.incoming.put_nowait(drained)
            if receipt == "invalid":
                with pytest.raises(ValueError, match="invalid_drain_evidence"):
                    await asyncio.wait_for(task, 1)
            else:
                await asyncio.wait_for(task, 1)
        assert len(captures) == (2 if receipt == "drained" else 1)
        if receipt == "drained":
            assert [row["outcome"] for row in logs] == ["not_heard", "no_speech"]
        assert [action for action, _ in h.calls].count("transcribe") == 1
        assert not any(action == "playback_unavailable" for action, _ in h.calls)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_route_ipc_yields_to_stt_by_the_original_admission_fence():
    """The board has less than the standard realtime window left before second 24."""
    import time

    from avibe_device import server

    entered, joined = asyncio.Event(), asyncio.Event()
    deadlines = []

    async def stalled_route(action, **kwargs):
        assert action == "route_turn"
        deadlines.append(kwargs["_admission_deadline"])
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            joined.set()

    conversation = object.__new__(server.Conversation)
    conversation.host = SimpleNamespace(call=stalled_route)
    conversation.conversation_id = "conversation"
    conversation.request_id = "request"
    utterance = SimpleNamespace(wav=lambda: b"saved audio")
    log = {}
    now, wall = time.monotonic(), time.time()
    async with asyncio.timeout(2):
        result = await conversation._try_route(utterance, now + 16.25, lambda phase: None, log)
    assert result is None and entered.is_set() and joined.is_set()
    assert wall < deadlines[0] <= wall + .35
    assert log == {"realtime_failure": "timeout", "realtime_fallback": 1}
