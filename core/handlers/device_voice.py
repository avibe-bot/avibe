"""Narrow local-device host boundary. No device or codec dependency in Avibe."""

from __future__ import annotations

import asyncio
import base64
import binascii
from html.parser import HTMLParser
import io
import json
import re
import time
from typing import Callable
from urllib.parse import urlsplit
import wave

import aiohttp
from markdown_it import MarkdownIt

from core import speech_stream
from core.control_requests import ControlRequest, failure, result
from core.handlers import device_prompt_cache as cache

MAX_AUDIO_BYTES = 2_000_000
MAX_SPEECH_CHARS = 120
MAX_VOICE_ERROR_BYTES = 1024
VOICE_ERROR_READ_SECONDS = 1
SPEECH_PROFILE = "avibe-speech-v1"
SPEECH_PCM_BLOCK_BYTES = 9600
SPEECH_PCM_SAMPLES = 24000 * 30
SPEECH_EVENT_BYTES = SPEECH_PCM_BLOCK_BYTES * 4 // 3 + 512
VOICE_SERVICE_MESSAGES = {
    "voice_not_configured": "voiceNotConfigured",
    "voice_quota_exhausted": "voiceQuotaExhausted",
}


VOICE_FAILURE_REASONS = {
    "voice_unavailable": "voice_unavailable", "voice_upstream_unavailable": "voice_upstream_unavailable",
    "voice_response_too_large": "voice_response_too_large", "audio_too_large": "audio_too_large",
    "invalid_speech": "invalid_speech", "speech_withheld": "speech_withheld", "invalid_device_id": "invalid_device_id",
    "audio_too_long": "audio_too_long",
    "device_realtime_unavailable": "voice_upstream_unavailable",
    "device_chat_tools_forbidden": "chat_failed",
    "device_chat_unavailable": "chat_failed", "device_chat_not_active": "chat_failed", "device_chat_closed": "chat_failed",
}


class VoiceUpstreamFailure(ValueError):
    """Only fixed reasons and bounded diagnostics cross the private IPC boundary."""

    def __init__(self, detail: int | str, *, reason: str = "voice_upstream_unavailable"):
        super().__init__(reason)
        self.detail = detail


class SpeechPCMOverage(VoiceUpstreamFailure):
    """Ordered, decoded samples exceeded the playback budget."""

    def __init__(self):
        super().__init__("protocol", reason="audio_too_long")


def _failure(controller, code: str, key: str) -> dict:
    from vibe.i18n import t

    language = getattr(getattr(controller, "config", None), "language", "en")
    return failure(code, t("device." + key, language))


async def _cloud_audio_failure(response: aiohttp.ClientResponse, action: str) -> VoiceUpstreamFailure:
    status = response.status
    generic = VoiceUpstreamFailure(status)
    if status not in (503, 429) or response.content_type != "application/json":
        return generic
    if response.content_length is not None and response.content_length > MAX_VOICE_ERROR_BYTES:
        return generic
    async def read_body():
        data = bytearray()
        async for chunk in response.content.iter_chunked(MAX_VOICE_ERROR_BYTES):
            if len(data) + len(chunk) > MAX_VOICE_ERROR_BYTES:
                return None
            data.extend(chunk)
        return data

    # The status is already known. A slow or broken body cannot replace it
    # with a network error or consume the remaining turn budget.
    try:
        data = await asyncio.wait_for(read_body(), VOICE_ERROR_READ_SECONDS)
    except (asyncio.TimeoutError, aiohttp.ClientError):
        return generic
    if data is None:
        return generic
    try:
        # Only a two-field object can match. Repeated keys cannot replace a field.
        body = json.loads(data.decode("utf-8"), object_pairs_hook=lambda pairs: dict(pairs) if len(pairs) == 2 else None)
    except (ValueError, RecursionError):
        return generic
    if status == 429 and body == {"error": "model_quota_exhausted", "code": "model_quota_exhausted"}:
        return VoiceUpstreamFailure(status, reason="voice_quota_exhausted")
    missing = {"transcribe": "asr_not_configured", "speech": "tts_not_configured"}.get(action)
    if status == 503 and missing and body == {"error": missing, "code": "model_service_not_configured"}:
        return VoiceUpstreamFailure(status, reason="voice_not_configured")
    return generic


def _voice_failure(controller, action: str, error: Exception) -> dict:
    reason = VOICE_FAILURE_REASONS.get(str(error)) if isinstance(error, ValueError) else None
    if (isinstance(error, VoiceUpstreamFailure) and action in {"transcribe", "speech", "speech_stream"}
            and str(error) in VOICE_SERVICE_MESSAGES):
        reason = str(error)
    response = _failure(controller, "device_voice_unavailable", VOICE_SERVICE_MESSAGES.get(reason, "unavailable"))
    if reason:
        response["payload"]["reason"] = reason
    if isinstance(error, VoiceUpstreamFailure) and action in {"voice_turn", "transcribe", "speech_stream"}:
        response["payload"]["failure_detail"] = error.detail
    return response


def speech_prose(text: str) -> str:
    """Project complete plain prose without code, HTML or addresses."""
    return " ".join(" ".join(prose_blocks(text)).split())


#: A name or a command inside a sentence, short enough to be said; anything like a program is not.
_SAYABLE_CODE = re.compile(r"[^{}<>$|\\=;@]{1,40}")
#: An address and no more than the address, whatever stands right beside it: ``请看https://…，谢谢``, ``See(https://…)``.
_REST = r"""[^\s\u2e80-\uffff<>"'()\[\]{},;]*[^\s\u2e80-\uffff<>"'()\[\]{},;.:!?]"""
_ADDRESS = re.compile(
    rf"(?<![\w+.-])(?:[a-z][a-z0-9+.-]*://{_REST}|www\.{_REST}|(?:mailto:)?[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    rf"|(?:[\w-]+\.)+(?:com|org|net|io|ai|dev|app|bot|cn|co|me|edu|gov)/(?:{_REST})?)", re.ASCII | re.IGNORECASE)


def prose_blocks(text: str, *, whole: bool = False) -> list[str]:
    """The paragraphs, headings and list items that can be spoken, each on its own, without tables, code and addresses.

    A spoken answer ends at the first rule and leaves out words set as code. ``whole`` is for a message read from
    beginning to end and loses none of its words: it goes on after a rule, an HTML tag or a lone backtick, says a short name
    set as code, and of an address leaves out no more than the address. A bare name like ``avibe.bot`` is a word there.
    """
    class HTMLScope(HTMLParser):
        """Track HTML across inline tokens/paragraphs without rendering it."""

        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.tags: list[str] = []
            self.invalid = False

        def handle_starttag(self, tag, attrs):
            if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                           "link", "meta", "param", "source", "track", "wbr"}:
                self.tags.append(tag)

        def handle_endtag(self, tag):
            if not self.tags or self.tags[-1] != tag:
                self.invalid = True
            else:
                self.tags.pop()

        def handle_startendtag(self, tag, attrs):
            pass

    def without_addresses(value: str) -> str:
        # CommonMark recognizes angle-bracket autolinks, not bare addresses.
        # Filter only text leaves here; Markdown structure is already parsed.
        if whole:
            return _ADDRESS.sub("", value)
        for word in value.split():
            candidate = word.strip(".,;:!?。！？，、()[]{}<>\"'")
            address = "://" in candidate or "@" in candidate or candidate.casefold().startswith(("//", "www.", "mailto:"))
            if not address:
                try:
                    host = urlsplit("//" + candidate).hostname or ""
                except ValueError:
                    host = ""
                labels = host.split(".")
                address = (len(labels) > 1 and len(labels[-1]) >= 2 and labels[-1].isalpha()
                           and all(label and all(c.isalnum() or c == "-" for c in label) for label in labels))
            if address:
                value = value.replace(word, "")
        return value

    text = re.sub(r"<silent>.*?</silent>", "", text, flags=re.S)
    html = HTMLScope()
    parents: list[str] = []
    prose: list[str] = []
    allowed = {"paragraph_open", "heading_open", "bullet_list_open", "ordered_list_open",
               "list_item_open", "blockquote_open"}
    for token in MarkdownIt("commonmark").enable("table").parse(text):
        if token.type == "hr" and not whole:
            break
        if token.nesting == 1:
            parents.append(token.type)
        elif token.nesting == -1:
            parents.pop()
        elif token.type == "html_block":
            if not whole:
                html.feed(token.content)
        elif token.type == "inline" and parents and all(parent in allowed for parent in parents):
            # CommonMark treats an indented continuation without a blank line as
            # prose. Withhold that ambiguous paragraph instead of speaking code.
            ambiguous_indent = not whole and any(line.startswith("    ") for line in token.content.expandtabs(4).splitlines())
            parts: list[str] = []
            autolink = False
            for child in token.children or []:
                if child.type == "html_inline":
                    if not whole:
                        html.feed(child.content)
                elif child.type == "link_open":
                    autolink = child.markup == "autolink"
                elif child.type == "link_close":
                    autolink = False
                elif not html.tags and not html.invalid and not autolink:
                    if child.type == "text":
                        # An unmatched backtick is a CommonMark text token. The
                        # remainder is withheld, including subsequent emphasis.
                        prefix, marker, _ = child.content.partition("`")
                        parts.append(without_addresses(child.content.replace("`", " ") if whole else prefix))
                        if marker and not whole:
                            break
                    elif whole and child.type == "code_inline" and _SAYABLE_CODE.fullmatch(child.content) and "://" not in child.content:
                        parts.append(child.content)
                    elif child.type in {"softbreak", "hardbreak", "code_inline", "image"}:
                        parts.append(" ")
            if not html.tags and not html.invalid and not ambiguous_indent:
                prose.append("".join(parts))
    return prose


def speech_projection(text: str) -> str:
    """Speak up to two complete plain sentences; never synthesize code/URLs."""
    text = speech_prose(text)
    sentences = re.findall(r"[^。！？.!?]+[。！？.!?]", text)
    chosen: list[str] = []
    for sentence in sentences[:2]:
        if len("".join(chosen) + sentence) > MAX_SPEECH_CHARS:
            break
        chosen.append(sentence)
    return "".join(chosen).strip()


class SentenceProjection:
    """Emit a stable plain-prose prefix; defer structured text to final projection."""

    def __init__(self):
        self.buffer = ""
        self.sent = ""
        self.count = 0

    def feed(self, delta: str) -> list[str]:
        self.buffer += delta
        if len(self.buffer) > 8000:
            raise ValueError("invalid_speech")
        # A period may belong to an address/decimal; newlines or Markdown may
        # change a paragraph's meaning. Only unambiguous plain prose goes early.
        if any(not (c.isalnum() or c in " ,，、（）()。！？!?") for c in self.buffer):
            return []
        return self._take(speech_projection(self.buffer))

    def finish(self, answer: str) -> list[str]:
        return self._take(speech_projection(answer))

    def _take(self, projected: str) -> list[str]:
        if not projected.startswith(self.sent):
            raise ValueError("speech_withheld")
        remaining = projected[len(self.sent):]
        sentences = re.findall(r"[^。！？.!?]+[。！？.!?]", remaining)
        self.count += len(sentences)
        if self.count > 2 or len(projected) > MAX_SPEECH_CHARS:
            raise ValueError("invalid_speech")
        self.sent = projected
        return sentences


async def stream_answer(chat, args: dict, emit, *, generate=None) -> str:
    """Only projected complete sentences and numeric timing cross private IPC."""
    projection = SentenceProjection()
    first_text = True

    async def sentences(values):
        for sentence in values:
            await emit({"event": "sentence", "text": sentence, "at_ns": time.monotonic_ns()})

    async def on_text(delta):
        nonlocal first_text
        if first_text:
            first_text = False
            await emit({"event": "first_text", "at_ns": time.monotonic_ns()})
        await sentences(projection.feed(delta))

    # Preserve the existing handoff before any sentence is emitted. A late tool
    # call cannot append a fallback sentence to already-started speech.
    from core.handlers.device_chat import ToolsForbidden

    try:
        answer = (await generate(on_text) if generate is not None else
                  await chat.answer(args["conversation_id"], args["request_id"], args["text"], on_text=on_text))
    except ToolsForbidden:
        if projection.count:
            raise
        from vibe.i18n import t

        answer = t("device.chatOnly", getattr(chat.controller.config, "language", "en"))
    if first_text:  # Some adapters only supply final text.
        await emit({"event": "first_text", "at_ns": time.monotonic_ns()})
    await sentences(projection.finish(answer))
    if not projection.sent:
        raise ValueError("speech_withheld")
    return answer


def _wav(data: bytes, *, input_audio: bool) -> None:
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            if (
                audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
                or audio.getframerate() != (16000 if input_audio else 24000)
                or not 0 < audio.getnframes() <= audio.getframerate() * (25 if input_audio else 40)
                or len(audio.readframes(audio.getnframes())) != audio.getnframes() * 2
            ):
                raise ValueError("invalid_audio")
    except (wave.Error, EOFError) as exc:
        raise ValueError("invalid_audio") from exc


async def _speech_events(content):
    """Bound a complete SSE record across arbitrary HTTP reads."""
    pending = bytearray()
    fields = {}
    size = 0
    async for chunk in content.iter_chunked(4096):
        lines = chunk.split(b"\n")
        for piece in lines[:-1]:
            pending.extend(piece)
            size += len(pending) + 1
            if size > SPEECH_EVENT_BYTES:
                raise VoiceUpstreamFailure("protocol")
            line = bytes(pending).removesuffix(b"\r")
            pending.clear()
            if not line:
                if fields:
                    if fields.keys() != {b"event", b"data"}:
                        raise VoiceUpstreamFailure("protocol")
                    yield fields[b"event"], fields[b"data"]
                    fields.clear()
                size = 0
            elif not line.startswith(b":"):
                key, sep, value = line.partition(b":")
                if not sep or key not in {b"event", b"data"} or key in fields:
                    raise VoiceUpstreamFailure("protocol")
                fields[key] = value.removeprefix(b" ")
        pending.extend(lines[-1])
        if size + len(pending) > SPEECH_EVENT_BYTES:
            raise VoiceUpstreamFailure("protocol")
    if pending or fields:
        raise VoiceUpstreamFailure("protocol")


def _speech_data(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate_key")
    return data


async def _read_speech_pcm(content, on_pcm):
    samples = seq = 0
    complete = False
    async for kind, raw in _speech_events(content):
        if complete:
            raise VoiceUpstreamFailure("protocol")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_speech_data)
        except (ValueError, RecursionError):
            raise VoiceUpstreamFailure("protocol") from None
        if not isinstance(data, dict):
            raise VoiceUpstreamFailure("protocol")
        if kind == b"audio" and data.keys() == {"seq", "pcm_b64"}:
            encoded = data["pcm_b64"]
            if (type(data["seq"]) is not int or data["seq"] != seq or not isinstance(encoded, str)
                    or not 0 < len(encoded) <= SPEECH_PCM_BLOCK_BYTES * 4 // 3):
                raise VoiceUpstreamFailure("protocol")
            try:
                pcm = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise VoiceUpstreamFailure("protocol") from None
            if not 0 < len(pcm) <= SPEECH_PCM_BLOCK_BYTES or len(pcm) % 2:
                raise VoiceUpstreamFailure("protocol")
            samples += len(pcm) // 2
            if samples > SPEECH_PCM_SAMPLES:
                raise SpeechPCMOverage()
            await on_pcm(pcm)
            seq += 1
        elif kind == b"done" and data.keys() == {"total_samples"}:
            count = data["total_samples"]
            if type(count) is not int or count != samples or not samples:
                raise VoiceUpstreamFailure("protocol")
            complete = True
        elif kind == b"abort" and data.keys() == {"code"} and data["code"] == "revoked":
            raise VoiceUpstreamFailure("protocol", reason="speech_withheld")
        elif kind == b"abort" and data.keys() == {"code"} and data["code"] == "upstream_error":
            raise VoiceUpstreamFailure("upstream")
        else:
            raise VoiceUpstreamFailure("protocol")
    if not complete:
        raise VoiceUpstreamFailure("protocol")
    return {"total_samples": samples}


async def cloud_audio(config, action: str, value: str, *, voice: str | None = None, use: str | None = None,
                      mp3: bool = False, prompt_key: str | None = None, runtime=None,
                      on_sound: Callable[[bytes], None] | None = None, on_pcm=None,
                      lines: aiohttp.TCPConnector | None = None) -> dict:
    """Host-only paired-instance proxy. No credentials or upstream bodies escape.

    ``voice`` is whose voice reads ``value`` aloud (``core.bots.bot_voice``); without one, or where the
    configured model has no such voice, the cloud's configured voice speaks. ``use`` says what the speech is for where
    the cloud holds that to a share of the month's limit; one that does not know it ignores it. ``mp3`` asks for speech as
    MP3, which the answer's ``type`` then names; a cloud or a model that cannot give it answers with WAV as ever.
    ``on_sound``, with ``mp3``, gets the sound while it is being made, where the cloud sends it so; the answer is the same,
    and what fails after the first sound was paid for and is not asked again. ``lines`` holds a line that is open already
    (``core.cloud_line``); without it the call opens its own.

    ``on_pcm`` opts managed speech into v1. It receives validated PCM with
    backpressure. A legacy server can return its complete WAV on the same POST.
    """
    from core.audio_asr import AudioAsrService

    if on_pcm is not None and (action != "speech" or mp3):
        raise ValueError("invalid_speech")
    asr = AudioAsrService(config)
    if runtime is None:
        runtime = await asr.runtime_config(require_asr=action == "transcribe")
    if runtime is None:
        raise ValueError("voice_unavailable")
    if action == "transcribe":
        if len(value) > (MAX_AUDIO_BYTES * 4 // 3 + 4):
            raise ValueError("audio_too_large")
        try:
            audio = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("invalid_audio") from exc
        _wav(audio, input_audio=True)
        body = aiohttp.FormData()
        body.add_field("model", config.audio_asr.model)
        body.add_field("response_format", "json")
        body.add_field("file", audio, filename="utterance.wav", content_type="audio/wav")
        url = asr._endpoint_url(runtime)
        kwargs = {"data": body}
    else:
        if not value.strip() or len(value) > MAX_SPEECH_CHARS:
            raise ValueError("invalid_speech")
        url = runtime.base_url.rstrip("/") + "/v1/audio/speech"
        kwargs = {"json": {"text": value, **({"voice": voice} if voice else {})}}
    headers = {
        "X-Vibe-Instance-Id": runtime.instance_id,
        "X-Vibe-Device-Secret": runtime.device_secret,
        **({"X-Avibe-Speech-Use": use} if use else {}),
        **({"Accept": "audio/mpeg"} if mp3 else {}),
        **({"X-Avibe-Speech-Stream": "1"} if on_pcm is not None or (mp3 and on_sound) else {}),
    }
    until = time.monotonic() + 60
    cached = None
    # Only the default WAV path may reuse a managed fixed prompt, even if
    # an opted-in stream or MP3 request receives WAV from an older service.
    if action != "speech" or use is not None or mp3 or on_pcm is not None:
        prompt_key = None
    if prompt_key:
        cached = await cache.load(prompt_key)
        if cached:
            try:
                _wav(cached[1], input_audio=False)
            except ValueError:
                cached = None
            else:
                headers[cache.HEADER] = cached[0]

    async def ask(client, body):
        left = aiohttp.ClientTimeout(total=max(.001, until - time.monotonic()))
        return await client.post(url, headers=headers, allow_redirects=False, timeout=left, **body)

    try:
        async with aiohttp.ClientSession(connector=lines, connector_owner=lines is None) as client:
            response = await ask(client, kwargs)
            if response.status == 422 and voice and on_pcm is None:
                # A cloud from before the voices refuses the field. Better the cloud's own voice than none.
                response.close()
                headers.pop(cache.HEADER, None)
                cached = prompt_key = None
                response = await ask(client, {"json": {"text": value}})
            async with response:
                validators = response.headers.getall(cache.HEADER, [])
                if (response.status == 204 and cached and validators == [cached[0]]
                        and response.request_info.headers.getall(cache.HEADER, []) == validators
                        and response.headers.get("Content-Length") in (None, "0")
                        and "Transfer-Encoding" not in response.headers and not await response.read()):
                    # No Cloud audio bytes arrived; do not invent a first-byte milestone.
                    return {"audio": base64.b64encode(cached[1]).decode("ascii")}
                if response.status != 200:
                    raise await _cloud_audio_failure(response, action)
                if on_pcm is not None:
                    media = aiohttp.helpers.parse_mimetype(response.headers.get("Content-Type", ""))
                    if (media.type, media.subtype) == ("text", "event-stream") and (
                            media.parameters.getall("profile", []) == [SPEECH_PROFILE]):
                        return await _read_speech_pcm(response.content, on_pcm)
                    if response.content_type != "audio/wav":
                        raise VoiceUpstreamFailure("protocol")
                data = bytearray()
                first_audio_at_ns = None
                streamed = bool(mp3 and on_sound) and response.content_type == speech_stream.CONTENT_TYPE
                async for chunk in speech_stream.sounds(response.content) if streamed else response.content.iter_chunked(16384):
                    if chunk and first_audio_at_ns is None:
                        first_audio_at_ns = time.monotonic_ns()
                    data.extend(chunk)
                    if len(data) > MAX_AUDIO_BYTES:
                        raise ValueError("voice_response_too_large")
                    if streamed:
                        on_sound(chunk)
                if action == "speech":
                    spoken = {"audio": base64.b64encode(data).decode("ascii"), "first_audio_at_ns": first_audio_at_ns}
                    if mp3 and (streamed or response.content_type == "audio/mpeg"):
                        if not data.startswith((b"ID3", b"\xff")):
                            raise ValueError("invalid_audio")
                        return {**spoken, "type": "audio/mpeg"}
                    if response.content_type != "audio/wav":
                        raise ValueError("invalid_audio")
                    _wav(bytes(data), input_audio=False)
                    if prompt_key and len(validators) == 1 and cache.VALIDATOR.fullmatch(validators[0]):
                        await cache.save(prompt_key, validators[0], bytes(data))
                    return spoken
                payload = json.loads(data)
                text = payload.get("text") if isinstance(payload, dict) else None
                if not isinstance(text, str) or len(text) > 4000:
                    raise ValueError("invalid_transcript")
                # An empty transcript is an answer (nothing was said), not a failure: the device
                # turn treats it as not heard and listens again.
                return {"text": text.strip()}
    except asyncio.TimeoutError:
        raise VoiceUpstreamFailure("timeout") from None
    except aiohttp.ClientError:
        raise VoiceUpstreamFailure("network") from None


async def _handle_legacy_device_voice(controller, request: ControlRequest, *, run_sync=asyncio.to_thread, emit=None) -> dict:
    """Trusted private IPC; model execution is always the isolated chat-only path."""
    from core.handlers.device_chat import ChatStreamInterrupted, DeviceChat, ToolsForbidden, TargetBotError
    from vibe import cli

    if request.expired:
        return _failure(controller, "deadline_expired", "expired")
    authority = await run_sync(lambda: cli._cli_invocation_authority(request.caller_env))
    if authority is not None:
        return _failure(controller, "local_device_only", "localOnly")
    args = request.arguments
    action = args.get("action")
    allowed = {
        "status": {"action"},
        "target": {"action", "bot"},
        "transcribe": {"action", "audio"},
        "speech": {"action", "text"},
        "open": {"action", "device_id"},
        "close_device": {"action", "device_id"},
        "close": {"action", "conversation_id"},
        "chat": {"action", "conversation_id", "request_id", "text"},
        "chat_stream": {"action", "conversation_id", "request_id", "text"},
        "voice_turn": {"action", "conversation_id", "request_id", "audio"},
        "device_control": {"action", "conversation_id", "request_id", "text", "output"},
        "playback": {"action", "conversation_id", "request_id", "segment_ids"},
        "history": {"action", "conversation_id"},
    }
    if not isinstance(action, str) or action not in allowed:
        return _failure(controller, "invalid_device_request", "invalidRequest")
    fields = set(args) - ({"bot"} if action == "open" else set())
    if action == "transcribe" and {"conversation_id", "request_id"} <= fields:
        fields = fields - {"conversation_id", "request_id"}
    if fields != allowed[action]:
        return _failure(controller, "invalid_device_request", "invalidRequest")
    if action in {"chat_stream", "voice_turn"} and emit is None:
        return _failure(controller, "invalid_device_request", "invalidRequest")
    try:
        if action == "status":
            from core.audio_asr import AudioAsrService

            chat = getattr(controller, "device_chat", None)
            payload = {"asr_available": await run_sync(AudioAsrService(controller.config).is_available),
                       "tts_available": "requires_cloud_capability", "bot": chat.active.bot_handle if chat and chat.active else None,
                       "execution_policy": "device_voice_chat_v2",
                       "conversation_id": chat.active.id if chat and chat.active else None}
        elif action in {"transcribe", "speech"}:
            value = args["audio" if action == "transcribe" else "text"]
            if not isinstance(value, str):
                raise ValueError("invalid_device_request")
            chat = None
            if action == "transcribe" and "conversation_id" in args:
                chat = getattr(controller, "device_chat", None)
                if chat is None:
                    raise ValueError("device_chat_not_active")
                await chat.start_fallback(args["conversation_id"], args["request_id"])
            payload = await cloud_audio(controller.config, action, value)
            if chat is not None:
                await chat.transcribed(args["conversation_id"], args["request_id"], payload["text"])
        else:
            chat = getattr(controller, "device_chat", None)
            if chat is None:
                chat = DeviceChat(controller)
                controller.device_chat = chat
            if action == "target":
                bot = await chat.target(args["bot"])
                from core.bots import bot_display_name

                payload = {"bot": bot.handle, "display_name": bot_display_name(bot.agent, "en") or bot.handle}
            elif action in {"open", "close_device"}:
                device_id = args["device_id"]
                if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", device_id):
                    raise ValueError("invalid_device_id")
                if action == "open":
                    payload = {"conversation_id": await chat.open(device_id, args.get("bot", "main")),
                               "device_control": True}
                else:
                    await chat.close_device(device_id)
                    payload = {}
            elif action == "close":
                await chat.close(args["conversation_id"])
                payload = {}
            elif action == "history":
                payload = {"transcript": await run_sync(lambda: chat.history(args["conversation_id"]))}
            elif action == "voice_turn":
                # RealtimeSession bounds the Cloud exchange. The listener owns
                # the remaining processing budget and cancels this IPC request
                # on expiry; a slow consultation must not start another answer.
                payload = await chat.voice_turn(
                    args["conversation_id"], args["request_id"], args["audio"], emit)
            elif action == "device_control":
                payload = await chat.device_control(args["conversation_id"], args["request_id"], args["text"], args["output"])
            elif action == "playback":
                await chat.playback(args["conversation_id"], args["request_id"], args["segment_ids"])
                payload = {}
            elif action == "chat_stream":
                async def projected(event):
                    if event["event"] == "sentence":
                        await chat.segment(args["request_id"], event, emit)
                    else:
                        await emit(event)
                await stream_answer(chat, args, projected)
                payload = {"request_id": args["request_id"]}
            else:
                try:
                    answer = await chat.answer(args["conversation_id"], args["request_id"], args["text"])
                except ToolsForbidden:
                    from vibe.i18n import t

                    answer = t("device.chatOnly", getattr(controller.config, "language", "en"))
                speech = speech_projection(answer)
                if not speech:
                    raise ValueError("speech_withheld")
                payload = {"request_id": args["request_id"], "text": speech}
        return result({"ok": True, "kind": "device_voice", **payload})
    except TargetBotError as error:
        response = _failure(controller, error.code, error.code)
        from vibe.i18n import t

        response["payload"]["hint"] = t("device.targetHint", getattr(controller.config, "language", "en"))
        return response
    except ChatStreamInterrupted:
        response = _failure(controller, "device_voice_unavailable", "chatInterrupted")
        response["payload"]["reason"] = "chat_interrupted"
        return response
    except (ValueError, TypeError, OSError, asyncio.TimeoutError) as error:
        # A fixed reason helps tell why a voice step failed; never an upstream body or message.
        return _voice_failure(controller, action, error)


async def handle_device_voice(controller, request: ControlRequest, *, run_sync=asyncio.to_thread, emit=None, peer=None) -> dict:
    """Only a Controller-managed kernel peer may enter the hardware Session path."""
    from core.handlers.device_session import DeviceSessions, POLICY
    from core.surface_v1 import SurfaceError
    from vibe.voicebox_settings import VoiceboxError

    from vibe import cli

    authority = await run_sync(lambda: cli._cli_invocation_authority(request.caller_env))
    if authority is not None:
        return _failure(controller, "local_device_only", "localOnly")
    args = request.arguments
    action = args.get("action")
    # Target diagnostics are used by Owner pairing management, before any listener exists.
    if action == "target":
        from core.bots import bot_display_name
        from core.handlers.device_chat import DeviceChat, TargetBotError
        from vibe.i18n import t

        if request.expired:
            return _failure(controller, "deadline_expired", "expired")
        if set(args) != {"action", "bot"}:
            return _failure(controller, "invalid_device_request", "invalidRequest")
        try:
            # Resolve the existing Bot without installing a legacy conversation
            # owner on a Controller that only serves managed Sessions.
            bot = await DeviceChat(controller).target(args["bot"])
            return result({"ok": True, "kind": "device_voice", "bot": bot.handle,
                           "display_name": bot_display_name(bot.agent, "en") or bot.handle})
        except TargetBotError as error:
            response = _failure(controller, error.code, error.code)
            response["payload"]["hint"] = t("device.targetHint", getattr(controller.config, "language", "en"))
            return response
        except (ValueError, TypeError, OSError, asyncio.TimeoutError):
            return _failure(controller, "device_voice_unavailable", "unavailable")
    if request.expired:
        return _failure(controller, "deadline_expired", "expired")
    sessions = getattr(controller, "device_sessions", None)
    if not isinstance(sessions, DeviceSessions):
        return _failure(controller, "device_voice_unavailable", "unavailable")
    try:
        launch = await run_sync(lambda: sessions.listeners.verify_peer(peer))
        if action == "status" and set(args) == {"action"}:
            from core.audio_asr import AudioAsrService

            payload = {"execution_policy": POLICY,
                       "asr_available": await run_sync(AudioAsrService(controller.config).is_available),
                       "tts_available": "requires_cloud_capability", "idle_link": True}
        elif action == "open":
            payload = await sessions.open(peer, args, launch=launch, deadline=request.deadline)
            payload["speech_stream"] = True
        elif action == "idle_connected" and set(args) == {"action", "conversation_id"}:
            await sessions.idle_connected(peer, args["conversation_id"])
            payload = {}
        elif action == "idle_wait" and set(args) == {"action", "conversation_id"}:
            payload = {"refresh": await sessions.idle_wait(peer, args["conversation_id"])}
        elif action in {"idle_begin", "idle_end"} and set(args) == {"action", "conversation_id"}:
            await sessions.idle_transition(peer, args["conversation_id"], idle=action == "idle_end")
            payload = {}
        elif action == "idle_status" and set(args) == {"action", "conversation_id", "allow_offer"}:
            if type(args["allow_offer"]) is not bool:
                raise ValueError("invalid_device_request")
            payload = await sessions.idle_status(peer, args["conversation_id"], allow_offer=args["allow_offer"])
        elif action == "idle_validate" and set(args) == {"action", "conversation_id", "request_id"}:
            payload = {"valid": await sessions.idle_validate(peer, args["conversation_id"], args["request_id"])}
        elif action == "idle_validate" and set(args) == {"action", "conversation_id", "request_id", "allow_notice"}:
            if type(args["allow_notice"]) is not bool:
                raise ValueError("invalid_device_request")
            payload = await sessions.idle_notify_authorize(peer, args["conversation_id"], args["request_id"],
                                                          args["allow_notice"])
        elif action == "idle_retry" and set(args) == {"action", "conversation_id", "request_id"}:
            payload = {"notify_id": await sessions.idle_retry(peer, args["conversation_id"], args["request_id"])}
        elif action == "idle_release" and set(args) == {"action", "conversation_id", "request_id", "retire"}:
            if type(args["retire"]) is not bool:
                raise ValueError("invalid_device_request")
            await sessions.idle_release(peer, args["conversation_id"], args["request_id"], retire=args["retire"])
            payload = {}
        elif action == "close" and set(args) == {"action", "conversation_id"}:
            await sessions.close(peer, args["conversation_id"])
            payload = {}
        elif action == "close_epoch" and set(args) == {"action", "device_id", "generation", "counter", "epoch", "open_until"}:
            await sessions.close_epoch(peer, args["device_id"], args["generation"], args["counter"],
                                       args["epoch"], args["open_until"], launch=launch)
            payload = {}
        elif action == "close_device" and set(args) == {"action", "device_id"}:
            for cid, conversation in list(sessions.conversations.items()):
                if conversation.epoch is None and conversation.binding.binding_id == args["device_id"]:
                    await sessions.close(peer, cid)
            payload = {}
        elif (action == "transcribe"
              and set(args) in ({"action", "audio", "conversation_id", "request_id"},
                                {"action", "audio", "conversation_id", "request_id", "short_clip"})):
            from core.handlers.device_chat import identifier

            identifier(args["request_id"])
            if type(args.get("short_clip", False)) is not bool:
                raise ValueError("invalid_device_request")
            conversation = sessions._conversation(args["conversation_id"])
            await sessions.check(peer, conversation)
            try:
                payload = await cloud_audio(controller.config, "transcribe", args["audio"])
            except ValueError as error:
                if not args.get("short_clip", False) or str(error) != "voice_upstream_unavailable":
                    raise
                payload = {"text": "", "outcome": "not_heard"}
                if isinstance(error, VoiceUpstreamFailure):
                    payload["failure_detail"] = error.detail
            await sessions.check(peer, conversation)
            conversation.unheard_request = args["request_id"] if not re.sub(r"[\s。！？,.!?，、…]", "", payload["text"]) else None
            if conversation.unheard_request:
                payload = {**payload, "outcome": "not_heard"}
        elif action == "speech" and set(args) == {"action", "text", "prompt_ref"}:
            payload = await sessions.prompt_speech(peer, args["prompt_ref"], args["text"])
        elif action == "speech" and set(args) == {"action", "text"}:
            voice = await run_sync(lambda: sessions.voice(launch))
            payload = await cloud_audio(controller.config, "speech", args["text"], voice=voice)
        elif action == "speech_stream" and emit and set(args) == {
                "action", "conversation_id", "request_id", "segment_id"}:
            text, authorize, overage = await sessions.speech_stream_source(
                peer, args["conversation_id"], args["request_id"], args["segment_id"])
            voice = await run_sync(lambda: sessions.voice(launch))
            seq = 0

            async def on_pcm(pcm):
                nonlocal seq
                await authorize(pcm=True)
                await emit({"event": "speech_pcm", "seq": seq, "pcm_b64": base64.b64encode(pcm).decode("ascii"),
                            "at_ns": time.monotonic_ns()})
                seq += 1

            await authorize()
            try:
                payload = await cloud_audio(controller.config, "speech", text, voice=voice, on_pcm=on_pcm)
            except SpeechPCMOverage:
                await overage()
                raise
            # A complete WAV keeps the original pre-playback overage and revision checks.
            await authorize(current=seq > 0)
        elif action == "device_control" and set(args) == {
                "action", "conversation_id", "request_id", "text", "output"}:
            payload = await sessions.device_control(
                peer, args["conversation_id"], args["request_id"], args["text"], args["output"])
        elif action == "chat_stream" and set(args) == {"action", "conversation_id", "request_id", "text"} and emit:
            payload = await sessions.answer(peer, args["conversation_id"], args["request_id"], args["text"], emit, deadline=request.deadline)
        elif (action == "playback"
              and set(args) in ({"action", "conversation_id", "request_id", "segment_ids"},
                                {"action", "conversation_id", "request_id", "segment_ids", "phase"},
                                {"action", "conversation_id", "request_id", "segment_ids", "phase", "playback_id"})):
            phase = args.get("phase", "drained")
            accepted = await sessions.playback(peer, args["conversation_id"], args["request_id"], args["segment_ids"],
                                    phase=phase, deadline=request.deadline, playback_id=args.get("playback_id"))
            if phase == "started":
                payload = {"check_first_frame": True} if accepted else {}
            else:
                payload = {"result_settled": True} if accepted and args.get("playback_id") is not None else {}
        elif action == "playback_unavailable" and set(args) == {
                "action", "conversation_id", "request_id", "segment_ids", "reason"}:
            await sessions.playback_unavailable(peer, args["conversation_id"], args["request_id"],
                                                args["segment_ids"], args["reason"], deadline=request.deadline)
            payload = {}
        else:
            raise ValueError("invalid_device_request")
        return result({"ok": True, "kind": "device_voice", **payload})
    except (ValueError, TypeError, OSError, asyncio.TimeoutError, VoiceboxError, SurfaceError) as error:
        return _voice_failure(controller, action, error)
