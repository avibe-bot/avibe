"""Host-owned device conversation transport; provider credentials stay in Cloud."""
from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass
import io
import json
import time
from time import monotonic
from urllib.parse import urlsplit
import wave

import aiohttp

from avibe_device.host import REALTIME_SECONDS
from core.handlers.device_voice import VoiceUpstreamFailure
COOLDOWN_SECONDS = 30
MAX_OUTPUT_PCM = 24000 * 2 * 30
SEGMENT_PCM_BYTES = 24000 * 2 * 600 // 1000


@dataclass(frozen=True)
class VoiceResponse:
    transcript: str
    question: str | None
    first_audio_at_ns: int | None
    response_at_ns: int
    has_audio: bool


def pcm_wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(pcm)
    return out.getvalue()


@dataclass
class RealtimeCooldown:
    """One active Cloud destination per controller, shared across conversations."""

    destination: tuple[str, str] | None = None
    until: float = 0

    def check(self, destination: tuple[str, str]) -> None:
        if self.destination == destination and monotonic() < self.until:
            raise VoiceUpstreamFailure("cooldown")
        self.destination = None

    def remember(self, destination: tuple[str, str]) -> None:
        self.destination = destination
        self.until = monotonic() + COOLDOWN_SECONDS


class RealtimeSession:
    """One reusable Cloud socket; an unsuccessful turn always discards it."""

    def __init__(self, config, instructions: str, *, cooldown: RealtimeCooldown | None = None):
        self.config, self.instructions = config, instructions
        self.cooldown = cooldown or RealtimeCooldown()
        self.client = None
        self.socket = None
        self.context_task = None

    async def close(self):
        pending, self.context_task = self.context_task, None
        if pending is not None and pending is not asyncio.current_task():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        socket, self.socket = self.socket, None
        client, self.client = self.client, None
        try:
            if socket is not None:
                await socket.close()
        finally:
            if client is not None:
                await client.close()

    def save_context(self, request_id: str, text: str, *, transition: str = ""):
        """Update the retained session without delaying already validated speech."""
        async def update():
            try:
                if not text.strip() or len(text.encode("utf-8")) > 8192:
                    raise ValueError("invalid_transcript")
                if len(transition.encode("utf-8")) > 512:
                    raise ValueError("invalid_transcript")
                await self.socket.send_json({
                    "type": "handoff_context", "turn_id": request_id, "text": text,
                    **({"transition": transition} if transition else {}),
                })
                event = await asyncio.wait_for(self.socket.receive_json(), 2)
                if event != {"type": "context_saved", "turn_id": request_id}:
                    raise ValueError("voice_upstream_unavailable")
            except Exception:
                await self.close()

        self.context_task = asyncio.create_task(update())

    async def _connect(self, *, routed=False):
        from core.audio_asr import AudioAsrService

        if self.socket is not None and not self.socket.closed:
            return
        await self.close()
        runtime = await AudioAsrService(self.config).runtime_config(require_asr=False)
        if runtime is None:
            raise ValueError("voice_unavailable")
        url = runtime.base_url.rstrip("/") + "/v1/voice/conversations"
        parsed = urlsplit(url)
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        ):
            raise ValueError("voice_unavailable")
        destination = runtime.instance_id, url
        self.cooldown.check(destination)

        async def reject_redirect(*_):
            # Custom device-secret headers must never follow a redirect.
            raise ValueError("voice_unavailable")

        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(reject_redirect)
        self.client = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=3),
            trace_configs=[trace],
        )
        headers = {"X-Vibe-Instance-Id": runtime.instance_id, "X-Vibe-Device-Secret": runtime.device_secret}
        if routed:
            from core.handlers.device_voice_route_v2 import DIAGNOSTICS_HEADER, PROTOCOL, PROTOCOL_HEADER

            headers.update({PROTOCOL_HEADER: PROTOCOL, DIAGNOSTICS_HEADER: "1"})
        try:
            self.socket = await self.client.ws_connect(
                url, headers=headers,
                max_msg_size=2_000_000,
            )
        except aiohttp.WSServerHandshakeError as error:
            if error.status == 404:
                self.cooldown.remember(destination)
            raise VoiceUpstreamFailure(error.status) from None
        await self.socket.send_json({"type": "start", "instructions": self.instructions})
        event = await self._receive_event()
        if routed:
            from core.handlers.device_voice_route_v2 import require_ready

            try:
                require_ready(event)
            except VoiceUpstreamFailure as error:
                if error.detail == "not_configured" or event == {"type": "ready", "protocol": "avibe-device-voice-v1"}:
                    self.cooldown.remember(destination)
                raise
            return
        if event == {"type": "error", "code": "model_service_not_configured"}:
            self.cooldown.remember(destination)
            raise VoiceUpstreamFailure("not_configured")
        if event == {"type": "error", "code": "upstream_unavailable"}:
            raise VoiceUpstreamFailure("upstream")
        if event != {"type": "ready", "protocol": "avibe-device-voice-v1"}:
            raise VoiceUpstreamFailure("protocol")

    async def _receive_event(self):
        message = await self.socket.receive()
        if message.type != aiohttp.WSMsgType.TEXT:
            raise VoiceUpstreamFailure("protocol" if message.type == aiohttp.WSMsgType.BINARY else "network")
        try:
            return json.loads(message.data)
        except ValueError:
            raise VoiceUpstreamFailure("protocol") from None

    async def turn(self, request_id: str, wav: bytes, on_response, on_audio):
        try:
            return await asyncio.wait_for(self._turn(request_id, wav, on_response, on_audio), REALTIME_SECONDS)
        except BaseException:
            await self.close()
            raise

    async def _commit(self, request_id, wav, *, routed=False):
        from core.handlers.device_voice import _wav

        _wav(wav, input_audio=True)
        with wave.open(io.BytesIO(wav), "rb") as audio:
            pcm = audio.readframes(audio.getnframes())
        if self.context_task is not None:
            await self.context_task
            self.context_task = None
        await self._connect(routed=routed)
        for offset in range(0, len(pcm), 49152):
            await self.socket.send_json({
                "type": "audio", "turn_id": request_id,
                "audio": base64.b64encode(pcm[offset:offset + 49152]).decode("ascii"),
            })
        await self.socket.send_json({"type": "commit", "turn_id": request_id})

    async def routed_turn(self, request_id, wav, *, on_route, on_direct, on_audio):
        from core.handlers.device_voice_route_v2 import ROUTE_WINDOW, read_turn

        loop = asyncio.get_running_loop()
        deadline = loop.time() + REALTIME_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                await self._commit(request_id, wav, routed=True)
                return await read_turn(request_id, self._receive_event, deadline=deadline,
                                       route_deadline=loop.time() + ROUTE_WINDOW, on_route=on_route,
                                       on_direct=on_direct, on_audio=on_audio)
        except asyncio.TimeoutError as error:
            raise VoiceUpstreamFailure("timeout") from error
        except aiohttp.ClientError as error:
            raise VoiceUpstreamFailure("network") from error
        finally:
            # A stalled close acknowledgment cannot consume time reserved for STT.
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.close(), 1)

    async def _turn(self, request_id: str, wav: bytes, on_response, on_audio):
        await self._commit(request_id, wav)
        output = bytearray()
        output_bytes = 0
        response = None
        first_audio = None
        while True:
            event = await self._receive_event()
            if not isinstance(event, dict) or event.get("turn_id") != request_id:
                raise VoiceUpstreamFailure("protocol")
            kind = event.get("type")
            if kind == "error":
                # After ready this is a turn failure, never evidence of a missing route.
                raise VoiceUpstreamFailure("upstream")
            if kind == "audio" and response is None and set(event) == {"type", "turn_id", "audio"}:
                if not isinstance(event["audio"], str):
                    raise ValueError("invalid_audio")
                chunk = base64.b64decode(event["audio"], validate=True)
                if not chunk or len(chunk) % 2:
                    raise ValueError("invalid_audio")
                if first_audio is None:
                    first_audio = time.monotonic_ns()
                output_bytes += len(chunk)
                if output_bytes > MAX_OUTPUT_PCM:
                    raise ValueError("audio_too_large")
                output.extend(chunk)
                while len(output) >= SEGMENT_PCM_BYTES:
                    await on_audio(pcm_wav(bytes(output[:SEGMENT_PCM_BYTES])), first_audio)
                    del output[:SEGMENT_PCM_BYTES]
            elif kind == "response" and response is None:
                response_at_ns = time.monotonic_ns()
                if set(event) not in ({"type", "turn_id", "transcript"}, {"type", "turn_id", "transcript", "handoff"}):
                    raise ValueError("voice_upstream_unavailable")
                transcript = event["transcript"]
                if not isinstance(transcript, str) or len(transcript) > 4000:
                    raise ValueError("invalid_transcript")
                question = None
                if "handoff" in event:
                    call = event["handoff"]
                    if (not isinstance(call, dict) or set(call) != {"name", "question"}
                            or call["name"] != "ask_vibey" or not isinstance(call["question"], str)
                            or not call["question"].strip() or len(call["question"]) > 4000):
                        raise ValueError("device_chat_tools_forbidden")
                    question = call["question"]
                if (bool(output_bytes) != bool(transcript.strip())) or (not output_bytes and question is None):
                    raise ValueError("invalid_audio")
                if output:
                    await on_audio(pcm_wav(bytes(output)), first_audio)
                    output.clear()
                response = VoiceResponse(transcript, question, first_audio, response_at_ns, bool(output_bytes))
                await on_response(response)
            elif kind == "turn_done" and response is not None:
                if set(event) != {"type", "turn_id", "input_transcript"}:
                    raise ValueError("voice_upstream_unavailable")
                text = event["input_transcript"]
                if not isinstance(text, str) or len(text) > 4000:
                    raise ValueError("invalid_transcript")
                return text.strip(), response
            else:
                raise ValueError("voice_upstream_unavailable")
