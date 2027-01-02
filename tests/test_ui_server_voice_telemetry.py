from __future__ import annotations

import json
import logging

from tests.ui_server_test_helpers import csrf_headers
from vibe.ui_server import app


def test_voice_telemetry_logs_only_allowlisted_metadata(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "segment_transcription",
                "outcome": "success",
                "dictationId": "dictation-123",
                "path": "cloud",
                "providerStage": "response",
                "sizeBytes": 240_000,
                "mimeType": "audio/webm",
                "durationMs": 60_000,
                "elapsedMs": 820,
                "httpStatus": 200,
                "attemptCount": 1,
                "realtime": True,
                "firstPreviewMs": 360,
                "stopToFinalMs": 420,
                "browserFamily": "chrome",
                "transcript": "private words",
                "audio": "private bytes",
                "token": "secret credential",
            },
            headers=csrf_headers(client),
        )

    assert response.status_code == 200
    record = next(record for record in caplog.records if record.message.startswith("voice_reliability "))
    metric = json.loads(record.message.removeprefix("voice_reliability "))
    assert metric["event"] == "segment_transcription"
    assert metric["dictationId"] == "dictation-123"
    assert metric["sizeBytes"] == 240_000
    assert metric["httpStatus"] == 200
    assert metric["realtime"] is True
    assert metric["firstPreviewMs"] == 360
    assert metric["stopToFinalMs"] == 420
    assert metric["release"]
    assert "transcript" not in metric
    assert "audio" not in metric
    assert "token" not in metric
    assert "private" not in record.message
    assert "secret" not in record.message


def test_voice_telemetry_rejects_unknown_events():
    client = app.test_client()
    response = client.post(
        "/api/asr/telemetry",
        json={"event": "audio_contents", "outcome": "success"},
        headers=csrf_headers(client),
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_event"}


def test_voice_telemetry_accepts_insertion_timing(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "dictation_inserted",
                "outcome": "success",
                "providerStage": "finalization",
                "attemptCount": 1,
                "stopToInsertionMs": 820,
            },
            headers=csrf_headers(client),
        )

    assert response.status_code == 200
    record = next(record for record in caplog.records if record.message.startswith("voice_reliability "))
    metric = json.loads(record.message.removeprefix("voice_reliability "))
    assert metric["event"] == "dictation_inserted"
    assert metric["stopToInsertionMs"] == 820


def test_voice_telemetry_rejects_unknown_outcomes():
    client = app.test_client()
    for outcome in ("sort-of-worked", ["success"]):
        response = client.post(
            "/api/asr/telemetry",
            json={"event": "segment_transcription", "outcome": outcome},
            headers=csrf_headers(client),
        )

        assert response.status_code == 400
        assert response.get_json() == {"error": "invalid_outcome"}


def test_voice_telemetry_rejects_fractional_counts():
    client = app.test_client()
    response = client.post(
        "/api/asr/telemetry",
        json={
            "event": "dictation_finalized",
            "outcome": "success",
            "segmentCount": 1.5,
        },
        headers=csrf_headers(client),
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_field", "field": "segmentCount"}


def test_voice_telemetry_rejects_content_disguised_as_mime_type(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "segment_transcription",
                "outcome": "failed",
                "mimeType": "private transcript words",
            },
            headers=csrf_headers(client),
        )

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_field", "field": "mimeType"}
    assert not any(record.message.startswith("voice_reliability ") for record in caplog.records)


def test_voice_telemetry_rejects_content_disguised_as_dictation_id(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "dictation_finalized",
                "outcome": "failed",
                "dictationId": "private transcript words",
            },
            headers=csrf_headers(client),
        )

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_field", "field": "dictationId"}
    assert not any(record.message.startswith("voice_reliability ") for record in caplog.records)


def test_voice_telemetry_rejects_non_object_payload():
    client = app.test_client()
    response = client.post(
        "/api/asr/telemetry",
        json=["segment_transcription"],
        headers=csrf_headers(client),
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_payload"}


def test_voice_telemetry_records_a_silence_gate_without_content(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "dictation_gated",
                "outcome": "empty",
                "providerStage": "finalization",
                "totalDurationMs": 520,
                "voicedReadings": 1,
                "peakDbfs": -36,
                "transcript": "Vibe, Vibey, Avibe",
            },
            headers=csrf_headers(client),
        )

    assert response.status_code == 200
    record = next(record for record in caplog.records if record.message.startswith("voice_reliability "))
    metric = json.loads(record.message.removeprefix("voice_reliability "))
    assert metric["event"] == "dictation_gated"
    assert metric["totalDurationMs"] == 520
    assert metric["voicedReadings"] == 1
    assert metric["peakDbfs"] == -36
    assert "transcript" not in metric


def test_voice_telemetry_rejects_a_peak_above_full_scale():
    client = app.test_client()
    for peak in (3, -201, -36.5, True):
        response = client.post(
            "/api/asr/telemetry",
            json={"event": "dictation_gated", "outcome": "empty", "peakDbfs": peak},
            headers=csrf_headers(client),
        )

        assert response.status_code == 400
        assert response.get_json() == {"error": "invalid_field", "field": "peakDbfs"}



def _capture_trace(**overrides):
    trace = {
        "event": "capture_trace",
        "outcome": "empty",
        "dictationId": "dictation-1",
        "entry": "hold",
        "surface": "standalone",
        "captureClass": "no_frames",
        "stop": "error",
        "mic": "ok",
        "micMs": 180,
        "totalMs": 3137,
        "pageAgeMs": 600_000,
        "hiddenCount": 2,
        "sinceHiddenMs": 90_000,
        "prewarm": "reused",
        "prewarmAgeMs": 40_000,
        "audioSession": "auto",
        "audioSessionState": "active",
        "audioSessionStateEnd": "active",
        "recorderTypes": ["audio/mp4", "audio/webm"],
        "chunks": 0,
        "levels": 0,
        "trackEvents": [["mute", 1200], ["unmute", 1500]],
        "attempts": [
            {
                "kind": "initial",
                "atMs": 190,
                "contextState": "running",
                "resumedState": "running",
                "resumeMs": 0,
                "sampleRate": 48_000,
                "module": "prewarmed",
                "chunks": 0,
                "levels": 0,
                "clockAdvanceMs": 0,
                "renderCalls": 376,
                "emptyInputs": 376,
                "trackStart": "live",
                "trackEnd": "live",
                "end": "no_frames",
            },
            {
                "kind": "microphone",
                "atMs": 2100,
                "mic": "ok",
                "micMs": 90,
                "contextState": "suspended",
                "resumedState": "running",
                "module": "ok",
                "moduleMs": 12,
                "chunks": 0,
                "levels": 0,
                "trackStart": "live",
                "end": "no_frames",
            },
        ],
        "browserFamily": "safari",
    }
    trace.update(overrides)
    return trace


def _logged_metric(caplog):
    record = next(record for record in caplog.records if record.message.startswith("voice_reliability "))
    return record, json.loads(record.message.removeprefix("voice_reliability "))


def test_voice_telemetry_logs_a_capture_trace_and_only_its_known_states(caplog):
    client = app.test_client()
    trace = _capture_trace()
    # What a device names, and what a browser says, are never kept, top level or per attempt.
    trace["deviceLabel"] = "iPhone Microphone"
    trace["attempts"][0]["deviceId"] = "device-id-secret"
    trace["attempts"][0]["label"] = "iPhone Microphone"
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post("/api/asr/telemetry", json=trace, headers=csrf_headers(client))

    assert response.status_code == 200
    record, metric = _logged_metric(caplog)
    expected = _capture_trace()
    expected.pop("browserFamily")
    for key, value in expected.items():
        assert metric[key] == value, key
    assert "deviceLabel" not in metric
    assert "iPhone" not in record.message
    assert "device-id-secret" not in record.message


def test_voice_telemetry_keeps_a_take_the_ios_app_recorded(caplog):
    client = app.test_client()
    trace = _capture_trace(
        pressMs=262,
        attempts=[
            {
                "kind": "native",
                "atMs": 3,
                "mic": "ok",
                "micMs": 61,
                "sampleRate": 16_000,
                "chunks": 40,
                "firstFrameMs": 83,
                "levels": 120,
                "trackStart": "none",
                "trackEnd": "none",
                "end": "error",
                "nativeEnd": "route",
            }
        ],
    )
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post("/api/asr/telemetry", json=trace, headers=csrf_headers(client))

    assert response.status_code == 200
    _, metric = _logged_metric(caplog)
    assert metric["pressMs"] == 262
    assert metric["attempts"] == trace["attempts"]
    bad = _capture_trace(attempts=[{"kind": "native", "nativeEnd": "the user said hi"}])
    response = client.post("/api/asr/telemetry", json=bad, headers=csrf_headers(client))
    assert response.status_code == 400


def test_voice_telemetry_keeps_the_ios_apps_timings_of_a_hold_it_recognised(caplog):
    client = app.test_client()
    attempt = {
        "kind": "native",
        "atMs": 204,
        "mic": "ok",
        "micMs": 28,
        "sampleRate": 16_000,
        "chunks": 31,
        "firstFrameMs": 29,
        "levels": 96,
        "trackStart": "none",
        "end": "rendered",
        "hold": "early",
        "holdWhy": "other",
        "holdRoute": "Speaker",
        "holdRecMs": 200,
        "holdLiveMs": 61,
        "holdBufMs": 160,
        "holdAdoptMs": 231,
        "holdUpMs": 2_480,
        "holdActMs": 38,
        "holdStartMs": 21,
        "holdT": 50,
        "holdDlyMs": 14,
        "holdArmMs": 66,
        "holdBeginMs": 66,
        "holdCatMs": 9,
        "holdPrepMs": 28,
        "holdTaps": 42,
        "holdTapsMoved": 7,
        "holdTapsOpen": 3,
        "holdTapsW50": 3,
        "holdTapsW80": 2,
        "holdTapsW100": 1,
        "holdTapsW120": 0,
        "holdTapsLost": 4,
        "holdTapsC50": 1,
        "holdTapsC80": 2,
        "holdTapsC100": 3,
        "holdTapsC120": 4,
        "holdRestarts": 1,
        "holdCfgMs": 612,
        "holdCfgFrom": "MicrophoneBuiltIn",
        "holdCfgFromHz": 48_000,
        "holdCfgFromCh": 1,
        "holdCfgTo": "none",
        "holdInput": "bluetooth",
        "holdCueSource": "bluetooth_zeros",
        "cueMs": 240,
        "holdInterruptReason": "route_disconnected",
        "holdInterruptRestart": "helped",
        "holdHaptics": "refused",
        "holdCuePeakDbfs": -18,
    }
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            # Unmapped fields from the App (raw route, say) are not kept.
            json=_capture_trace(pressMs=204, attempts=[{**attempt, "route": "Speaker"}]),
            headers=csrf_headers(client),
        )

    assert response.status_code == 200
    _, metric = _logged_metric(caplog)
    assert metric["attempts"] == [attempt]
    for extra in (
        {"hold": "late", "holdWhy": "bluetooth", "holdRoute": "BluetoothA2DPOutput"},
        {"hold": "late", "holdWhy": "unknown", "holdRoute": "unknown"},
        {"hold": "early", "holdRoute": "none"},
    ):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
            response = client.post(
                "/api/asr/telemetry",
                json=_capture_trace(attempts=[{"kind": "native", **extra}]),
                headers=csrf_headers(client),
            )
        assert response.status_code == 200, extra
        _, metric = _logged_metric(caplog)
        assert metric["attempts"] == [{"kind": "native", **extra}]
    for bad in (
        {"hold": "sometimes"}, {"holdWhy": "call_audio"}, {"holdWhy": 1},
        {"holdRoute": "Owner AirPods Pro"}, {"holdRoute": ""},
        {"holdLiveMs": -139}, {"holdAdoptMs": "soon"}, {"holdActMs": True},
        {"holdT": "50"}, {"holdTapsW50": -1}, {"holdCfgTo": "Jabra Evolve"}, {"holdRestarts": "1"},
        {"holdCfgMs": -1}, {"cueMs": -5},
        {"holdInput": "BluetoothHFP"}, {"holdInput": "Owner AirPods"}, {"holdCueSource": "timeout"},
        {"holdInterruptReason": "incoming call from Alice"}, {"holdInterruptRestart": "twice"},
        {"holdHaptics": "muted"}, {"holdCuePeakDbfs": 1}, {"holdCuePeakDbfs": -201},
        {"holdCuePeakDbfs": True},
    ):
        response = client.post(
            "/api/asr/telemetry",
            json=_capture_trace(attempts=[{"kind": "native", **bad}]),
            headers=csrf_headers(client),
        )
        assert response.status_code == 400, bad
        assert response.get_json() == {"error": "invalid_field", "field": "attempts"}


def test_voice_telemetry_keeps_why_the_ios_app_did_not_follow_a_hold(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry", json=_capture_trace(holdMiss="covered"), headers=csrf_headers(client)
        )
    assert response.status_code == 200
    _, metric = _logged_metric(caplog)
    assert metric["holdMiss"] == "covered"
    response = client.post(
        "/api/asr/telemetry", json=_capture_trace(holdMiss="unanswered"), headers=csrf_headers(client)
    )
    assert response.status_code == 200
    response = client.post(
        "/api/asr/telemetry", json=_capture_trace(holdMiss="the page said so"), headers=csrf_headers(client)
    )
    assert response.status_code == 400
    assert response.get_json() == {"error": "invalid_field", "field": "holdMiss"}


def test_voice_telemetry_keeps_page_hold_threshold_and_click_aggregates(caplog):
    client = app.test_client()
    by_surface = {
        "composer": {
            "holdTaps": 8,
            "holdTapsOpen": 2,
            "holdTapsW50": 7,
            "holdTapsW80": 5,
            "holdTapsW100": 2,
            "holdTapsW120": 1,
            "holdTapsMedianMs": 86,
            "holdStartThresholdMs": 180,
            "holdStartSource": "mouse_status",
        },
        "bot_avatar": {
            "holdTaps": 4,
            "holdTapsOpen": 1,
            "holdTapsW50": 4,
            "holdTapsW80": 2,
            "holdTapsW100": 1,
            "holdTapsW120": 0,
            "holdTapsMedianMs": 78,
            "holdStartThresholdMs": 180,
            "holdStartSource": "mouse_status",
        },
    }
    page_fields = {
        "holdSurface": "composer",
        "holdStartThresholdMs": 180,
        "holdStartSource": "mouse_status",
        "holdTaps": 8,
        "holdTapsOpen": 2,
        "holdTapsW50": 7,
        "holdTapsW80": 5,
        "holdTapsW100": 2,
        "holdTapsW120": 1,
        "holdTapsMedianMs": 86,
        # Unknown keys inside a surface summary are stripped, never logged.
        "holdTapsBySurface": {
            "composer": {**by_surface["composer"], "text": "must not be logged"},
            "bot_avatar": by_surface["bot_avatar"],
        },
    }
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json=_capture_trace(**page_fields),
            headers=csrf_headers(client),
        )
    assert response.status_code == 200
    _, metric = _logged_metric(caplog)
    for key, value in page_fields.items():
        if key == "holdTapsBySurface":
            assert metric[key] == by_surface
        else:
            assert metric[key] == value

    for surface, source in (("bot_avatar", "status"), ("main_bot_tab", "default")):
        response = client.post(
            "/api/asr/telemetry",
            json=_capture_trace(holdSurface=surface, holdStartThresholdMs=50, holdStartSource=source),
            headers=csrf_headers(client),
        )
        assert response.status_code == 200

    for field, bad in (
        ("holdSurface", "sidebar"),
        ("holdStartSource", "cached"),
        ("holdStartThresholdMs", -1),
        ("holdStartThresholdMs", True),
        ("holdTaps", "12"),
        ("holdTapsOpen", -1),
        ("holdTapsW100", 1.5),
        ("holdTapsMedianMs", -5),
        ("holdTapsBySurface", ["composer"]),
        ("holdTapsBySurface", {"unknown_surface": {"holdTaps": 1}}),
        ("holdTapsBySurface", {"bot_avatar": {"holdTaps": -1}}),
        ("holdTapsBySurface", {"bot_avatar": {"holdStartSource": "cached"}}),
    ):
        response = client.post(
            "/api/asr/telemetry",
            json=_capture_trace(**{field: bad}),
            headers=csrf_headers(client),
        )
        assert response.status_code == 400, (field, bad)
        assert response.get_json() == {"error": "invalid_field", "field": field}


def test_voice_telemetry_rejects_a_malformed_capture_trace():
    client = app.test_client()
    attempt_with_text = _capture_trace()
    attempt_with_text["attempts"][0]["end"] = "the graph said hello"
    too_many_attempts = _capture_trace(attempts=[{"kind": "context"}] * 9)
    for payload, field in (
        (attempt_with_text, "attempts"),
        (too_many_attempts, "attempts"),
        (_capture_trace(attempts=["initial"]), "attempts"),
        (_capture_trace(trackEvents=[["spoke", 10]]), "trackEvents"),
        (_capture_trace(trackEvents=[["mute", -1]]), "trackEvents"),
        (_capture_trace(surface="kiosk"), "surface"),
        (_capture_trace(recorderTypes=["video/x-custom; codec=secret"]), "recorderTypes"),
        (_capture_trace(mic="Permission denied by the user"), "mic"),
        (_capture_trace(hiddenCount=1.5), "hiddenCount"),
    ):
        response = client.post("/api/asr/telemetry", json=payload, headers=csrf_headers(client))
        assert response.status_code == 400, field
        assert response.get_json() == {"error": "invalid_field", "field": field}


def test_voice_telemetry_logs_how_a_hold_ended(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        for outcome in ("sent", "hold_tap", "too_short", "no_frames", "muted", "denied", "asking", "kept", "interrupted", "cancelled"):
            response = client.post(
                "/api/asr/telemetry",
                json={
                    "event": "dictation_finalized",
                    "outcome": outcome,
                    "entry": "hold",
                    "captureClass": "no_frames",
                    "interruptReason": "failed",
                    "dictationId": "take-1",
                },
                headers=csrf_headers(client),
            )
            assert response.status_code == 200, outcome

    metrics = [
        json.loads(record.message.removeprefix("voice_reliability "))
        for record in caplog.records
        if record.message.startswith("voice_reliability ")
    ]
    assert [metric["outcome"] for metric in metrics] == [
        "sent", "hold_tap", "too_short", "no_frames", "muted", "denied", "asking", "kept", "interrupted", "cancelled",
    ]
    assert all(metric["entry"] == "hold" and metric["captureClass"] == "no_frames" for metric in metrics)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "dictation_finalized",
                "outcome": "interrupted",
                "entry": "hold",
                "captureClass": "no_frames",
                "interruptReason": "mic-interrupted",
                "dictationId": "take-2",
            },
            headers=csrf_headers(client),
        )
    assert response.status_code == 200
    _, metric = _logged_metric(caplog)
    assert metric["interruptReason"] == "mic-interrupted"


def test_voice_telemetry_logs_how_a_stalled_take_was_carried(caplog):
    client = app.test_client()
    attempts = [
        {"kind": "initial", "sampleRate": 48_000, "engine": "stalled", "end": "stalled", "clockAdvanceMs": 0, "chunks": 0, "levels": 0, "trackStart": "live"},
        {"kind": "recorder", "end": "stopped", "chunks": 0, "levels": 0, "trackStart": "live"},
        {"kind": "context", "sampleRate": 16_000, "engine": "healthy", "end": "rendered", "chunks": 12, "levels": 0, "trackStart": "live"},
    ]
    trace = _capture_trace(
        outcome="success",
        captureClass="sound",
        fallbackLevel="L0",
        stalledRates=[48_000],
        contextSampleRate=16_000,
        preferredRate=16_000,
        pageStalled=False,
        fallback="recorder",
        recorderType="audio/mp4",
        recorderChunks=1,
        recorderBytes=4_000,
        decodedSegments=0,
        fileSegments=0,
        prewarmDrop="stalled",
        attempts=attempts,
    )
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post("/api/asr/telemetry", json=trace, headers=csrf_headers(client))

    assert response.status_code == 200
    _record, metric = _logged_metric(caplog)
    for key in (
        "fallbackLevel", "stalledRates", "contextSampleRate", "preferredRate", "pageStalled", "fallback",
        "recorderType", "recorderChunks", "recorderBytes", "decodedSegments", "fileSegments", "prewarmDrop",
    ):
        assert metric[key] == trace[key], key
    assert metric["attempts"] == attempts


def test_voice_telemetry_rejects_a_malformed_fallback():
    client = app.test_client()
    for payload, field in (
        (_capture_trace(fallbackLevel="L9"), "fallbackLevel"),
        (_capture_trace(stalledRates=["48000"]), "stalledRates"),
        (_capture_trace(stalledRates=[48_000] * 5), "stalledRates"),
        (_capture_trace(recorderType="audio/x-secret"), "recorderType"),
        (_capture_trace(pageStalled="yes"), "pageStalled"),
        (_capture_trace(attempts=[{"kind": "recorder", "engine": "asleep"}]), "attempts"),
    ):
        response = client.post("/api/asr/telemetry", json=payload, headers=csrf_headers(client))
        assert response.status_code == 400, field
        assert response.get_json() == {"error": "invalid_field", "field": field}


def test_microphone_failure_metadata_does_not_log_device_or_origin_identities(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "capture_trace",
                "outcome": "failed",
                "entry": "hold",
                "surface": "app_shell",
                "origin": "loopback",
                "mic": "NotAllowedError",
                "audioInputCount": 0,
                "deviceId": "private-device",
                "label": "private microphone",
                "url": "http://private.example/conversation",
                "errorMessage": "private message",
            },
            headers=csrf_headers(client),
        )
    assert response.status_code == 200
    record = next(record for record in caplog.records if record.message.startswith("voice_reliability "))
    metric = json.loads(record.message.removeprefix("voice_reliability "))
    assert metric["origin"] == "loopback"
    assert metric["mic"] == "NotAllowedError"
    assert metric["audioInputCount"] == 0
    assert "private" not in record.message


def test_microphone_metadata_rejects_origin_identity_and_invalid_counts():
    client = app.test_client()
    for key, value in (("origin", "http://private.example"), ("audioInputCount", -1), ("audioInputCount", True)):
        response = client.post(
            "/api/asr/telemetry",
            json={"event": "capture_trace", "outcome": "failed", key: value},
            headers=csrf_headers(client),
        )
        assert response.status_code == 400
        assert response.get_json() == {"error": "invalid_field", "field": key}


def test_voice_telemetry_accepts_realtime_handshake_and_hedge_fields(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/asr/telemetry",
            json={
                "event": "dictation_finalized",
                "outcome": "sent",
                "entry": "hold",
                "realtime": False,
                "firstPreviewMs": 2861,
                "legacyFirstPreviewMs": 2650,
                "firstSpeechMs": 420,
                "stopToFinalMs": 10400,
                "asrFinishMs": 240,
                "cleanupMs": 480,
                "tokenMs": 14,
                "wsOpenMs": 420,
                "readyMs": 310,
                "realtimeHedged": True,
                "realtimeError": "finish_hedged",
            },
            headers=csrf_headers(client),
        )
    assert response.status_code == 200
    _record, metric = _logged_metric(caplog)
    assert metric["mintMs"] == 14
    assert "tokenMs" not in metric
    assert metric["firstPreviewMs"] == 2861
    assert metric["legacyFirstPreviewMs"] == 2650
    assert metric["firstSpeechMs"] == 420
    assert metric["asrFinishMs"] == 240
    assert metric["cleanupMs"] == 480
    assert metric["wsOpenMs"] == 420
    assert metric["readyMs"] == 310
    assert metric["realtimeHedged"] is True
    assert metric["realtimeError"] == "finish_hedged"


def test_voice_telemetry_rejects_malformed_handshake_and_hedge_fields():
    client = app.test_client()
    for key, value in (
        ("tokenMs", -1),
        ("mintMs", -1),
        ("legacyFirstPreviewMs", -1),
        ("firstSpeechMs", True),
        ("asrFinishMs", -1),
        ("cleanupMs", "480"),
        ("wsOpenMs", True),
        ("readyMs", "310"),
        ("realtimeHedged", "yes"),
        ("realtimeError", "arbitrary_secret_error"),
    ):
        response = client.post(
            "/api/asr/telemetry",
            json={"event": "dictation_finalized", "outcome": "sent", key: value},
            headers=csrf_headers(client),
        )
        assert response.status_code == 400, key
        assert response.get_json() == {"error": "invalid_field", "field": key}
