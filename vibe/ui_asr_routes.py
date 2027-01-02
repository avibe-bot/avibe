"""ASR (voice transcription/telemetry/consent) and Lark HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from typing import Any

from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


# --- Lark / Feishu ---


async def lark_auth_test():
    from vibe import api

    payload = request.json or {}
    result = await api.lark_auth_test_async(
        payload.get("app_id", ""),
        payload.get("app_secret", ""),
        payload.get("domain", ""),
        proxy_url=payload.get("proxy_url"),
    )
    return jsonify(result)


def lark_chats():
    from vibe import api

    payload = request.json or {}
    return jsonify(
        api.lark_list_chats(
            payload.get("app_id", ""),
            payload.get("app_secret", ""),
            payload.get("domain", ""),
            force=payload.get("force", False) or request.args.get("force") == "1",
            include_not_returned=bool(payload.get("include_not_returned", False)),
        )
    )


def lark_temp_ws_start():
    from vibe import api

    payload = request.json or {}
    return jsonify(
        api.lark_temp_ws_start(
            payload.get("app_id", ""), payload.get("app_secret", ""), payload.get("domain", "")
        )
    )


def lark_temp_ws_stop():
    from vibe import api

    return jsonify(api.lark_temp_ws_stop())


# --- ASR (Voice Transcription, Telemetry, Status, Consent) ---


_MAX_AUDIO_BYTES = 25 * 1024 * 1024


async def asr_transcribe():
    """Transcribe recorded audio (base64 JSON) via the avibe.bot ASR client and
    return the text for the composer to fill in. Reuses ``AudioAsrService`` — the
    same client the IM voice-note path uses — so it needs only a V2Config."""
    import base64
    import tempfile
    import uuid

    from core.audio_asr import (
        AudioAsrEmptyTranscriptError,
        AudioAsrInvalidDictationError,
        AudioAsrProtocolError,
        AudioAsrService,
        AudioAsrTimeoutError,
        AudioAsrUnavailableError,
    )
    from core.services import settings as settings_service
    from modules.im.base import FileAttachment

    ui_server = _ui_server()
    payload = request.json
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("finalize_only", False), bool)
        or any(not isinstance(payload.get(key, ""), str) for key in ("name", "mime", "dictation_id"))
    ):
        return jsonify({"error": "invalid_dictation"}), 422
    finalize_only = payload.get("finalize_only", False)
    data_b64 = payload.get("data") or ""
    raw = b""
    if not finalize_only:
        if not isinstance(data_b64, str) or not data_b64:
            return jsonify({"error": "data is required"}), 400
        if data_b64.startswith("data:") and "," in data_b64:
            data_b64 = data_b64.split(",", 1)[1]
        # Each complete quartet yields three bytes minus the final padding.
        padding = int(data_b64.endswith("=")) + int(data_b64.endswith("=="))
        if len(data_b64) // 4 * 3 - padding > _MAX_AUDIO_BYTES:
            return jsonify({"error": "file_too_large"}), 413
        try:
            raw = await asyncio.to_thread(base64.b64decode, data_b64, validate=True)
        except Exception:
            return jsonify({"error": "invalid base64"}), 400
        if not raw:
            return jsonify({"error": "empty audio"}), 400
        if len(raw) > _MAX_AUDIO_BYTES:
            return jsonify({"error": "file_too_large"}), 413

    name = (payload.get("name") or "voice.webm").strip() or "voice.webm"
    mime = (payload.get("mime") or "audio/webm").strip()

    try:
        config = await asyncio.to_thread(settings_service.load_config)
    except Exception:
        ui_server.logger.warning("asr_transcribe: failed to load config", exc_info=True)
        return jsonify({"error": "config_unavailable"}), 503
    service = AudioAsrService(config)
    if not await asyncio.to_thread(service.is_available):
        return jsonify({"error": "asr_unavailable"}), 400
    consent_user_key = ui_server._voice_consent_user_key()
    if await asyncio.to_thread(ui_server._voice_consent_for, consent_user_key) != "granted":
        return ui_server._voice_consent_required_response()
    audio_asr_config = getattr(config, "audio_asr", None)
    max_file_bytes = getattr(audio_asr_config, "max_file_bytes", None)
    if max_file_bytes is not None and raw and len(raw) > max_file_bytes:
        return jsonify({"error": "file_too_large"}), 413

    dictation_id = payload.get("dictation_id")
    if not isinstance(dictation_id, str) or not dictation_id:
        dictation_id = f"legacy-{uuid.uuid4().hex}"
    sequence = payload.get("sequence", 0)
    overlap_ms = payload.get("overlap_ms", 0)
    final = payload.get("final", True)
    receipts = payload.get("receipts", [])
    before = payload.get("before", "")
    after = payload.get("after", "")
    # Recognition context (the Agent's last reply, the user's previous message); never logged.
    reply = payload.get("reply", "")
    user_previous = payload.get("user_previous", "")
    # Names to hear exactly (the reader's Bots' display names).
    vocabulary = payload.get("vocabulary", [])
    if (
        not isinstance(sequence, int)
        or isinstance(sequence, bool)
        or not isinstance(overlap_ms, int)
        or isinstance(overlap_ms, bool)
        or not isinstance(final, bool)
        or not isinstance(receipts, list)
        or not all(isinstance(receipt, str) for receipt in receipts)
        or not isinstance(before, str)
        or not isinstance(after, str)
        or not isinstance(reply, str)
        or not isinstance(user_previous, str)
        or not isinstance(vocabulary, list)
        or not all(isinstance(word, str) for word in vocabulary)
    ):
        return jsonify({"error": "invalid_dictation"}), 422

    tmp_dir = None
    attachment = None
    try:
        if raw:
            # A cancelled request can remove the directory before a queued write starts.
            tmp_dir = tempfile.TemporaryDirectory(prefix="vibe_asr_")
            tmp_path = Path(tmp_dir.name) / ("voice" + (Path(name).suffix or ".webm"))
            await asyncio.to_thread(tmp_path.write_bytes, raw)
            attachment = FileAttachment(name=name, mimetype=mime, local_path=str(tmp_path), size=len(raw))
        try:
            result = await service.transcribe_voice_segment(
                attachment,
                dictation_id=dictation_id,
                sequence=sequence,
                overlap_ms=overlap_ms,
                final=final,
                finalize_only=finalize_only,
                receipts=receipts,
                before=before,
                after=after,
                reply=reply,
                user_previous=user_previous,
                vocabulary=vocabulary,
                timeout_seconds=155.0,
            )
        except AudioAsrEmptyTranscriptError:
            return jsonify({"error": "transcription_empty"}), 422
        except AudioAsrInvalidDictationError:
            return jsonify({"error": "invalid_dictation"}), 422
        except AudioAsrTimeoutError:
            return jsonify({"error": "transcription_timeout"}), 504
        except AudioAsrUnavailableError:
            return jsonify({"error": "asr_unavailable"}), 503
        except AudioAsrProtocolError:
            return jsonify({"error": "transcription_failed"}), 502
    finally:
        if tmp_dir is not None:
            try:
                await asyncio.to_thread(tmp_dir.cleanup)
            except OSError:
                pass
    return jsonify(result)


# A take's capture trace (`capture_trace`, ui/src/lib/voiceCaptureTrace.ts): states, counts and
# times of each audio graph the take tried. Only these keys and values are kept; nothing that was
# said, and no device label or id.
_VOICE_MIC_RESULTS = {
    "ok",
    "NotAllowedError",
    "NotFoundError",
    "NotReadableError",
    "OverconstrainedError",
    "SecurityError",
    "AbortError",
    "InvalidStateError",
    "TypeError",
    "other",
}
_VOICE_CONTEXT_STATES = {"running", "suspended", "interrupted", "closed", "other"}
_VOICE_TRACK_STATES = {"none", "ended", "live", "live_muted", "live_disabled", "live_muted_disabled"}
_VOICE_AUDIO_SESSION_STATES = {"active", "interrupted", "inactive"}
_VOICE_HOLD_WHY = {"other", "bluetooth", "unknown"}
_VOICE_HOLD_ROUTES = {
    "Speaker",
    "Receiver",
    "Headphones",
    "BluetoothA2DPOutput",
    "BluetoothHFP",
    "BluetoothLE",
    "AirPlay",
    "CarAudio",
    "USBAudio",
    "LineOut",
    "HDMIOutput",
    "none",
    "unknown",
}
_VOICE_INPUT_PORTS = {
    "MicrophoneBuiltIn",
    "MicrophoneWired",
    "BluetoothHFP",
    "USBAudio",
    "CarAudio",
    "LineIn",
    "none",
    "other",
}
_VOICE_HOLD_INTERRUPT_REASONS = {
    "default",
    "app_suspended",
    "mic_muted",
    "route_disconnected",
    "none",
    "other",
}
_VOICE_HOLD_INTERRUPT_RESTARTS = {"helped", "no_audio", "failed"}
_VOICE_HOLD_HAPTICS = {"allowed", "failed", "refused"}
_VOICE_HOLD_INPUT_PORTS = {"built_in", "bluetooth", "wired", "other"}
_VOICE_HOLD_CUE_SOURCES = {"audio", "bluetooth_zeros"}
_VOICE_CAPTURE_ATTEMPT_ENUMS = {
    # "microphone": a fresh microphone, which earlier releases tried; "native": the iOS App
    # recorded the take itself (ui/src/lib/nativeVoiceCapture.ts).
    "kind": {"initial", "start_rebuild", "context", "microphone", "recorder", "native"},
    "mic": _VOICE_MIC_RESULTS,
    "contextState": _VOICE_CONTEXT_STATES,
    "resumedState": _VOICE_CONTEXT_STATES,
    "module": {"prewarmed", "ok", "failed"},
    "trackStart": _VOICE_TRACK_STATES,
    "trackEnd": _VOICE_TRACK_STATES,
    "end": {"rendered", "no_frames", "stalled", "not_running", "stopped", "error"},
    "engine": {"healthy", "stalled", "unknown"},
    # Why the iOS App ended a take it recorded (ios/Avibe/NativeHoldCapture.swift).
    "nativeEnd": {"interrupted", "route", "background", "gone", "replaced", "action_button", "other"},
    # A hold the iOS App recognised itself: whether its microphone opened at touch-down
    # ("early"), was only prepared then ("quiet"), or opened at recognition ("late").
    "hold": {"early", "quiet", "late"},
    # Why the App deferred a hold's microphone until recognition, and the output port when it began.
    "holdWhy": _VOICE_HOLD_WHY,
    "holdRoute": _VOICE_HOLD_ROUTES,
    # The App's closed input port for every take, and raw input before/after a config change.
    "holdInput": _VOICE_HOLD_INPUT_PORTS,
    "holdCfgFrom": _VOICE_INPUT_PORTS,
    "holdCfgTo": _VOICE_INPUT_PORTS,
    # What triggered the live cue, interruption reason/restart outcome, and haptics allowance.
    "holdCueSource": _VOICE_HOLD_CUE_SOURCES,
    "holdInterruptReason": _VOICE_HOLD_INTERRUPT_REASONS,
    "holdInterruptRestart": _VOICE_HOLD_INTERRUPT_RESTARTS,
    "holdHaptics": _VOICE_HOLD_HAPTICS,
}
_VOICE_CAPTURE_ATTEMPT_INTS = {
    "atMs",
    "micMs",
    "resumeMs",
    "sampleRate",
    "moduleMs",
    "chunks",
    "firstFrameMs",
    "levels",
    "clockAdvanceMs",
    "renderCalls",
    "emptyInputs",
    # The App's own timings of a hold it recognised, in ms from touch-down: the cue, the live
    # microphone, its first audio, the page taking the take, the release.
    "holdRecMs",
    "holdLiveMs",
    "holdBufMs",
    "holdAdoptMs",
    "holdUpMs",
    # The App's two durations of any take it records: activating its audio session, and
    # starting the microphone.
    "holdActMs",
    "holdStartMs",
    # When a hold's microphone may start, and how it went: the earliest time in ms after
    # touch-down, how long the touch took to reach the App, when the input was prepared and
    # when it was asked to start (ms from the App's handling of the touch), and the session's
    # category and the engine's set-up durations.
    "holdT",
    "holdDlyMs",
    "holdArmMs",
    "holdBeginMs",
    "holdCatMs",
    "holdPrepMs",
    # The App's counts of the touches on its surfaces that were not holds, since it was
    # installed: those that lifted, those that moved away, those it opened the microphone
    # for, and those it would have with each judged time.
    "holdTaps",
    "holdTapsMoved",
    "holdTapsOpen",
    "holdTapsW50",
    "holdTapsW80",
    "holdTapsW100",
    "holdTapsW120",
    # Of the lifted ones, those whose length the App does not know (their touch was gone
    # when it judged them), and how many of those surely ended before each judged time.
    "holdTapsLost",
    "holdTapsC50",
    "holdTapsC80",
    "holdTapsC100",
    "holdTapsC120",
    # How often the App's engine started again after its configuration changed under the take,
    # when it changed, and the last change's input rate and channels before and after.
    "holdRestarts",
    "holdCfgMs",
    "holdCfgFromHz",
    "holdCfgFromCh",
    "holdCfgToHz",
    "holdCfgToCh",
    # Milliseconds from touch-down to the vibration (`voiceHold` 4).
    "cueMs",
}
_VOICE_RECORDER_TYPES = {"audio/mp4", "audio/webm", "audio/ogg"}
_VOICE_HOLD_SURFACES = {"composer", "bot_avatar", "main_bot_tab"}
_VOICE_HOLD_START_SOURCES = {"mouse_status", "status", "default"}
_VOICE_HOLD_TAP_SUMMARY_INTS = {
    "holdTaps",
    "holdTapsOpen",
    "holdTapsW50",
    "holdTapsW80",
    "holdTapsW100",
    "holdTapsW120",
    "holdTapsMedianMs",
    "holdStartThresholdMs",
}
_VOICE_CAPTURE_MAX_ATTEMPTS = 8
_VOICE_CAPTURE_MAX_STALLED_RATES = 4
_VOICE_CAPTURE_MAX_TRACK_EVENTS = 24


def _hold_start_ms(audio_asr_config: Any, field: str) -> int | None:
    """An ``audio_asr.*_hold_start_ms`` value as ``/api/asr/status`` emits it: a whole number of ms
    from 0 to 500, else null (unset / fallback)."""
    value = getattr(audio_asr_config, field, None)
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 500:
        return value
    return None


def _voice_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10**12


def _sanitize_voice_capture_lists(payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The trace's attempts and microphone events: only their known keys; anything else in them
    is a malformed trace (returned as the invalid field's name)."""
    sanitized: dict[str, Any] = {}
    if "attempts" in payload:
        attempts = payload["attempts"]
        if not isinstance(attempts, list) or len(attempts) > _VOICE_CAPTURE_MAX_ATTEMPTS:
            return {}, "attempts"
        kept = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                return {}, "attempts"
            entry: dict[str, Any] = {}
            for key, allowed in _VOICE_CAPTURE_ATTEMPT_ENUMS.items():
                if key not in attempt:
                    continue
                if not isinstance(attempt[key], str) or attempt[key] not in allowed:
                    return {}, "attempts"
                entry[key] = attempt[key]
            for key in _VOICE_CAPTURE_ATTEMPT_INTS:
                if key not in attempt:
                    continue
                if not _voice_count(attempt[key]):
                    return {}, "attempts"
                entry[key] = attempt[key]
            if "holdCuePeakDbfs" in attempt:
                cue_peak = attempt["holdCuePeakDbfs"]
                if (
                    not isinstance(cue_peak, int)
                    or isinstance(cue_peak, bool)
                    or not -200 <= cue_peak <= 0
                ):
                    return {}, "attempts"
                entry["holdCuePeakDbfs"] = cue_peak
            kept.append(entry)
        sanitized["attempts"] = kept
    if "trackEvents" in payload:
        events = payload["trackEvents"]
        if not isinstance(events, list) or len(events) > _VOICE_CAPTURE_MAX_TRACK_EVENTS:
            return {}, "trackEvents"
        kept_events = []
        for event in events:
            if (
                not isinstance(event, list)
                or len(event) != 2
                or event[0] not in {"mute", "unmute", "ended"}
                or not _voice_count(event[1])
            ):
                return {}, "trackEvents"
            kept_events.append([event[0], event[1]])
        sanitized["trackEvents"] = kept_events
    if "recorderTypes" in payload:
        types = payload["recorderTypes"]
        if (
            not isinstance(types, list)
            or len(types) > len(_VOICE_RECORDER_TYPES)
            or not all(isinstance(value, str) and value in _VOICE_RECORDER_TYPES for value in types)
        ):
            return {}, "recorderTypes"
        sanitized["recorderTypes"] = list(types)
    if "stalledRates" in payload:
        rates = payload["stalledRates"]
        if (
            not isinstance(rates, list)
            or len(rates) > _VOICE_CAPTURE_MAX_STALLED_RATES
            or not all(_voice_count(rate) and 1 <= rate <= 1_000_000 for rate in rates)
        ):
            return {}, "stalledRates"
        sanitized["stalledRates"] = list(rates)
    if "holdTapsBySurface" in payload:
        by_surface = payload["holdTapsBySurface"]
        if not isinstance(by_surface, dict):
            return {}, "holdTapsBySurface"
        kept_surfaces: dict[str, dict[str, Any]] = {}
        for surface_name, summary in by_surface.items():
            if surface_name not in _VOICE_HOLD_SURFACES or not isinstance(summary, dict):
                return {}, "holdTapsBySurface"
            entry: dict[str, Any] = {}
            for key in _VOICE_HOLD_TAP_SUMMARY_INTS:
                if key not in summary:
                    continue
                if not _voice_count(summary[key]):
                    return {}, "holdTapsBySurface"
                entry[key] = summary[key]
            if "holdStartSource" in summary:
                source = summary["holdStartSource"]
                if not isinstance(source, str) or source not in _VOICE_HOLD_START_SOURCES:
                    return {}, "holdTapsBySurface"
                entry["holdStartSource"] = source
            kept_surfaces[surface_name] = entry
        sanitized["holdTapsBySurface"] = kept_surfaces
    return sanitized, None


def asr_telemetry():
    """Persist privacy-safe browser voice metrics in the normal service log."""
    from vibe import __version__

    payload = request.json or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_payload"}), 400

    event = payload.get("event")
    if not isinstance(event, str) or event not in {
        "segment_transcription",
        "dictation_finalized",
        "dictation_inserted",
        # A take the browser's silence gate kept away from recognition: only its length, how
        # many of its loudness readings reached the gate, and its loudest reading.
        "dictation_gated",
        # What a take's microphone and audio graphs did, stage by stage.
        "capture_trace",
    }:
        return jsonify({"error": "invalid_event"}), 400

    enum_fields = {
        "outcome": {
            "success",
            "fallback",
            "cancelled",
            "empty",
            "failed",
            "timeout",
            "too_large",
            "unavailable",
            # How a press-and-hold ended.
            "sent",
            "hold_tap",
            "too_short",
            "no_frames",
            "muted",
            "denied",
            "asking",
            "kept",
            "interrupted",
        },
        "path": {"cloud", "local"},
        "providerStage": {"token", "upload", "refresh", "response", "finalization"},
        "browserFamily": {"chrome", "firefox", "edge", "safari", "other", "unknown"},
        "entry": {"tap", "hold", "show_page"},
        "captureClass": {"no_microphone", "no_frames", "muted", "silence", "sound", "recorded"},
        "interruptReason": {"dropped", "failed", "system", "send-failed", "mic-interrupted"},
        "surface": {"app_shell", "standalone", "mobile_browser", "desktop_browser"},
        "origin": {"loopback", "https", "http", "other"},
        "stop": {"finish", "hidden", "abort", "error"},
        "mic": _VOICE_MIC_RESULTS,
        "prewarm": {"reused", "none"},
        "prewarmDrop": {"hidden", "state", "constructor", "module_failed", "stalled", "rate"},
        "fallback": {"recorder"},
        "fallbackLevel": {"L1", "L0", "L4"},
        "recorderType": _VOICE_RECORDER_TYPES,
        "audioSession": {"auto", "playback", "transient", "transient-solo", "ambient", "play-and-record"},
        "audioSessionState": _VOICE_AUDIO_SESSION_STATES,
        "audioSessionStateEnd": _VOICE_AUDIO_SESSION_STATES,
        # In the iOS App, why a hold's press was not followed by the App
        # (ui/src/lib/nativeVoiceHold.ts, `holdMissReason`).
        "holdMiss": {
            "off",
            "viewport",
            "unlisted",
            "closed",
            "hidden",
            "covered",
            "limit",
            "pending",
            "refused",
            "outside",
            "failed",
            "gone",
            "unanswered",
        },
        # On a page press-and-hold, which surface produced the trace or click batch, and where
        # the applied hold-start threshold came from.
        "holdSurface": _VOICE_HOLD_SURFACES,
        "holdStartSource": _VOICE_HOLD_START_SOURCES,
        "realtimeError": {
            "realtime_timeout",
            "realtime_closed",
            "realtime_socket_error",
            "upstream_timeout",
            "upstream_finish_timeout",
            "upstream_buffer_overflow",
            "upstream_unavailable",
            "upstream_closed",
            "client_idle_timeout",
            "client_start_timeout",
            "finish_hedged",
            "liveness_timeout",
            "queue_overflow",
            "empty",
            "cloud_unavailable",
            "other",
        },
    }
    outcome = payload.get("outcome")
    if not isinstance(outcome, str) or outcome not in enum_fields["outcome"]:
        return jsonify({"error": "invalid_outcome"}), 400

    sanitized: dict[str, Any] = {
        "release": __version__,
        "event": event,
        "outcome": outcome,
    }
    dictation_id = payload.get("dictationId")
    if dictation_id is not None:
        if not isinstance(dictation_id, str) or not re.fullmatch(
            r"[a-z0-9_-]{1,80}",
            dictation_id,
            flags=re.IGNORECASE,
        ):
            return jsonify({"error": "invalid_field", "field": "dictationId"}), 400
        sanitized["dictationId"] = dictation_id

    for key, allowed_values in enum_fields.items():
        if key == "outcome" or key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, str) or value not in allowed_values:
            return jsonify({"error": "invalid_field", "field": key}), 400
        sanitized[key] = value

    mime_type = payload.get("mimeType")
    if mime_type is not None:
        if not isinstance(mime_type, str) or not re.fullmatch(
            r"(?:audio|video)/[a-z0-9][a-z0-9.+_-]{0,63}",
            mime_type,
            flags=re.IGNORECASE,
        ):
            return jsonify({"error": "invalid_field", "field": "mimeType"}), 400
        sanitized["mimeType"] = mime_type.lower()

    integer_fields = {
        "sizeBytes",
        "durationMs",
        "elapsedMs",
        "attemptCount",
        "segmentCount",
        "failedSegmentCount",
        "backlogAtStop",
        "totalDurationMs",
        "stopToInsertionMs",
        "firstPreviewMs",
        "legacyFirstPreviewMs",
        "firstSpeechMs",
        "stopToFinalMs",
        "asrFinishMs",
        "cleanupMs",
        "wsOpenMs",
        "readyMs",
        "voicedReadings",
        "micMs",
        "pressMs",
        "audioInputCount",
        "totalMs",
        "pageAgeMs",
        "hiddenCount",
        "sinceHiddenMs",
        "prewarmAgeMs",
        "chunks",
        "levels",
        "preferredRate",
        "contextSampleRate",
        "recorderChunks",
        "recorderBytes",
        "decodedSegments",
        "fileSegments",
        # On a page press-and-hold (Chrome, Desktop App), the applied hold-start threshold and
        # aggregate stats of presses lifted before hold recognition since the last trace.
        "holdStartThresholdMs",
        "holdTaps",
        "holdTapsOpen",
        "holdTapsW50",
        "holdTapsW80",
        "holdTapsW100",
        "holdTapsW120",
        "holdTapsMedianMs",
    }
    for key in integer_fields:
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10**12:
            return jsonify({"error": "invalid_field", "field": key}), 400
        sanitized[key] = value

    # Accept legacy `tokenMs` from clients without changing their wire contract,
    # but persist it under `mintMs` so the log redactor never treats the key as
    # a credential and truncates the JSON line.
    for key in ("tokenMs", "mintMs"):
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10**12:
            return jsonify({"error": "invalid_field", "field": key}), 400
        sanitized["mintMs"] = value

    if "peakDbfs" in payload:
        peak_dbfs = payload["peakDbfs"]
        if (
            not isinstance(peak_dbfs, int)
            or isinstance(peak_dbfs, bool)
            or not -200 <= peak_dbfs <= 0
        ):
            return jsonify({"error": "invalid_field", "field": "peakDbfs"}), 400
        sanitized["peakDbfs"] = peak_dbfs

    if "httpStatus" in payload:
        http_status = payload["httpStatus"]
        if (
            not isinstance(http_status, int)
            or isinstance(http_status, bool)
            or not 100 <= http_status <= 599
        ):
            return jsonify({"error": "invalid_field", "field": "httpStatus"}), 400
        sanitized["httpStatus"] = http_status

    if "retry" in payload:
        if not isinstance(payload["retry"], bool):
            return jsonify({"error": "invalid_field", "field": "retry"}), 400
        sanitized["retry"] = payload["retry"]

    if "realtime" in payload:
        if not isinstance(payload["realtime"], bool):
            return jsonify({"error": "invalid_field", "field": "realtime"}), 400
        sanitized["realtime"] = payload["realtime"]

    if "realtimeHedged" in payload:
        if not isinstance(payload["realtimeHedged"], bool):
            return jsonify({"error": "invalid_field", "field": "realtimeHedged"}), 400
        sanitized["realtimeHedged"] = payload["realtimeHedged"]

    if "pageStalled" in payload:
        if not isinstance(payload["pageStalled"], bool):
            return jsonify({"error": "invalid_field", "field": "pageStalled"}), 400
        sanitized["pageStalled"] = payload["pageStalled"]

    capture_lists, invalid = _sanitize_voice_capture_lists(payload)
    if invalid:
        return jsonify({"error": "invalid_field", "field": invalid}), 400
    sanitized.update(capture_lists)

    _ui_server().logger.info(
        "voice_reliability %s",
        json.dumps(sanitized, sort_keys=True, separators=(",", ":")),
    )
    return jsonify({"ok": True})


def asr_status():
    """Whether voice transcription is available (Vibe Cloud paired + enabled) so
    the composer can show/hide the mic button instead of guessing."""
    from core import read_aloud
    from core.audio_asr import AudioAsrService
    from core.services import settings as settings_service
    from storage import message_deliveries

    ui_server = _ui_server()
    try:
        config = settings_service.load_config()
        audio_asr_config = getattr(config, "audio_asr", None)
        max_file_bytes = getattr(audio_asr_config, "max_file_bytes", None)
        if not isinstance(max_file_bytes, int) or max_file_bytes <= 0:
            max_file_bytes = None
        available = bool(AudioAsrService(config).is_available())
        # Browser capture uses 16 kHz mono 16-bit PCM. Smaller limits would
        # create sub-five-second segments and an impractical ASR request rate.
        min_browser_wav_bytes = 44 + (16_000 * 2 * 5)
        if max_file_bytes is not None and max_file_bytes < min_browser_wav_bytes:
            available = False
        return jsonify(
            {
                "available": available,
                "max_file_bytes": max_file_bytes,
                # This account's answer to the voice disclosure: "granted",
                # "declined", or null when it has not been asked.
                "consent": ui_server._voice_consent_for(ui_server._voice_consent_user_key()),
                # Whether a partner's message can be read aloud here (``core/read_aloud.py``), under the same answer.
                "read_aloud": read_aloud.offers(config),
                # Whether, in the iOS App, the App recognises holds and records
                # every take (``audio_asr.app_hold``); false is the off switch.
                "app_hold": getattr(audio_asr_config, "app_hold", True) is not False,
                # Whether a touch on the main Bot's button opens the microphone
                # there at once (``audio_asr.app_hold_main_at_touch``); false
                # makes that button open it when the hold is recognised.
                "app_hold_main_at_touch": getattr(audio_asr_config, "app_hold_main_at_touch", True) is not False,
                # The earliest a hold's microphone may start in the App, in ms
                # after touch-down (``audio_asr.app_hold_start_ms``); null: the
                # page's default. A value out of 0..500 is said as null.
                "app_hold_start_ms": _hold_start_ms(audio_asr_config, "app_hold_start_ms"),
                # The earliest a mouse hold's microphone may start in the browser
                # or Desktop App, in ms after press-down
                # (``audio_asr.mouse_hold_start_ms``); null: fall back to
                # ``app_hold_start_ms`` (or default). Out of 0..500 is null.
                "mouse_hold_start_ms": _hold_start_ms(audio_asr_config, "mouse_hold_start_ms"),
                # Whether the App may activate its audio session before the
                # microphone starts (``audio_asr.app_hold_prepare_at_touch``).
                "app_hold_prepare_at_touch": getattr(audio_asr_config, "app_hold_prepare_at_touch", True) is not False,
                # How long a message's ``metadata.client_message_id`` names one
                # send (storage/message_deliveries.py): the iOS App repeats a
                # voice message whose answer it lost within it, never after.
                "client_message_id_hours": message_deliveries.COMPOSER_DEDUPE_HOURS,
            }
        )
    except Exception:
        return jsonify({"available": False, "max_file_bytes": None, "consent": None})


def asr_consent():
    """Record this account's answer to the voice disclosure (core/voice_consent.py)."""
    from core.voice_consent import set_voice_consent

    payload = request.json
    choice = payload.get("choice") if isinstance(payload, dict) else None
    if choice not in ("granted", "declined"):
        return jsonify({"ok": False, "error": "invalid_choice"}), 400
    user_key = _ui_server()._voice_consent_user_key()
    if user_key is None:
        return jsonify({"ok": False, "error": "remote_access_login_required"}), 401
    set_voice_consent(user_key, choice)
    from vibe.sse_broker import broker

    # The account's other tabs and devices re-read the answer: a "no" stops their sends at once.
    broker.publish("voice.consent.updated", {"user_key": user_key})
    return jsonify({"ok": True, "consent": choice})


def register_asr_routes(app) -> None:
    app.route("/api/lark/auth_test", methods=["POST"])(lark_auth_test)
    app.route("/api/lark/chats", methods=["POST"])(lark_chats)
    app.route("/api/lark/temp_ws/start", methods=["POST"])(lark_temp_ws_start)
    app.route("/api/lark/temp_ws/stop", methods=["POST"])(lark_temp_ws_stop)

    app.route("/api/asr/transcribe", methods=["POST"])(asr_transcribe)
    app.route("/api/asr/telemetry", methods=["POST"])(asr_telemetry)
    app.route("/api/asr/status", methods=["GET"])(asr_status)
    app.route("/api/asr/consent", methods=["PUT"])(asr_consent)
