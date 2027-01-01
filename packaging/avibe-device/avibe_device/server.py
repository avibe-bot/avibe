"""One connection, explicit half-duplex gates, no background speech replay."""
from __future__ import annotations

import asyncio
import base64
import contextlib
from dataclasses import dataclass
import json
import re
import sys
import time
from uuid import uuid4

from aiohttp import WSMsgType, web

try:
    import core.async_timeouts as async_timeouts
except ModuleNotFoundError as exc:
    # The standalone plugin also runs beside older hosts without this module.
    if exc.name != "core.async_timeouts":
        raise
    if sys.version_info >= (3, 11):
        async_timeouts = asyncio
    else:
        import async_timeout as async_timeouts

from .attempt import confirm
from .codec import FRAME_MS, MAX_FRAMES, NO_SPEECH_FRAMES, SHORT_CLIP_FRAMES, Codec, Utterance
from .controls import DeviceControls
from .farewell import is_farewell
from .host import OPEN_SECONDS, REASONS, SPEECH_MAX_SAMPLES, VOICE_SERVICE_REASONS, Host, HostFailure, failure_detail
from .pairing import Pairing

WAKE_IDS = {"xiaowai-xiaowai", "hi-xiaowai", "xiaowai-tongxue"}
# Only an explicit wake event starts a conversation. A connection that sends none within
# TRIGGER_SECONDS is closed without recording (an explicit tap event is a later protocol change).
TRIGGER_SECONDS = 5
# Wall-clock backstops a little past the frame limits, in case frames stop arriving.
NO_SPEECH_SECONDS = NO_SPEECH_FRAMES * FRAME_MS / 1000 + 0.5
MAX_SPEECH_SECONDS = MAX_FRAMES * FRAME_MS / 1000 + 0.5
# Nested limits. The board waits 60 s for a reply after listening and 45 s for playback to drain.
PROCESS_SECONDS = 40  # STT + answer + TTS + encoding, from the listen/stop echo; past it, no playback.
ACK_SECONDS = 5  # Each control echo.
NOTIFY_BUSY_BACKOFF = 1  # One repeat of a refused offer, with wake still live.
PLAYBACK_SECONDS = 40  # tts/start to playback/drained, both echoes included.
MAX_PLAYBACK_FRAMES = int((PLAYBACK_SECONDS - 2 * ACK_SECONDS) * 1000 // FRAME_MS)  # 30 s of speech.
SPEECH_PREBUFFER_FRAMES = 600 // FRAME_MS  # Cover the 591 ms preview gap.
SPEECH_UNDERRUN_SECONDS = 0.6
# Fixed vocabularies for diagnostics: nothing else is ever written.
PHASES = ("hello", "trigger", "open", "start", "capture", "stop", "realtime", "stt", "answer", "tts", "playback", "settle", "notify", "conversation_end")
OUTCOMES = ("ok", "no_trigger", "no_speech", "silent", "not_heard", "farewell", "timeout", "deadline", "failed", "rejected",
            "disconnected", "aborted", "ended", "cancelled", "interrupted")
CODES = {"voice_capability_required", "invalid_wake", "control_mismatch", "invalid_drain_evidence",
         "unexpected_hello", "unexpected_detect", "unexpected_control", "unexpected_audio", "invalid_control",
         "queue_full", "device_disconnected", "device_aborted", "device_scope_ended", "request_mismatch",
         "host_voice_unavailable", "host_response_too_large", "unix_host_required", "device_voice_unavailable",
         "deadline_expired", "invalid_device_request", "local_device_only", "invalid_scope_operation",
         "device_target_missing", "device_target_disabled", "device_target_not_bot", "device_target_backend",
         "device_target_model", "device_target_invalid", "invalid_audio", "truncated_cloud_wav", "deadline"}
AUDIO_PHASES = {"start", "capture", "stop"}  # Audio may arrive around the listen echoes.
CONTROL_PHASES = {"hello", "trigger", "start", "stop", "playback", "notify", "conversation_end"}  # Where an echo or event is due.
AUDIO = {"format": "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60}


@dataclass
class AudioSegment:
    audio: asyncio.Future
    id: str | None = None
    started: bool = False
    discarded: bool = False


class ScopeEnded(RuntimeError):
    """A device connection no longer owns permission to initiate work."""


class _PlaybackUnavailable(ValueError):
    """A complete, unstarted envelope is deterministically unplayable."""


class ConnectionScope:
    """One connection owns its guarded effects, tasks and host cleanup."""

    def __init__(self, pairing, generation, device_id, authorization, ws, host, *, owner_lock=None):
        self.pairing = pairing
        self.generation = generation
        self.device_id = device_id
        self.authorization = authorization
        self.open_attempted = False
        self.ws, self.host = ws, host
        self.tasks = set()
        self.ended = False
        self.conversation_id = None
        self.cleanup_task = None
        self.owner_lock = owner_lock or asyncio.Lock()
        self.activate = None
        self.acquired = False
        self.idle_owner = False
        self.open_epoch = None
        self.open_until = None

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)

        def settled(done):
            if not done.cancelled():
                done.exception()  # Also consume failures that race scope shutdown.
            self.tasks.discard(done)

        task.add_done_callback(settled)
        return task

    async def _effect(self, factory):
        async def invoke():
            if self.ended or not await asyncio.to_thread(self.pairing.accepts,
                self.device_id, self.authorization, generation=self.generation
            ) or self.ended:
                raise ScopeEnded("device_scope_ended")
            return await factory()
        return await self.spawn(invoke())

    async def call(self, action, **arguments):
        if action not in {"status", "open", "transcribe", "speech", "speech_stream", "playback", "playback_unavailable", "chat_stream", "device_control", "idle_connected", "idle_begin", "idle_end", "idle_wait", "idle_status", "idle_validate", "idle_retry", "idle_release"}:
            raise ValueError("invalid_scope_operation")

        async def invoke():
            if self.activate is not None and not self.acquired and action not in {"status", "open"}:
                raise ScopeEnded("device_scope_ended")
            if action == "open":
                self.open_attempted = True
            result = await self.host.call(action, **arguments)
            if action == "open":
                # Own cleanup before returning through any cancellable await.
                self.conversation_id = result["conversation_id"]
            return result
        return await self._effect(invoke)

    async def answer(self, conversation_id, request_id, text, *, emit=None):
        return await self._effect(lambda: self.host.answer(conversation_id, request_id, text, emit=emit))

    async def voice_turn(self, conversation_id, request_id, audio, *, emit):
        return await self._effect(lambda: self.host.voice_turn(conversation_id, request_id, audio, emit=emit))

    async def prepare(self, request):
        return await self._effect(lambda: self.ws.prepare(request))

    async def send_json(self, value, *, deadline=None, authorize=None):
        async def write():
            if self.activate is not None and not self.acquired and value.get("type") != "hello":
                raise ScopeEnded("device_scope_ended")
            # The final offer validation runs under the same listener lock as
            # takeover and immediately before the corresponding wire control.
            if authorize is not None and not await authorize():
                return False
            if self.ended:
                raise ScopeEnded("device_scope_ended")
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise asyncio.TimeoutError
            await self.ws.send_json(value)
            return True
        async with self.owner_lock:
            return await self._effect(write)

    async def send_bytes(self, value, *, authorize=None):
        if self.activate is not None and not self.acquired:
            raise ScopeEnded("device_scope_ended")

        async def write():
            if authorize is not None and not await authorize():
                return False
            if self.ended:
                raise ScopeEnded("device_scope_ended")
            await self.ws.send_bytes(value)
            return True

        async with self.owner_lock:
            return await self._effect(write)

    async def watch(self):
        while True:
            if self.ended or not await asyncio.to_thread(self.pairing.active, self.generation):
                raise ScopeEnded("device_scope_ended")
            await asyncio.sleep(0.25)

    async def close(self):
        if self.cleanup_task is None:
            self.ended = True
            self.cleanup_task = asyncio.create_task(self._close())
        await asyncio.shield(self.cleanup_task)

    async def _close(self):
        self.ended = True
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.conversation_id is not None:
            conversation_id, self.conversation_id = self.conversation_id, None
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.host.call("close", conversation_id=conversation_id), 2)
        elif self.open_attempted:
            with contextlib.suppress(Exception):
                if self.open_epoch is not None:
                    await asyncio.wait_for(self.host.call("close_epoch", device_id=self.device_id,
                                                          epoch=self.open_epoch, generation=self.generation,
                                                          counter=self.pairing.admitted["counter"],
                                                          open_until=self.open_until), 2)
                else:
                    await asyncio.wait_for(self.host.call("close_device", device_id=self.device_id), 2)
        if self.ws.prepared:
            await self.ws.close()


def _code(error: BaseException) -> str:
    """A fixed failure code: known codes as is, everything else collapses to its class of failure."""
    if isinstance(error, asyncio.TimeoutError):
        return "timeout"
    text = str(error) if isinstance(error, ValueError) else ""
    return text if text in CODES else "other"


class Conversation:
    """One device connection: explicit wake, then turns of listen -> STT -> answer -> TTS -> playback.

    The receiver rejects any control or audio the current phase does not expect, at once, by ending
    the connection; the connection's scope is the only end path (cancel tasks, close host work, close
    the socket). Diagnostics are fixed enums and numbers only."""

    def __init__(self, ws, scope, *, inactivity: float = 20, threshold: int | None = 600, settling: float = 0.2,
                 device_id: str = "", trigger_timeout: float | None = None, diagnostics=None,
                 room: list[int] | None = None):
        self.ws = ws
        self.host = scope
        self.scope = scope
        self.inactivity = inactivity
        self.trigger_timeout = inactivity if trigger_timeout is None else trigger_timeout
        self.threshold = threshold
        self.settling = settling
        self.device_id = device_id
        self.diagnostics = diagnostics or (lambda action, **fields: None)
        # The listener's last non-speech frame levels (numbers only, memory only): the same device in
        # the same room, so a new connection starts calibrated instead of from FLOOR_INIT.
        self.room = room
        self.conversation_id = None
        self.session_mode = False
        self.idle_link = False
        self.epoch_receipts = False
        self.speech_stream = False
        self.badge_count = None
        self.badge_ack = None
        self.badge_expected = None
        self.end_ack_seen = False
        self.notify_playing = False
        self.notify_drain_seen = False
        self.playback_gate = None
        self.badge_refresh = False
        self.session_id = str(uuid4())
        self.controls = DeviceControls(self.session_id, scope.send_json)
        self.request_id = ""
        self.playback_id = ""
        self.codec = Codec()
        self.incoming: asyncio.Queue = asyncio.Queue(maxsize=12)
        self.phase = "hello"
        self.hello_seen = False
        self.closed_by = None  # Fixed code when the receiver ended the connection.
        self.turns = 0

    def _reject(self, code: str):
        self.scope.ended = True
        self.closed_by = code
        raise ValueError(code)

    async def receive(self):
        async for message in self.ws:
            if message.type == WSMsgType.TEXT:
                try:
                    payload = json.loads(message.data)
                except ValueError:
                    self._reject("invalid_control")
                if not isinstance(payload, dict):
                    self._reject("invalid_control")
                kind = payload.get("type")
                if kind == "mcp" and self.controls.enabled:
                    self.controls.receive(payload)
                    continue
                if self.idle_link and kind == "badge":
                    if (payload.get("session_id", self.session_id) != self.session_id
                            or type(payload.get("count")) is not int
                            or self.badge_ack is None or self.badge_ack.done()
                            or (payload.get("state"), payload["count"]) != self.badge_expected):
                        self._reject("invalid_control")
                    self.badge_ack.set_result(None)
                    continue
                if kind == "abort":
                    self._reject("device_aborted")
                if kind == "hello":
                    if self.hello_seen:
                        self._reject("unexpected_hello")
                    self.hello_seen = True
                elif kind == "listen" and payload.get("state") == "detect":
                    if not (self.phase == "trigger" or self.idle_link and (
                            self.phase == "notify" or self.phase == "conversation_end" and self.end_ack_seen
                            or self.phase == "playback" and self.notify_playing and self.notify_drain_seen)):
                        self._reject("unexpected_detect")
                elif self.phase not in CONTROL_PHASES:
                    self._reject("unexpected_control")
                if self.idle_link and kind == "playback":
                    expected = {"start": "started", "stop": "drained"}.get(self.playback_gate)
                    if expected is None or payload.get("state") != expected:
                        self._reject("control_mismatch")
                    self.playback_gate = None  # One acknowledgment per emitted control.
                if self.phase == "conversation_end" and payload == {"type": "conversation", "state": "end", "session_id": self.session_id}:
                    self.end_ack_seen = True
                if (self.phase == "playback" and self.notify_playing and kind == "playback"
                        and payload.get("state") == "drained" and payload.get("session_id") == self.session_id
                        and payload.get("request_id") == self.request_id and payload.get("playback_id") == self.playback_id
                        and payload.get("boundary") == "queues_empty_after_output_write"
                        and type(payload.get("tail_guard_ms")) is int and payload["tail_guard_ms"] >= 80):
                    self.notify_drain_seen = True
            elif message.type == WSMsgType.BINARY:
                if self.phase not in AUDIO_PHASES:
                    self._reject("unexpected_audio")
                payload = message.data
            else:
                break
            try:
                # Overflow terminates the connection; dropping control could reopen a stale gate.
                self.incoming.put_nowait(payload)
            except asyncio.QueueFull:
                self._reject("queue_full")
        self._reject("device_disconnected")

    async def event(self, timeout: float):
        return await asyncio.wait_for(self.incoming.get(), timeout)

    async def send(self, kind: str, state: str, *, playback=False, deadline=None):
        await self.scope.send_json({"type": kind, "state": state, "session_id": self.session_id,
                                 "request_id": self.request_id,
                                 **({"playback_id": self.playback_id} if playback else {})},
                                 **({"deadline": deadline} if deadline is not None else {}))

    async def ack(self, kind: str, state: str, *, playback=False, discard_audio=False):
        deadline = time.monotonic() + ACK_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            event = await self.event(remaining)
            if isinstance(event, bytes) and discard_audio:
                continue
            expected = {"type": kind, "state": state, "session_id": self.session_id,
                        "request_id": self.request_id,
                        **({"playback_id": self.playback_id} if playback else {})}
            if not isinstance(event, dict) or any(event.get(k) != v for k, v in expected.items()):
                raise ValueError("control_mismatch")
            if state == "drained" and (
                event.get("boundary") != "queues_empty_after_output_write"
                or type(event.get("tail_guard_ms")) is not int or event["tail_guard_ms"] < 80
            ):
                raise ValueError("invalid_drain_evidence")
            return

    def _outcome(self, error: BaseException | None) -> tuple[str, str | None]:
        if error is None:
            return "ok", None
        if self.closed_by is not None:  # The receiver ended the connection; this task was cancelled.
            outcome = {"device_disconnected": "disconnected", "device_aborted": "aborted"}.get(self.closed_by, "rejected")
            return outcome, self.closed_by
        if isinstance(error, asyncio.CancelledError):
            return "cancelled", None
        if isinstance(error, asyncio.TimeoutError):
            return "timeout", "timeout"
        if isinstance(error, ScopeEnded):
            return "ended", "device_scope_ended"
        return "failed", _code(error)

    async def run(self):
        started = time.monotonic()
        error = None
        trigger = None
        try:
            trigger = await self._start()
            if self.idle_link:
                await self._idle_loop()
            elif trigger is not None:
                await self._turns()
        except BaseException as caught:
            error = caught
            raise
        finally:
            outcome, code = self._outcome(error)
            if trigger is None and error is None:
                outcome = "no_trigger"
            self.diagnostics("conversation_end", phase=self.phase, outcome=outcome, code=code, turns=self.turns,
                             trigger=trigger, duration_ms=int((time.monotonic() - started) * 1000))

    async def _start(self) -> str | None:
        hello = await self.event(10)
        if (
            not isinstance(hello, dict) or hello.get("type") != "hello" or hello.get("version") != 2
            or hello.get("audio_params") != AUDIO
            or not isinstance(hello.get("features"), dict)
            or type(hello["features"].get("avibe_voice")) is not int
            or hello["features"]["avibe_voice"] != 1
        ):
            raise ValueError("voice_capability_required")
        # Authentication precedes this method. A malformed hello never acquires
        # the Store's connection epoch or displaces an existing owner.
        binding = self.scope.pairing.read()
        modern = "binding_id" in binding and self.scope.activate is not None
        status = None
        if modern and type(hello["features"].get("avibe_voice_idle")) is int and hello["features"]["avibe_voice_idle"] == 1:
            async with async_timeouts.timeout(OPEN_SECONDS):
                status = await self.host.call("status")
            self.idle_link = status.get("execution_policy") == "device_voice_session_v1" and status.get("idle_link") is True
        if self.idle_link:
            await self._open_host(binding, hello, status)
        self.phase = "trigger"
        await self.scope.send_json({"type": "hello", "version": 2, "transport": "websocket",
                                 "session_id": self.session_id, "audio_params": AUDIO,
                                 "avibe_voice": {"version": 1, "route_revision": 4,
                                                 **({"idle": 1} if self.idle_link else {})}})
        if self.idle_link:
            await self.host.call("idle_connected", conversation_id=self.conversation_id)
            return "idle"
        try:
            wake = await self.event(self.trigger_timeout)
        except asyncio.TimeoutError:
            return None
        self._wake(wake)
        await self._open_host(binding, hello, status)
        return "wake"

    def _validate_wake(self, wake):
        if (not isinstance(wake, dict) or wake.get("type") != "listen" or wake.get("state") != "detect"
                or type(wake.get("protocol_version")) is not int or wake["protocol_version"] != 1
                or type(wake.get("route_revision")) is not int or wake["route_revision"] != 4
                or wake.get("wakeword_id") not in WAKE_IDS or wake.get("session_id") != self.session_id):
            raise ValueError("invalid_wake")

    def _wake(self, wake):
        self._validate_wake(wake)
        self.diagnostics("conversation", trigger="wake")

    async def _open_host(self, binding, hello, status):
        self.phase = "open"
        open_until = time.monotonic() + OPEN_SECONDS
        async with async_timeouts.timeout(OPEN_SECONDS):
            if "binding_id" in binding:
                status = status or await self.host.call("status")
                policy = status.get("execution_policy")
            else:
                policy = "device_voice_chat_v2"
            if policy == "device_voice_session_v1":
                self.epoch_receipts = status.get("idle_link") is True and self.scope.activate is not None
                if self.epoch_receipts:
                    self.scope.open_epoch = self.session_id
                    self.scope.open_until = open_until
                    async def acquire():
                        return await self.host.call("open", device_id=self.device_id,
                            binding_id=binding["binding_id"], generation=binding["generation"],
                            epoch=self.session_id, counter=self.scope.pairing.admitted["counter"], idle=self.idle_link,
                            open_until=self.scope.open_until,
                            _admission_deadline=time.time() + max(0, self.scope.open_until - time.monotonic()))
                    opened = await self.scope.activate(self.session_id, acquire, idle=self.idle_link)
                else:
                    if self.scope.activate is not None:
                        await self.scope.activate(self.session_id, idle=False)
                    opened = await self.host.call("open", device_id=self.device_id,
                        binding_id=binding.get("binding_id"), generation=binding.get("generation"))
                if opened.get("execution_policy") != policy:
                    raise ValueError("host_voice_unavailable")
            elif policy == "device_voice_chat_v2":
                if self.scope.activate is not None:
                    await self.scope.activate(self.session_id, idle=False)
                opened = await self.host.call("open", device_id=self.device_id, bot=binding.get("bot", "main"))
            else:
                raise ValueError("host_voice_unavailable")
            self.session_mode = policy == "device_voice_session_v1"
        self.conversation_id = opened["conversation_id"]
        self.speech_stream = self.epoch_receipts and opened.get("speech_stream") is True
        if opened.get("device_control") is True:
            self.controls.negotiate(hello["features"])

    async def _keepalive(self):
        try:
            while True:
                await asyncio.sleep(25)
                await self.scope.send_json({"type": "link", "state": "alive", "session_id": self.session_id})
        except Exception:
            self.scope.ended = True
            raise

    async def _wake_or(self, operation):
        """Race read-only waiting or audio preparation against a device wake."""
        task = asyncio.create_task(operation)
        event = asyncio.create_task(self.incoming.get())
        try:
            await asyncio.wait({task, event}, return_when=asyncio.FIRST_COMPLETED)
            if event.done():
                return event.result(), None
            return None, task.result()
        finally:
            for pending in (task, event):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, event, return_exceptions=True)

    def _queued(self):
        return self.incoming.get_nowait() if not self.incoming.empty() else None

    async def _idle_loop(self):
        keepalive = self.scope.spawn(self._keepalive())
        wake = None
        try:
            while True:
                self.phase = "trigger"
                if wake is None:
                    wake = self._queued()
                if wake is None:
                    wake, waited = await self._wake_or(self.host.call("idle_wait", conversation_id=self.conversation_id))
                    if wake is None and waited.get("refresh") is True:
                        wake = await self._idle_tick()
                if wake is None:
                    continue
                self._wake(wake)
                wake = None
                await self.host.call("idle_begin", conversation_id=self.conversation_id)
                if not await self._turns():
                    return  # The request limit closes the link.
                self.phase = "conversation_end"
                self.end_ack_seen = False
                end = {"type": "conversation", "state": "end", "session_id": self.session_id}
                await self.scope.send_json(end)
                if await self.event(3) != end:
                    raise ValueError("control_mismatch")
                await self.host.call("idle_end", conversation_id=self.conversation_id)
        finally:
            keepalive.cancel()
            await asyncio.gather(keepalive, return_exceptions=True)

    async def _badge(self, count):
        if self.badge_count == count:
            return
        self.badge_expected = ("shown" if count else "cleared", count)
        self.badge_ack = asyncio.get_running_loop().create_future()
        try:
            await self.scope.send_json({"type": "badge", "state": "set" if count else "clear",
                                       "session_id": self.session_id, **({"count": count} if count else {})})
            await asyncio.wait_for(self.badge_ack, ACK_SECONDS)
            self.badge_count = count
        finally:
            self.badge_ack = None
            self.badge_expected = None

    @staticmethod
    def _is_detect(message):
        return isinstance(message, dict) and message.get("type") == "listen" and message.get("state") == "detect"

    def _defer_notify_wake(self, wake, message):
        if wake is not None:
            raise ValueError("control_mismatch")
        self._validate_wake(message)
        return message

    async def _notify_terminal(self, control, states, timeout, wake=None):
        async with async_timeouts.timeout(timeout):
            while True:
                response = await self.incoming.get()
                if self._is_detect(response):
                    wake = self._defer_notify_wake(wake, response)
                    continue
                if any(response == {**control, "state": state} for state in states):
                    return wake
                raise ValueError("control_mismatch")

    async def _idle_tick(self):
        cid = self.conversation_id
        snapshot = await self.host.call("idle_status", conversation_id=cid, allow_offer=True)
        count = snapshot.get("count")
        if type(count) is not int or not 0 <= count <= 128:
            raise ValueError("invalid_control")
        offer = snapshot.get("offer")
        if offer is None:
            if (wake := self._queued()) is not None:
                return wake
            await self._badge(count)
            return self._queued()
        rid = offer["notify_id"]
        self.request_id = rid
        segments = offer["segment_ids"]
        self.processing_started_ns = offer["committed_ns"]
        self.turn_log = log = {"kind": offer["kind"]}
        self._timing("selection")

        async def release(retire=False):
            await self.host.call("idle_release", conversation_id=cid, request_id=rid, retire=retire)

        async def prepare(until):
            async with async_timeouts.timeout_at(until):
                response = await self._synthesize_part(offer)
                frames = self.codec.output_frames(base64.b64decode(response["audio"], validate=True), reset=True)
                if not frames:
                    raise ValueError("invalid_audio")
                if len(frames) > MAX_PLAYBACK_FRAMES:
                    raise _PlaybackUnavailable("audio_too_long")
                return frames

        if (wake := self._queued()) is not None:
            await release()
            return wake
        await self._badge(count)
        if (wake := self._queued()) is not None:
            await release()
            return wake
        loop = asyncio.get_running_loop()
        prepare_until = loop.time() + 10

        async def prepare_offer(until):
            if (wake := self._queued()) is not None:
                await release()
                return wake, None
            try:
                wake, frames = await self._wake_or(prepare(until))
            except _PlaybackUnavailable:
                await self.host.call("playback_unavailable", conversation_id=cid, request_id=rid,
                                     segment_ids=segments, reason="audio_too_long")
            except HostFailure as error:
                if error.reason == "invalid_speech":
                    await self.host.call("playback_unavailable", conversation_id=cid, request_id=rid,
                                         segment_ids=segments, reason="invalid_speech")
                else:
                    await release(retire=True)
                    if error.reason in VOICE_SERVICE_REASONS:
                        self.diagnostics("notify", outcome="failed", host_reason=error.reason, **log)
            except (ValueError, asyncio.TimeoutError):
                await release(retire=True)
            else:
                if wake is not None:
                    await release()
                else:
                    self._timing("first_audio_validated")
                return wake, frames
            return None, None

        wake, frames = await prepare_offer(prepare_until)
        if frames is None:
            return wake

        async def may_notify():
            nonlocal withdrawn, replacement
            if not self.incoming.empty():
                return False
            reply = await self.host.call("idle_validate", conversation_id=cid, request_id=rid,
                                         allow_notice=attempt == 0 and offer["kind"] == "result")
            withdrawn = reply.get("valid") is not True
            replacement = reply.get("notice")
            return not withdrawn and self.incoming.empty()

        self.phase = "notify"
        for attempt in range(2):
            control = {"type": "notify", "session_id": self.session_id, "notify_id": rid}
            notify_until = loop.time() + 5
            while True:
                withdrawn, replacement = False, None
                async with async_timeouts.timeout_at(notify_until):
                    sent = await self.scope.send_json({**control, "state": "start", "mode": "speak"},
                                                      authorize=may_notify, deadline=notify_until)
                if sent:
                    break
                if replacement is None:
                    await release(retire=withdrawn)
                    return self._queued()
                if attempt or offer["kind"] != "result" or replacement["notify_id"] != rid or replacement["kind"] != "notice":
                    raise ValueError("invalid_control")
                offer = replacement
                segments = offer["segment_ids"]
                log["kind"] = "notice"
                # The replacement uses the remaining preparation and initial
                # notify time, not a new chime attempt or synthesis budget.
                wake, frames = await prepare_offer(min(prepare_until, notify_until))
                if frames is None:
                    return wake
            async with async_timeouts.timeout_at(notify_until):
                self._timing("notify_start")
                wake = None
                while True:
                    message = await self.incoming.get()
                    if self._is_detect(message):
                        wake = self._defer_notify_wake(wake, message)
                        continue
                    if message == {**control, "state": "abandoned"}:
                        state = "abandoned"
                        break
                    if not isinstance(message, dict) or any(message.get(k) != v for k, v in control.items()):
                        raise ValueError("control_mismatch")
                    state = message.get("state")
                    if state not in {"busy", "ready"} or (state == "ready" and wake is not None):
                        raise ValueError("control_mismatch")
                    break
            if state == "ready":
                self._timing("notify_ready")
                break
            if state == "abandoned":
                # The firmware can abandon during the chime and emit detect
                # after returning to Idle. Retire the offer before handing off.
                await release(retire=True)
                queued = self._queued()
                return self._defer_notify_wake(wake, queued) if queued is not None else wake
            wake = wake if wake is not None else self._queued()
            if wake is None and attempt == 0:
                wake, _ = await self._wake_or(asyncio.sleep(NOTIFY_BUSY_BACKOFF))
                if wake is None:
                    # Rotate only this prepared envelope. The next start is
                    # revalidated and cannot accept the first attempt's ready.
                    reply = await self.host.call("idle_retry", conversation_id=cid, request_id=rid)
                    rid = self.request_id = reply["notify_id"]
                    continue
            await release(retire=wake is None)
            return wake
        self.playback_id = str(uuid4())
        # Revalidate after the chime under the listener's wire/takeover lock.
        # No scheduling or ownership wait separates the marker and tts/start.
        ready_deadline = time.monotonic() + 5
        playback_deadline = None

        async def may_play():
            nonlocal playback_deadline
            if not self.incoming.empty():
                return False
            try:
                await self.host.call("playback", conversation_id=cid, request_id=rid, segment_ids=segments,
                                     phase="started", playback_id=self.playback_id)
            except HostFailure:
                return False
            if not self.incoming.empty():
                return False
            playback_deadline = time.monotonic() + 35
            self.playback_gate = "start"
            return True

        try:
            async with async_timeouts.timeout(4.5):
                sent = await self.scope.send_json({"type": "tts", "state": "start", "session_id": self.session_id,
                    "request_id": rid, "playback_id": self.playback_id}, deadline=ready_deadline, authorize=may_play)
        except asyncio.TimeoutError:
            # The device has its own ready deadline. A late abandonment is
            # still safe to consume; an unresponsive peer closes the link.
            wake = await self._notify_terminal(control, ("abandoned",), max(.1, ready_deadline - time.monotonic() + .5))
            sent = False
        else:
            if not sent:
                queued = self._queued()
                if self._is_detect(queued):
                    wake = self._defer_notify_wake(None, queued)
                    queued = self._queued()
                if queued is None:
                    await self.scope.send_json({**control, "state": "cancel"})
                    # If the device had already abandoned, cancel is a no-op.
                    wake = await self._notify_terminal(control, ("cancelled", "abandoned"), 2, wake)
                elif queued != {**control, "state": "abandoned"}:
                    raise ValueError("control_mismatch")
        if not sent:
            await release(retire=True)
            queued = self._queued()
            return self._defer_notify_wake(wake, queued) if queued is not None else wake
        played = []

        async def stream():
            for frame in frames:
                yield frame
            played.extend(segments)

        self.phase = "playback"
        self.notify_playing = True
        self.notify_drain_seen = False
        try:
            await asyncio.wait_for(self._play(stream(), log, played, started_deadline=playback_deadline,
                                              first_frame=self._first_frame_check(segments)),
                                   max(0, playback_deadline - time.monotonic()))
            self.phase = "trigger"
            self.diagnostics("notify", outcome="ok", **log)
        finally:
            self.notify_playing = False
        return self._queued()

    async def _turns(self):
        quiet = list(self.room) if self.room else None
        for index in range(1, 129):
            self.turns = index
            log = {"turn": index}
            marks = {}
            error = None

            def enter(phase):
                now = time.monotonic()
                if self.phase in marks:
                    # A failed producer re-enters its phase before final cleanup.
                    log.setdefault(self.phase + "_ms", int((now - marks[self.phase]) * 1000))
                self.phase = phase
                marks[phase] = now

            utterance = Utterance(self.threshold, quiet)
            try:
                self.request_id = str(uuid4())
                self.codec.decoder.reset_state()
                enter("start")
                await self.send("listen", "start")
                await self.ack("listen", "start")
                enter("capture")
                log["reason"] = await self._capture(utterance)
                quiet = utterance.quiet
                if self.room is not None:
                    self.room[:] = quiet
                enter("stop")
                await self.send("listen", "stop")
                await self.ack("listen", "stop", discard_audio=True)
                if not utterance.started and not self.session_mode:  # Released isolated host behavior.
                    enter("settle")
                    log["outcome"] = "no_speech"
                    return True  # Nobody spoke: the round ends quietly and the device returns to idle.
                deadline = time.monotonic() + PROCESS_SECONDS
                frames = await self._reply(utterance, deadline, enter, log)
                if frames is None:
                    log["outcome"] = "farewell"
                    return self.idle_link
                if frames == "silent":
                    log["outcome"] = "silent" if utterance.started else "no_speech"
                    return True
                if frames == "not_heard":
                    enter("settle")
                    log["outcome"] = "not_heard"
                    continue  # Nothing to answer: listen again; five quiet seconds end it as usual.
                enter("settle")
                log["outcome"] = "interrupted" if frames == "interrupted" else "ok"
                if self.idle_link and self.badge_refresh:
                    self.badge_refresh = False
                    snapshot = await self.host.call("idle_status", conversation_id=self.conversation_id, allow_offer=False)
                    count = snapshot.get("count")
                    if type(count) is not int or not 0 <= count <= 128:
                        raise ValueError("invalid_control")
                    await self._badge(count)
                await asyncio.sleep(self.settling)
            except BaseException as caught:
                error = caught
                outcome, code = self._outcome(caught)
                if str(caught) == "deadline" and isinstance(caught, ValueError):
                    outcome, code = "deadline", None
                elif outcome == "timeout" and self.phase in {"realtime", "stt", "answer", "tts"}:
                    outcome = "deadline"
                log.update(outcome=outcome, code=code)
                if getattr(caught, "reason", None) in REASONS:
                    log["host_reason"] = caught.reason
                raise
            finally:
                enter(self.phase if error is not None else "settle")
                log.setdefault("outcome", "ok")
                self.diagnostics("turn", phase=self.phase, **log, **utterance.stats())
        return False

    async def _capture(self, utterance: Utterance) -> str:
        listening_since = time.monotonic()
        while True:
            if utterance.started:
                limit = utterance.onset_at + MAX_SPEECH_SECONDS
            else:
                limit = listening_since + NO_SPEECH_SECONDS
            remaining = limit - time.monotonic()
            if remaining <= 0:
                return utterance.expire()  # Judged like a frame end; never unvalidated audio to STT.
            try:
                event = await self.event(remaining)
            except asyncio.TimeoutError:
                continue
            if not isinstance(event, bytes):
                raise ValueError("unexpected_control")
            reason = utterance.feed(self.codec.decode(event))
            if reason is not None:
                return reason

    async def _reply(self, utterance: Utterance, deadline: float, enter, log) -> str | None:
        self.processing_started_ns = time.monotonic_ns()
        self.turn_log = log
        if self.session_mode:
            return await self._session_answer_and_play(utterance, deadline, enter, log)
        return await self._answer_and_play(utterance, deadline, enter, log)

    async def _transcribe(self, utterance, deadline):
        short = utterance.voiced_frames < SHORT_CLIP_FRAMES
        session_mode = getattr(self, "session_mode", False)
        # Managed transcription always verifies this capture before local controls.
        context = ({"conversation_id": self.conversation_id, "request_id": self.request_id}
                   if session_mode or not self.controls.enabled else {})
        try:
            transcript = await asyncio.wait_for(
                self.host.call("transcribe", audio=base64.b64encode(utterance.wav()).decode("ascii"),
                               **context, **({"short_clip": short} if session_mode else {})),
                max(0.0, deadline - time.monotonic()))
        except ValueError as error:
            if isinstance(error, HostFailure) and error.detail is not None:
                self.turn_log["stt_failure"] = error.detail
            if not session_mode and short and getattr(error, "reason", None) == "voice_upstream_unavailable":
                return "", "not_heard"
            raise
        if session_mode and transcript.get("outcome") == "not_heard":
            detail = failure_detail(transcript.get("failure_detail"))
            if detail is not None:
                self.turn_log["stt_failure"] = detail
            return "", "not_heard"
        text = transcript["text"]
        words = re.sub(r"[\s。！？,.!?，、…]", "", text)
        if not words:
            return "", "not_heard"
        if is_farewell(text):
            return "", None
        return text, "played"

    def _timing(self, name, at_ns=None):
        elapsed = max(0, ((time.monotonic_ns() if at_ns is None else at_ns)
                          - self.processing_started_ns) // 1_000_000)
        key = name + "_ms"
        self.turn_log[key] = min(self.turn_log.get(key, elapsed), elapsed)

    async def _synthesize_part(self, part):
        # Only a managed host can issue a reference. Older peers send plain text.
        fields = {"text": part["text"]}
        if "prompt_ref" in part:
            fields["prompt_ref"] = part["prompt_ref"]
        return await self.host.call("speech", **fields)

    async def _session_answer_and_play(self, utterance, deadline, enter, log):
        """One bounded capture, one host-selected envelope, then validated drain.

        No realtime or isolated-chat fallback can undo trusted Session refusal.
        The Session submission outlives this connection; all audio work is awaited
        here and cancellation propagates through the existing Host IPC context.
        """
        text = ""
        if utterance.started:
            enter("stt")
            text, outcome = await self._transcribe(utterance, deadline - 16)
            if outcome is None:
                return None
        if utterance.started and time.monotonic() >= deadline - 16:
            raise asyncio.TimeoutError
        enter("answer")
        chunks = []
        async def emit(event):
            if event["event"] == "sentence":
                chunks.append(event)
                self._timing("first_sentence", event["at_ns"])
        async with async_timeouts.timeout(max(0.0, deadline - 16 - time.monotonic())):
            reply = await self.controls.run(text) if text else None
            if reply is not None:
                response = await self.host.call("device_control",
                    conversation_id=self.conversation_id, request_id=self.request_id, text=text, output=reply)
                await emit({"event": "sentence", "text": reply, "at_ns": time.monotonic_ns(),
                            "segment_id": response["segment_id"]})
        if reply is None:
            # Keep twelve seconds for TTS and encoding after the reply fence.
            response = await asyncio.wait_for(self.host.call("chat_stream", _emit=emit,
                _admission_deadline=time.time() + max(0, deadline - 16 - time.monotonic()),
                conversation_id=self.conversation_id, request_id=self.request_id, text=text),
                max(0.0, deadline - 12 - time.monotonic()))
        if response.get("outcome") == "silent":
            return "silent"
        outcome = "not_heard" if response.get("outcome") == "not_heard" else "played"
        if not chunks:
            raise ValueError("speech_withheld")
        self._timing("answer_complete")
        enter("tts")
        try:
            if self.speech_stream and len(chunks) == 1 and "prompt_ref" not in chunks[0]:
                if await self._play_streamed_session(chunks[0]["segment_id"], deadline, enter, log) is False:
                    return "silent"
                return outcome
            queue = asyncio.Queue()
            async with async_timeouts.timeout(max(0.0, deadline - time.monotonic())):
                for chunk in chunks:
                    try:
                        response = await self._synthesize_part(chunk)
                    except HostFailure as error:
                        if error.reason == "invalid_speech":
                            raise _PlaybackUnavailable("invalid_speech") from error
                        raise
                    audio = base64.b64decode(response["audio"], validate=True)
                    future = asyncio.get_running_loop().create_future()
                    future.set_result(audio)
                    queue.put_nowait(AudioSegment(future, chunk["segment_id"]))
                queue.put_nowait(None)
            if await self._play_complete(queue, deadline, enter, log) is False:
                return "silent"
        except _PlaybackUnavailable as error:
            # Only an acknowledged, pre-start deterministic failure can retire
            # selected output. Provider/codec failures and lost drain remain retryable.
            await asyncio.wait_for(self.host.call("playback_unavailable",
                conversation_id=self.conversation_id, request_id=self.request_id,
                segment_ids=[chunk["segment_id"] for chunk in chunks], reason=str(error),
                **({"_admission_deadline": time.time() + max(0, deadline - time.monotonic())}
                   if self.epoch_receipts and str(error) == "audio_too_long" else {})),
                max(0.0, deadline - time.monotonic()))
            return "silent"
        return outcome

    async def _play_streamed_session(self, segment_id, deadline, enter, log):
        """Pace playback independently of the reader that delivers terminal failures."""
        staged = bytearray()
        ready = asyncio.Event()
        started = False

        async def on_pcm(pcm):
            # Bound the whole utterance by decoded bytes. The reader can still
            # reach a terminal while the board is pacing or awaiting start.
            if len(staged) + len(pcm) > SPEECH_MAX_SAMPLES * 2:
                raise ValueError("host_response_too_large")
            staged.extend(pcm)
            ready.set()

        def enter_playback(phase):
            nonlocal started
            enter(phase)
            started = True

        async def fetch():
            try:
                return await self.host.call("speech_stream", _emit=on_pcm, conversation_id=self.conversation_id,
                                            request_id=self.request_id, segment_id=segment_id)
            finally:
                ready.set()

        producer = asyncio.create_task(fetch())

        def check_source():
            if producer.done():
                producer.result()

        async def blocks():
            offset = 0
            while True:
                check_source()
                if offset < len(staged):
                    end = min(len(staged), offset + FRAME_MS * 24 * 2)
                    block = staged[offset:end]
                    offset = end
                    yield block
                elif producer.done():
                    return
                else:
                    ready.clear()
                    await ready.wait()

        try:
            async with contextlib.aclosing(self.codec.output_stream(blocks())) as encoded:
                prefix = []
                try:
                    async with async_timeouts.timeout(max(0.0, deadline - time.monotonic())):
                        for _ in range(SPEECH_PREBUFFER_FRAMES):
                            frame = await anext(encoded, None)
                            if frame is None:
                                break
                            prefix.append(frame)
                        if not prefix:
                            # Same POST, legacy response. Validate all of it before playback.
                            wav = base64.b64decode(producer.result()["audio"], validate=True)
                            prefix = self.codec.output_frames(wav)
                except HostFailure as error:
                    if error.reason == "invalid_speech":
                        raise _PlaybackUnavailable("invalid_speech") from error
                    raise
                if len(prefix) > MAX_PLAYBACK_FRAMES:
                    raise _PlaybackUnavailable("audio_too_long")
                if not prefix:
                    raise ValueError("invalid_audio")

                async def paced():
                    count = len(prefix)
                    for frame in prefix:
                        yield frame
                    while True:
                        async with async_timeouts.timeout(SPEECH_UNDERRUN_SECONDS):
                            frame = await anext(encoded, None)
                        if frame is None:
                            return
                        count += 1
                        if count > MAX_PLAYBACK_FRAMES:
                            raise ValueError("invalid_audio")
                        yield frame

                return await self._play_session_frames(paced(), [segment_id], deadline, enter_playback, log,
                                                       check_source=check_source if staged else None)
        except HostFailure as error:
            if started or error.reason not in {"speech_withheld", "audio_too_long"}:
                raise
            if error.reason == "speech_withheld":
                await asyncio.wait_for(self.host.call("playback_unavailable", conversation_id=self.conversation_id,
                    request_id=self.request_id, segment_ids=[segment_id], reason="speech_withheld"),
                    max(0, deadline - time.monotonic()))
            # Stream overage has already been recorded by the reader; neither
            # failure needs to close an idle link before tts/start.
            return False
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def _play_complete(self, sentences, deadline, enter, log):
        """Validate the whole Session envelope before playback's separate clock.

        No sentence is cut away after speech starts to meet the byte/audio or
        processing budget. The legacy incremental route keeps its own player.
        """
        encoded = []
        count = 0
        while (segment := await sentences.get()) is not None:
            if time.monotonic() >= deadline:
                raise ValueError("deadline")
            frames = self.codec.output_frames(await segment.audio, reset=count == 0)
            count += len(frames)
            if time.monotonic() >= deadline:
                raise ValueError("deadline")
            encoded.append((segment.id, frames))
        if not encoded:
            raise ValueError("invalid_audio")
        if count > MAX_PLAYBACK_FRAMES:
            raise _PlaybackUnavailable("audio_too_long")

        async def frame_stream():
            for _, frames in encoded:
                for frame in frames:
                    yield frame

        return await self._play_session_frames(frame_stream(), [segment_id for segment_id, _ in encoded],
                                               deadline, enter, log)

    async def _play_session_frames(self, frames, segments, deadline, enter, log, *, check_source=None):
        self._timing("first_audio_validated")
        self.playback_id = str(uuid4())
        started_deadline = None
        first_frame = None

        async def authorize():
            nonlocal first_frame
            if check_source is not None:
                check_source()
            try:
                reply = await self.host.call("playback", conversation_id=self.conversation_id, request_id=self.request_id,
                    segment_ids=segments, phase="started",
                    **({"playback_id": self.playback_id} if self.epoch_receipts else {}))
            except HostFailure as error:
                if error.reason == "speech_withheld":
                    return False
                raise
            if check_source is None and reply.get("check_first_frame") is True:
                first_frame = self._first_frame_check(segments)
            if check_source is not None:
                check_source()
            return True

        if self.epoch_receipts:
            async def may_start():
                nonlocal started_deadline
                if not await authorize():
                    return False
                enter("playback")
                if self.idle_link:
                    self.playback_gate = "start"
                started_deadline = time.monotonic() + PLAYBACK_SECONDS
                return True

            # Match the notify path: the current durable check and tts/start
            # share the listener's wire/takeover lock, even on legacy firmware.
            if not await asyncio.wait_for(self.scope.send_json({"type": "tts", "state": "start",
                    "session_id": self.session_id, "request_id": self.request_id, "playback_id": self.playback_id},
                    deadline=deadline, authorize=may_start), max(0.0, deadline - time.monotonic())):
                return False
        else:
            if not await asyncio.wait_for(authorize(), max(0.0, deadline - time.monotonic())):
                return False
            if time.monotonic() >= deadline:
                raise ValueError("deadline")
            enter("playback")
        if started_deadline is None:
            await asyncio.wait_for(self._play(frames, log, segments), PLAYBACK_SECONDS)
        else:
            await asyncio.wait_for(self._play(frames, log, segments, started_deadline=started_deadline,
                                              first_frame=first_frame, check_source=check_source),
                                   max(0, started_deadline - time.monotonic()))

    async def _answer_and_play(self, utterance, deadline, enter, log):
        enter("realtime")
        # At most fifty 600-ms PCM segments, a host transition and two Vibey
        # sentences, plus two fallback sentences, an interruption notice and
        # the terminal marker. Network completion is independent of playback.
        sentences = asyncio.Queue(maxsize=64)
        tasks, realtime_segments, played = [], [], []
        failed = asyncio.get_running_loop().create_future()
        outcome = "played"
        producer_phase = "realtime"

        def left():
            return max(0.0, deadline - time.monotonic())

        def stage(phase):
            # Concurrent fallback must not change which device controls are legal
            # while the shared playback envelope is already open.
            if self.phase != "playback":
                enter(phase)

        async def guarded(phase, work):
            try:
                return await asyncio.wait_for(work(), left())
            except Exception as error:
                if not failed.done():
                    failed.set_result((phase or producer_phase, error))
                raise

        async def synthesize(sentence):
            response = await self.host.call("speech", text=sentence)
            at = response.get("first_audio_at_ns")
            if type(at) is int:
                self._timing("first_audio", at)
            audio = base64.b64decode(response["audio"], validate=True)
            self._timing("first_audio_ready")
            return audio

        async def emit(event, *, realtime=False):
            if event["event"] == "realtime_response":
                self._timing("realtime_response", event["at_ns"])
                return
            if event["event"] == "first_text":
                self._timing("first_text", event["at_ns"])
                return
            if event["event"] == "audio":
                self._timing("first_audio", event["at_ns"])
                task = asyncio.get_running_loop().create_future()
                task.set_result(base64.b64decode(event["audio"], validate=True))
                self._timing("first_audio_ready")
            else:
                self._timing("first_sentence", event["at_ns"])
                task = asyncio.create_task(guarded("tts", lambda: synthesize(event["text"])))
            tasks.append(task)
            segment = AudioSegment(task, event.get("segment_id"))
            if realtime:
                realtime_segments.append(segment)
            await sentences.put(segment)

        async def realtime_emit(event):
            await emit(event, realtime=True)

        async def answer():
            nonlocal outcome, producer_phase
            # Realtime can speak before a transcript exists. Classify first only
            # on boards that negotiated local voice tools.
            if not self.controls.enabled:
                try:
                    result = await self.host.voice_turn(self.conversation_id, self.request_id,
                                                        base64.b64encode(utterance.wav()).decode("ascii"), emit=realtime_emit)
                    outcome = {"farewell": None, "not_heard": "not_heard", "played": "played"}[result.get("outcome", "played")]
                except ScopeEnded:
                    raise
                except (ValueError, asyncio.TimeoutError) as error:
                    if getattr(error, "reason", None) in {"chat_failed", "speech_withheld", "chat_interrupted"}:
                        producer_phase = "answer"
                        raise
                    log["realtime_fallback"] = 1
                    if isinstance(error, HostFailure) and error.detail is not None:
                        log["realtime_failure"] = error.detail
                    for segment in realtime_segments:
                        if not segment.started:
                            segment.discarded = True
                            segment.audio.cancel()
                else:
                    return
            producer_phase = "stt"
            stage("stt")
            # Already playing a realtime prefix? The wire phase must stay
            # playback, so measure transcription independently of enter().
            started = time.monotonic()
            try:
                text, outcome = await self._transcribe(utterance, deadline)
            finally:
                log.setdefault("stt_ms", int((time.monotonic() - started) * 1000))
            if outcome == "played":
                producer_phase = "answer"
                stage("answer")
                reply = await self.controls.run(text)
                if reply is None:
                    await self.host.answer(self.conversation_id, self.request_id, text, emit=emit)
                else:
                    recorded = await self.host.call("device_control", conversation_id=self.conversation_id,
                                                    request_id=self.request_id, text=text, output=reply)
                    await emit({"event": "sentence", "text": reply, "at_ns": time.monotonic_ns(),
                                "segment_id": recorded["segment_id"]})
        async def produce():
            nonlocal outcome
            try:
                await answer()
            except HostFailure as error:
                if error.speech_notice is None:
                    raise
                # Preserve any complete sentences. The notice is local to this
                # envelope, with no segment ID or model transcript attribution.
                outcome = "interrupted"
                log["host_reason"] = error.reason
                await emit({"event": "sentence", "text": error.speech_notice, "at_ns": time.monotonic_ns()})
            self._timing("answer_complete")
            await sentences.put(None)

        model = asyncio.create_task(guarded(None, produce))
        playback = asyncio.create_task(self._play_sentences(sentences, deadline, enter, log, played))
        tasks.extend([model, playback])
        try:
            await asyncio.wait({playback, failed}, return_when=asyncio.FIRST_COMPLETED)
            if failed.done():
                phase, error = failed.result()
                enter(phase)
                raise error
            await playback
            if outcome in {"played", "interrupted"} and not log.get("speech_frames"):
                raise ValueError("invalid_audio")
            return outcome
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            failed.cancel()

    async def _play_sentences(self, sentences, deadline, enter, log, played):
        """Consume ordered WAV segments from either route using one playback envelope."""
        async def next_audio():
            while True:
                segment = await sentences.get()
                if segment is None:
                    return None
                if segment.discarded:
                    continue
                try:
                    audio = await segment.audio
                except asyncio.CancelledError:
                    if segment.discarded:
                        continue
                    raise
                if not segment.discarded:
                    return segment, audio

        first = await next_audio()
        if first is None:
            return
        enter("tts")
        segment, audio = first
        frames = self.codec.output_frames(audio)
        if len(frames) > MAX_PLAYBACK_FRAMES:
            raise ValueError("invalid_audio")
        if time.monotonic() >= deadline:
            raise ValueError("deadline")
        self._timing("first_audio_validated")

        async def frame_stream():
            count = 0
            current, following = segment, frames
            while True:
                if not current.discarded:
                    current.started = True
                    for frame in following:
                        yield frame
                    count += len(following)
                    if current.id is not None:
                        played.append(current.id)
                pending = await next_audio()
                if pending is None:
                    return
                current, data = pending
                following = self.codec.output_frames(data, reset=count == 0)
                if time.monotonic() >= deadline:
                    raise ValueError("deadline")
                if count + len(following) > MAX_PLAYBACK_FRAMES:
                    raise ValueError("invalid_audio")

        enter("playback")
        await asyncio.wait_for(self._play(frame_stream(), log, played), PLAYBACK_SECONDS)

    def _first_frame_check(self, segments):
        async def authorize():
            await self.host.call("playback", conversation_id=self.conversation_id, request_id=self.request_id,
                                 segment_ids=segments, phase="first_frame", playback_id=self.playback_id)
            return True

        return authorize

    async def _play(self, frames, log, played, *, started_deadline=None, first_frame=None, check_source=None):
        deadline = started_deadline if started_deadline is not None else time.monotonic() + PLAYBACK_SECONDS
        if not self.session_mode:
            self.playback_id = str(uuid4())
        async def control(state):
            if self.idle_link or check_source is not None:
                async def permit():
                    if check_source is not None and state == "stop":
                        await authorize_stream()
                    if self.idle_link:
                        self.playback_gate = state
                    return True
                await self.scope.send_json({"type": "tts", "state": state, "session_id": self.session_id,
                    "request_id": self.request_id, "playback_id": self.playback_id}, authorize=permit)
            else:
                await self.send("tts", state, playback=True)
        if started_deadline is None:
            await control("start")
        await self.ack("playback", "started", playback=True)
        self._timing("playback_started")
        due = time.monotonic()
        log["speech_frames"] = 0

        async def authorize_stream():
            check_source()
            await self.host.call("playback", conversation_id=self.conversation_id, request_id=self.request_id,
                                 segment_ids=played, phase="stream_frame", playback_id=self.playback_id)
            check_source()

        async def may_send():
            if first_frame is not None and not await first_frame():
                return False
            if check_source is not None:
                await authorize_stream()
            return True

        async for frame in frames:
            # A synthesis gap must not turn the next sentence into a burst
            # that overflows the board's bounded decoder queue.
            due = max(due, time.monotonic())
            if first_frame is None and check_source is None:
                await self.scope.send_bytes(frame)
            else:
                if not await self.scope.send_bytes(frame, authorize=may_send):
                    raise ValueError("speech_withheld")
                first_frame = None
            self._timing("first_frame")
            log["speech_frames"] += 1
            due += FRAME_MS / 1000
            await asyncio.sleep(max(0.0, due - time.monotonic()))
        await control("stop")
        await self.ack("playback", "drained", playback=True)
        if played:
            receipt = await self.host.call("playback", conversation_id=self.conversation_id,
                                 request_id=self.request_id, segment_ids=played,
                                 **({"_admission_deadline": time.time() + max(0, deadline - time.monotonic())}
                                    if self.session_mode else {}),
                                 **({"phase": "drained", "playback_id": self.playback_id} if self.epoch_receipts else {}))
            if self.idle_link and not self.notify_playing and receipt.get("result_settled") is True:
                self.badge_refresh = True


def create_app(pairing: Pairing, host=None, *, inactivity=20, threshold=600, settling=0.2,
               provision=None, generation=None) -> web.Application:
    generation = pairing.read().get("generation", 0) if generation is None else generation
    app = web.Application()
    connections: dict[web.WebSocketResponse, ConnectionScope] = {}
    selected_host = host or Host()
    # Only failed Authorization attempts consume this bounded, per-peer budget.
    # Five failures impose a 60-second cooldown; a valid retry clears its count.
    ota_failures: dict[str, tuple[int, float]] = {}
    stopping = False

    async def ota(request):
        if stopping or not pairing.active(generation):
            if provision is not None:
                provision.close()
            raise web.HTTPForbidden(headers={"Cache-Control": "no-store"})
        device_id = request.headers.get("Device-Id", "")
        authorization = request.headers.get("Authorization")
        if authorization is not None:
            now = time.monotonic()
            for peer, (_, expiry) in tuple(ota_failures.items()):
                if expiry <= now:
                    del ota_failures[peer]
            peer = request.remote or ""
            count, expiry = ota_failures.get(peer, (0, now + 60))
            if count >= 5 or (peer not in ota_failures and len(ota_failures) >= 64):
                raise web.HTTPTooManyRequests(headers={"Cache-Control": "no-store", "Retry-After": "60"})
            if len(request.headers.getall("Authorization")) != 1 or not pairing.accepts(device_id, authorization, generation=generation):
                ota_failures[peer] = (count + 1, now + 60 if count == 4 else expiry)
                raise web.HTTPForbidden(headers={"Cache-Control": "no-store"})
            ota_failures.pop(peer, None)
            # This is the actual local address, not the untrusted Host header or
            # stale pairing artifact. No credential is echoed on rediscovery.
            address = request.transport.get_extra_info("sockname") if request.transport else None
            if not address:
                raise web.HTTPServiceUnavailable(headers={"Cache-Control": "no-store"})
            host, port = address[:2]
            authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            payload = {"websocket": {"url": f"ws://{authority}/device/ws", "version": 2}}
            confirm(pairing, device_id, authorization, generation)
        else:
            # A present but wrong/empty bearer must never fall back to bootstrap.
            payload = provision.response(device_id) if provision is not None else None
        if payload is None:
            raise web.HTTPForbidden(headers={"Cache-Control": "no-store"})
        # The firmware's OTA check only receives local WebSocket configuration:
        # no activation, MQTT, firmware update, instance or model credentials.
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def websocket(request):
        device_id = request.headers.get("Device-Id", "")
        authorization = request.headers.get("Authorization", "")
        if stopping or not pairing.accepts(device_id, authorization, generation=generation):
            raise web.HTTPUnauthorized()
        if connections:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(max_msg_size=16384, heartbeat=15, timeout=1)
        scope = ConnectionScope(pairing, generation, device_id, authorization, ws, selected_host)
        connections[ws] = scope  # Reserve before the first await.
        try:
            await scope.prepare(request)
            if len(request.headers.getall("Authorization", [])) == 1:
                confirm(pairing, device_id, authorization, generation)
            conversation = Conversation(ws, scope, inactivity=inactivity, threshold=threshold,
                                        settling=settling, device_id=device_id)
            tasks = [scope.spawn(conversation.receive()), scope.spawn(conversation.run()), scope.spawn(scope.watch())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except ScopeEnded:
            if not ws.prepared:
                # Returning an unprepared WebSocketResponse would let aiohttp
                # prepare it automatically outside the connection's guard.
                raise web.HTTPUnauthorized() from None
        except (ValueError, KeyError, TypeError, asyncio.TimeoutError, asyncio.QueueFull, ConnectionError):
            # Payload-free close, no transcripts, credentials or protocol bodies in logs.
            pass
        finally:
            try:
                await scope.close()
            finally:
                connections.pop(ws, None)
        return ws

    async def shutdown(_app):
        nonlocal stopping
        stopping = True
        if provision is not None:
            provision.close()
        await asyncio.gather(*(scope.close() for scope in tuple(connections.values())))

    app.router.add_get("/device/ws", websocket)
    app.router.add_post("/device/ota", ota)
    app.on_shutdown.append(shutdown)
    return app
