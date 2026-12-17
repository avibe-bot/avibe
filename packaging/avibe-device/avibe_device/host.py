"""The plugin sees only the narrow host proxy, never instance credentials."""
from __future__ import annotations

import asyncio
import os
import json

import aiohttp


TARGET_HINT = "Run vibe device voicebox target --bot <enabled-bot-handle>, then vibe device voicebox doctor. The Bot must use Vibey and have a model."
TARGET_CODES = {"device_target_missing", "device_target_disabled", "device_target_not_bot",
                "device_target_backend", "device_target_model", "device_target_invalid"}


class TargetUnavailable(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


# Fixed failure codes the host may name; anything else stays host_voice_unavailable.
HOST_CODES = {"device_voice_unavailable", "deadline_expired", "invalid_device_request", "local_device_only"}
REASONS = {"voice_unavailable", "voice_upstream_unavailable", "voice_response_too_large", "audio_too_large",
           "invalid_speech", "speech_withheld", "invalid_device_id", "chat_failed"}


class HostFailure(ValueError):
    """A host refusal with a fixed code and, when the host knows it, a fixed reason."""

    def __init__(self, code, reason=None):
        self.code = code
        self.reason = reason if reason in REASONS else None
        super().__init__(code)


class Host:
    async def call(self, action: str, *, _emit=None, **arguments) -> dict:
        from core.control_requests import new_request, validate_result
        from vibe.internal_client import _verified_socket_path, InternalServerUnavailable

        # V1 uses owner-only Unix IPC. Never read the Windows descriptor's broad
        # host bearer credential into an optional plugin.
        if os.name == "nt":
            raise ValueError("unix_host_required")
        request = new_request("device.voice", {"action": action, **arguments})
        writers = set()

        class OwnedRequest(aiohttp.ClientRequest):
            def write_bytes(self, *args, **kwargs):
                # aiohttp creates its own writer task (also on Python 3.10/3.11).
                # Register the actual I/O before handing its awaitable to aiohttp,
                # so cancellation of the caller joins all request publication.
                task = asyncio.create_task(super().write_bytes(*args, **kwargs))
                writers.add(task)

                async def wait():
                    return await task
                return wait()

        try:
            path = await asyncio.to_thread(_verified_socket_path, None)
            async with aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=str(path)),
                request_class=OwnedRequest,
                timeout=aiohttp.ClientTimeout(total=65),
                read_bufsize=3_000_000,
            ) as client:
                async with client.post("http://localhost/internal/control", json=request.to_payload()) as response:
                    if response.status != 200:
                        raise ValueError("host_voice_unavailable")
                    if _emit is None:
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(16384):
                            data.extend(chunk)
                            if len(data) > 3_000_000:
                                raise ValueError("host_response_too_large")
                        response = validate_result(json.loads(data))
                    else:
                        if response.content_type != "application/x-ndjson":
                            raise ValueError("host_voice_unavailable")
                        terminal = None
                        sentences = 0
                        audio_segments = 0
                        total = 0
                        async for line in response.content:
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
                                if (sentences > (3 if action == "voice_turn" else 2) or not isinstance(text, str) or not text.strip()
                                        or len(text) > 120 or text.rstrip()[-1] not in "。！？.!?"):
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

        except (InternalServerUnavailable, aiohttp.ClientError, asyncio.TimeoutError):
            raise ValueError("host_voice_unavailable") from None
        finally:
            for writer in writers:
                if not writer.done():
                    writer.cancel()
            joined = asyncio.gather(*writers, return_exceptions=True)
            cancelled = False
            while not joined.done():
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError:
                    cancelled = True
            joined.result()
            if cancelled:
                raise asyncio.CancelledError
        payload = response.get("payload") or {}
        if not payload.get("ok"):
            if payload.get("code") in TARGET_CODES:
                raise TargetUnavailable(payload["code"])
            code = payload.get("code")
            raise HostFailure(code if code in HOST_CODES else "host_voice_unavailable", payload.get("reason"))
        return payload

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
