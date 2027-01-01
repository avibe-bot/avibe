"""The plugin sees only the narrow host proxy, never instance credentials."""
from __future__ import annotations

import base64
import json

from .sentence import is_complete_sentence


OPEN_SECONDS = 5  # Shared managed open/acquisition admission limit.
SPEECH_BLOCK_BYTES = 9600
SPEECH_MAX_SAMPLES = 24000 * 30


TARGET_HINT = "Run vibe device voicebox target --bot <enabled-bot-handle>, then vibe device voicebox doctor. The Bot must use Vibey and have a model."
TARGET_CODES = {"device_target_missing", "device_target_disabled", "device_target_not_bot",
                "device_target_backend", "device_target_model", "device_target_invalid"}


class TargetUnavailable(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


# Fixed failure codes the host may name; anything else stays host_voice_unavailable.
HOST_CODES = {"device_voice_unavailable", "deadline_expired", "invalid_device_request", "local_device_only"}
VOICE_SERVICE_REASONS = {"voice_not_configured", "voice_quota_exhausted"}
REASONS = VOICE_SERVICE_REASONS | {
    "voice_unavailable", "voice_upstream_unavailable", "voice_response_too_large", "audio_too_large",
    "invalid_speech", "speech_withheld", "audio_too_long", "invalid_device_id", "chat_failed", "chat_interrupted",
}


def failure_detail(value: object) -> int | str | None:
    """Accept only the fixed diagnostic values, including on a recovered response."""
    if (type(value) is int and 100 <= value <= 599) or (
        isinstance(value, str) and value in {"cooldown", "not_configured", "upstream", "protocol", "network", "timeout"}
    ):
        return value
    return None


class HostFailure(ValueError):
    """A host refusal with a fixed code and, when the host knows it, a fixed reason."""

    def __init__(self, code, reason=None, detail=None, *, speech_notice=None):
        self.code = code
        self.reason = reason if reason in REASONS else None
        self.detail = failure_detail(detail)
        self.speech_notice = speech_notice if (
            self.reason == "chat_interrupted" and is_complete_sentence(speech_notice) and len(speech_notice) <= 120
        ) else None
        super().__init__(code)


class Host:
    async def call(self, action: str, *, _emit=None, _admission_deadline=None, **arguments) -> dict:
        from core.control_requests import validate_result
        from vibe.internal_client import device_voice_stream

        options = {} if _admission_deadline is None else {"admission_deadline": _admission_deadline}
        async with device_voice_stream(action, arguments, **options) as (content_type, content):
            if action == "speech_stream" and _emit is not None:
                if content_type != "application/x-ndjson":
                    raise ValueError("host_voice_unavailable")
                response = await self._speech_result(content, _emit)
            elif _emit is None:
                data = bytearray()
                async for chunk in content.iter_chunked(16384):
                    data.extend(chunk)
                    if len(data) > 3_000_000:
                        raise ValueError("host_response_too_large")
                response = validate_result(json.loads(data))
            else:
                if content_type != "application/x-ndjson":
                    raise ValueError("host_voice_unavailable")
                terminal = None
                sentences = 0
                audio_segments = 0
                total = 0
                async for line in content:
                    total += len(line)
                    if total > (3_000_000 if action == "voice_turn" else 32_000):
                        raise ValueError("host_response_too_large")
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("host_voice_unavailable")
                    kind = event.get("event")
                    if kind == "result":
                        terminal = validate_result(event.get("result"))
                        break
                    if (kind not in {"first_text", "sentence", "audio", "realtime_response"}
                            or type(event.get("at_ns")) is not int):
                        raise ValueError("host_voice_unavailable")
                    if kind == "realtime_response" and action != "voice_turn":
                        raise ValueError("host_voice_unavailable")
                    if kind == "sentence":
                        sentences += 1
                        text = event.get("text")
                        if (sentences > (3 if action == "voice_turn" else 2) or not is_complete_sentence(text)
                                or len(text) > 120):
                            raise ValueError("host_voice_unavailable")
                    if kind == "audio":
                        audio_segments += 1
                        if (audio_segments > 50 or action != "voice_turn" or not isinstance(event.get("audio"), str)
                                or len(event["audio"]) > 2_666_672 or not isinstance(event.get("text"), str)
                                or len(event["text"]) > 4000):
                            raise ValueError("host_voice_unavailable")
                    if "segment_id" in event and event["segment_id"] not in {f"s{i}" for i in range(1, 65)}:
                        raise ValueError("host_voice_unavailable")
                    await _emit(event)
                if terminal is None:
                    raise ValueError("host_voice_unavailable")
                response = terminal

        payload = response.get("payload") or {}
        if not payload.get("ok"):
            if payload.get("code") in TARGET_CODES:
                raise TargetUnavailable(payload["code"])
            code = payload.get("code")
            raise HostFailure(code if code in HOST_CODES else "host_voice_unavailable", payload.get("reason"),
                              payload.get("failure_detail"),
                              speech_notice=payload.get("error") if action in {"chat_stream", "voice_turn"} else None)
        return payload

    async def _speech_result(self, content, on_pcm):
        from core.control_requests import validate_result

        terminal = None
        seq = samples = total = 0
        async for line in content:
            if terminal is not None or not line.endswith(b"\n"):
                raise ValueError("host_voice_unavailable")
            total += len(line)
            if total > 3_000_000:
                raise ValueError("host_response_too_large")
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("host_voice_unavailable")
            if event.get("event") == "result":
                terminal = validate_result(event.get("result"))
                continue
            encoded = event.get("pcm_b64")
            if (event.get("event") != "speech_pcm" or len(line) > SPEECH_BLOCK_BYTES * 4 // 3 + 512
                    or type(event.get("seq")) is not int or event["seq"] != seq
                    or type(event.get("at_ns")) is not int or not isinstance(encoded, str)
                    or not 0 < len(encoded) <= SPEECH_BLOCK_BYTES * 4 // 3):
                raise ValueError("host_voice_unavailable")
            pcm = base64.b64decode(encoded, validate=True)
            if not 0 < len(pcm) <= SPEECH_BLOCK_BYTES or len(pcm) % 2:
                raise ValueError("host_voice_unavailable")
            samples += len(pcm) // 2
            if samples > SPEECH_MAX_SAMPLES:
                raise ValueError("host_response_too_large")
            await on_pcm(pcm)
            seq += 1
        if terminal is None:
            raise ValueError("host_voice_unavailable")
        payload = terminal.get("payload") or {}
        if payload.get("ok"):
            count = payload.get("total_samples")
            if samples:
                if type(count) is not int or count != samples or "audio" in payload:
                    raise ValueError("host_voice_unavailable")
            elif "total_samples" in payload or not isinstance(payload.get("audio"), str):
                raise ValueError("host_voice_unavailable")
        return terminal

    async def answer(self, conversation_id: str, request_id: str, text: str, *, emit=None) -> str:
        response = await self.call("chat_stream" if emit is not None else "chat", _emit=emit,
                                   conversation_id=conversation_id, request_id=request_id, text=text)
        if response.get("request_id") != request_id:
            raise ValueError("request_mismatch")
        return response.get("text", "")

    async def voice_turn(self, conversation_id: str, request_id: str, audio: str, *, emit) -> dict:
        response = await self.call("voice_turn", _emit=emit, conversation_id=conversation_id,
                                   request_id=request_id, audio=audio)
        if response.get("request_id") != request_id:
            raise ValueError("request_mismatch")
        return response
