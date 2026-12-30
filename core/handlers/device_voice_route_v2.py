"""Parse decoded route-first frames without starting playback or submitting work."""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re
from typing import Literal

from core.handlers.device_realtime import MAX_OUTPUT_PCM, SEGMENT_PCM_BYTES
from core.handlers.device_voice import VoiceUpstreamFailure

PROTOCOL_HEADER = "X-Avibe-Device-Voice-Protocol"
PROTOCOL = "avibe-device-voice-route-v2"
DIAGNOSTICS_HEADER = "X-Avibe-Device-Voice-Diagnostics"
ROUTE_WINDOW = 1.25
STARTUP_DETAIL = {
    "client_start_timeout": "timeout",
    "model_service_not_configured": "not_configured",
    "model_service_key_unavailable": "model_session",
    "model_session_failed": "model_session",
    "model_session_timeout": "model_session",
    "upstream_connect_failed": "upstream_connect",
    "upstream_connect_timeout": "upstream_connect",
    "upstream_session_rejected": "upstream_session",
    "upstream_protocol_error": "upstream_session",
    "upstream_start_disconnected": "upstream_session",
    "upstream_start_timeout": "upstream_session",
}


def require_ready(frame: object) -> None:
    """Reject a v1 listener before sending audio on the negotiated socket."""
    if isinstance(frame, dict) and set(frame) == {"type", "code"} and frame["type"] == "error":
        code = frame["code"]
        raise VoiceUpstreamFailure(STARTUP_DETAIL.get(code, "upstream") if isinstance(code, str) else "protocol")
    if not isinstance(frame, dict) or frame != {"type": "ready", "protocol": PROTOCOL}:
        raise VoiceUpstreamFailure("protocol")


@dataclass(frozen=True)
class RoutedTurn:
    turn_id: str
    decision: Literal["direct", "delegate"]
    transcript: str
    route_ms: int
    response: str | None


def _text(value: object, limit: int = 8192) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise VoiceUpstreamFailure("protocol")
    return value


async def read_turn(turn_id: str, receive: Callable[[], Awaitable[object]], *, deadline: float,
                    route_deadline: float | None = None, on_route=None, on_direct=None, on_audio=None) -> RoutedTurn:
    """Read one committed turn within the caller's absolute event-loop deadline.

    Stream full codec-aligned segments after the matched route and transcript.
    PCM before the transcript stays in a bounded buffer. No partial turn can
    return a transcript for admission.
    """
    if not isinstance(turn_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", turn_id):
        raise VoiceUpstreamFailure("protocol")
    loop = asyncio.get_running_loop()
    decision = transcript = response = None
    route_ms = None
    audio_bytes = 0
    pending = bytearray()
    direct = None
    pair_deadline = None
    while True:
        until = min(deadline, route_deadline) if decision is None and route_deadline is not None else deadline
        if transcript is None and pair_deadline is not None:
            until = min(until, pair_deadline)
        remaining = until - loop.time()
        if remaining <= 0:
            raise VoiceUpstreamFailure("timeout")
        try:
            frame = await asyncio.wait_for(receive(), remaining)
        except asyncio.TimeoutError as exc:
            raise VoiceUpstreamFailure("timeout") from exc
        except (EOFError, OSError) as exc:
            raise VoiceUpstreamFailure("network") from exc
        if loop.time() >= until:
            raise VoiceUpstreamFailure("timeout")
        if not isinstance(frame, dict) or frame.get("turn_id") != turn_id:
            raise VoiceUpstreamFailure("protocol")
        kind = frame.get("type")
        keys = frame.keys() - {"type", "turn_id"}
        if kind == "error":
            raise VoiceUpstreamFailure("timeout" if frame.get("code") in ("route_timeout", "turn_timeout") else "upstream")
        if kind == "input_transcript" and transcript is None and keys == {"transcript"}:
            transcript = _text(frame["transcript"])
        elif kind == "route" and decision is None:
            decision = frame.get("decision")
            route_ms = frame.get("route_ms")
            if type(route_ms) is not int or not 0 <= route_ms < 1000:
                raise VoiceUpstreamFailure("protocol")
            if decision == "delegate":
                _text(frame.get("question"), 2000)  # Advisory only, never returned to the caller.
                keys.discard("question")
            if decision not in ("direct", "delegate") or keys != {"decision", "route_ms"}:
                raise VoiceUpstreamFailure("protocol")
            if on_route is not None:
                await on_route(route_ms)
        elif kind == "audio" and decision == "direct" and response is None and keys == {"audio"}:
            encoded = frame["audio"]
            if not isinstance(encoded, str) or len(encoded) > (MAX_OUTPUT_PCM - audio_bytes + 2) // 3 * 4:
                raise VoiceUpstreamFailure("protocol")
            try:
                pcm = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise VoiceUpstreamFailure("protocol") from exc
            audio_bytes += len(pcm)
            if not pcm or len(pcm) % 2 or audio_bytes > MAX_OUTPUT_PCM or base64.b64encode(pcm).decode() != encoded:
                raise VoiceUpstreamFailure("protocol")
            if transcript is None and pair_deadline is None:
                pair_deadline = loop.time() + ROUTE_WINDOW
            if on_audio is not None and direct is not False:
                pending.extend(pcm)
        elif kind == "response" and audio_bytes and response is None and keys == {"transcript"}:
            response = _text(frame["transcript"])
        elif kind == "turn_done" and decision and route_ms is not None and keys == {"input_transcript"}:
            final = _text(frame["input_transcript"])
            if final != transcript or (decision == "direct" and response is None):
                raise VoiceUpstreamFailure("protocol")
            return RoutedTurn(turn_id, decision, final, route_ms, response)
        else:
            raise VoiceUpstreamFailure("protocol")
        if decision == "direct" and transcript is not None and on_direct is not None and direct is None:
            direct = await on_direct(transcript)
            if not direct:
                pending.clear()
        if direct:
            while len(pending) >= SEGMENT_PCM_BYTES:
                await on_audio(bytes(pending[:SEGMENT_PCM_BYTES]))
                del pending[:SEGMENT_PCM_BYTES]
            if response is not None and pending:
                await on_audio(bytes(pending))
                pending.clear()
