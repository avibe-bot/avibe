#!/usr/bin/env python3
"""Validate the dispatch, check synthetic XCTest evidence, and publish closed step records."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import re
import sys
from typing import BinaryIO, Iterator

STEPS = (
    "signin_password", "list_instance", "open_instance", "inbox_all", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
FAILURES = {
    "signin_password": "config not_hittable not_signed_in",
    "list_instance": "not_found",
    "open_instance": "not_hittable wrong_landing",
    "inbox_all": "not_hittable not_found",
    "open_conversation": "not_hittable not_found",
    "send_message": "not_hittable no_bubble",
    "agent_reply": "no_reply",
    "voice_consent": "wrong_landing",
    "account_and_data": "not_hittable not_found",
    "privacy_policy": "not_hittable not_found",
    "delete_account_entry": "not_found",
}
PREFIX = b"[rehearsal] "
RECEIPT = PREFIX + b"synthetic_input=received"
LINE = re.compile(
    rb"\[rehearsal\] step=(" + b"|".join(step.encode("ascii") for step in STEPS)
    + rb") result=(passed|failed|skipped) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|config|not_hittable|not_signed_in|not_found|wrong_landing|no_bubble|no_reply|"
    rb"unavailable|consent_state_unproven|consent_granted|after_failure|test_issue)"
)
VOICE_STEP = "voice_transcribe"
VOICE_LINE = re.compile(
    rb"\[rehearsal\] step=voice_transcribe result=(passed|failed|skipped) "
    rb"http=(0|[1-5][0-9]{2}) chars=(0|[1-9][0-9]{0,2}) words_match=(true|false) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|consent_not_granted|asr_unavailable|missing_password|signin_failed|interaction_required|"
    rb"oidc|instance_not_listed|rate_limited|http_error|network|protocol|timeout|audio_failed|empty_transcript|"
    rb"words_mismatch|internal)"
)
LINE_LIMIT = 256
MAX_LOG = 32 * 1024 * 1024
PREFLIGHT_TEST = "ReviewRehearsalUITests/testPasswordPreflight()"
SECURE_TYPING = re.compile(r"Type .+ into (?:\"[^\"\r\n]+\" )?SecureTextField")


def allowed_origin(value: str) -> bool:
    # No URL normalization: reject credentials, port, other hosts, paths, escapes and whitespace.
    return value in ("https://demo-app.avibe.bot", "https://demo-app.avibe.bot/")


def private_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Read LF-delimited private records; do not treat control bytes as separators."""
    total = 0
    while raw := stream.readline(LINE_LIMIT + 1):
        total += len(raw)
        candidate = raw.startswith(PREFIX)
        if len(raw) > LINE_LIMIT and not raw.endswith(b"\n"):
            # Drain overlong physical lines without considering any continuation a candidate.
            while raw and not raw.endswith(b"\n") and total <= MAX_LOG:
                raw = stream.readline(LINE_LIMIT + 1)
                total += len(raw)
            if candidate:
                yield b""
        elif candidate:
            yield raw.removesuffix(b"\n") if raw.endswith(b"\n") else b""
        if total > MAX_LOG:
            raise ValueError


def read_steps(stream: BinaryIO) -> list[tuple[str, int, str]]:
    records = []
    failed = False
    for raw in private_lines(stream):
        match = LINE.fullmatch(raw)
        if match is None or len(records) >= len(STEPS):
            break
        step, result, ms, detail = (field.decode("ascii") for field in match.groups())
        if step != STEPS[len(records)]:
            break
        if failed:
            valid = (result, detail) == ("skipped", "after_failure")
        elif result == "passed":
            valid = detail == "ok"
        elif result == "failed":
            valid = detail == "test_issue" or detail in FAILURES[step].split()
        else:
            valid = step == "voice_consent" and detail in ("unavailable", "consent_state_unproven", "consent_granted")
        if not valid:
            break
        failed |= result == "failed"
        records.append((result, int(ms), detail))
    else:
        return records
    # A duplicate or unexpected candidate following a complete passing report invalidates it.
    if len(records) == len(STEPS) and not failed:
        records.pop()
    return records


def read_voice(log: Path, preflight: str, status: str) -> tuple[str, int, int, str, int, str]:
    def failure(detail):
        return "failed", 0, 0, "false", 0, detail

    if preflight != "success":
        return failure("preflight_blocked")
    try:
        with log.open("rb") as stream:
            raw = stream.read(LINE_LIMIT + 1)
        match = VOICE_LINE.fullmatch(raw[:-1]) if raw.endswith(b"\n") else None
        if not match:
            return failure("missing_evidence")
        result, http, chars, words, ms, detail = (field.decode("ascii") for field in match.groups())
        http, chars, ms = int(http), int(chars), int(ms)
        success = 200 <= http < 300
        if result == "passed":
            valid = detail == "ok" and success and words == "true" and chars >= 13
        elif result == "skipped":
            valid = detail == "consent_not_granted" and (success or http == 403) and words == "false" and chars == 0
        elif words != "false":
            valid = False
        elif detail == "words_mismatch":
            valid = success and chars > 0
        else:
            valid = chars == 0 and (
                (detail in {"network", "timeout", "audio_failed", "missing_password", "internal"} and http == 0)
                or (detail == "empty_transcript" and (success or http == 422))
                or (detail in {"asr_unavailable", "instance_not_listed"} and success)
                or (detail == "rate_limited" and http == 429)
                or (detail == "interaction_required" and http in {200, 302, 303, 307, 308, 403})
                or (detail in {"signin_failed", "oidc", "http_error"} and http >= 100)
                or detail == "protocol"
            )
        if (not valid or status not in {"success", "failure"}
                or (status == "failure" and result != "failed")):
            return failure("missing_evidence")
        return result, http, chars, words, ms, detail
    except OSError:
        return failure("missing_evidence")


def report(directory: Path, preflight: str, voice_status: str, status: str) -> int:
    voice, http, chars, words, ms, detail = read_voice(directory / "voice.log", preflight, voice_status)
    print(f"[rehearsal] step={VOICE_STEP} result={voice} http={http} chars={chars} "
          f"words_match={words} ms={ms} detail={detail}", flush=True)
    records = []
    diagnostic = "missing_evidence"
    if preflight == "success" and voice_status == "success":
        try:
            with (directory / "raw-rehearsal.log").open("rb") as stream:
                records = read_steps(stream)
        except (OSError, ValueError):
            pass
        if status != "passed":
            diagnostic = "test_error"
            if len(records) == len(STEPS) and all(result != "failed" for result, _, _ in records):
                records.pop()  # A runner failure after the last line must not yield a green run.
    ui_failure = "none"
    ui_blocked = preflight != "success" or voice_status != "success"
    for index, step in enumerate(STEPS):
        if ui_blocked or ui_failure != "none":
            result, ms, detail = "skipped", 0, "after_failure"
        elif index < len(records):
            result, ms, detail = records[index]
        else:
            result, ms, detail = "failed", 0, diagnostic
        if result == "failed":
            ui_failure = step
        print(f"[rehearsal] step={step} result={result} ms={ms} detail={detail}", flush=True)
    failed_step = VOICE_STEP if voice == "failed" else ui_failure
    overall = "passed" if failed_step == "none" else "failed"
    print(f"[rehearsal] overall={overall} failed_step={failed_step}", flush=True)
    return int(failed_step != "none")


def contains_marker(path: Path, marker: bytes) -> bool:
    """Search raw bytes (including UTF-16), in bounded memory across block boundaries."""
    encodings = (marker, marker.decode("ascii").encode("utf-16-le"), marker.decode("ascii").encode("utf-16-be"))
    overlap = max(map(len, encodings)) - 1
    tail = b""
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            block = tail + chunk
            if any(value in block for value in encodings):
                return True
            tail = block[-overlap:]
    return False


def json_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from json_strings(item)


def activity_titles(nodes: list) -> Iterator[str]:
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("title"), str):
            raise ValueError
        yield node["title"]
        children = node.get("childActivities", [])
        if not isinstance(children, list):
            raise ValueError
        yield from activity_titles(children)


def preflight(directory: Path, marker: bytes, status: str) -> str:
    """The synthetic run must actually type, export activity, and scan its entire bundle."""
    if not re.fullmatch(rb"[0-9a-f]{32}", marker):
        return "incomplete"
    raw = directory / "preflight.log"
    activities = directory / "preflight-activities.json"
    bundle = directory / "Preflight.xcresult"
    try:
        if not bundle.is_dir() or bundle.is_symlink():
            return "incomplete"
        payload = []
        for root, directories, files in os.walk(bundle, onerror=raise_walk_error):
            if any((Path(root) / name).is_symlink() for name in directories):
                return "incomplete"
            for name in files:
                path = Path(root) / name
                if path.is_symlink() or not path.is_file():
                    return "incomplete"
                payload.append(path)
        info = bundle / "Info.plist"
        if not any(path.parent == bundle / "Data" and path.stat().st_size for path in payload) or info not in payload:
            return "incomplete"
        if any(contains_marker(path, marker) for path in (raw, activities, *payload)):
            return "marker_found"
        if activities.stat().st_size > MAX_LOG:
            return "incomplete"
        with activities.open("rb") as stream:
            activity_report = json.load(stream)
        marker_text = marker.decode("ascii")
        if any(marker_text in value for value in json_strings(activity_report)):
            return "marker_found"
        with info.open("rb") as stream:
            metadata = plistlib.load(stream)
        if not isinstance(metadata, dict) or not metadata:
            return "incomplete"
        if not isinstance(activity_report, dict) or activity_report.get("testIdentifier") != PREFLIGHT_TEST:
            return "incomplete"
        runs = activity_report.get("testRuns")
        if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], dict):
            return "incomplete"
        nodes = runs[0].get("activities")
        if not isinstance(nodes, list) or sum(bool(SECURE_TYPING.fullmatch(title)) for title in activity_titles(nodes)) != 1:
            return "incomplete"
        with raw.open("rb") as stream:
            received = list(private_lines(stream)) == [RECEIPT]
        if status == "passed" and received:
            return "clean"
    except (OSError, ValueError, RecursionError, plistlib.InvalidFileException):
        pass
    return "incomplete"


def raise_walk_error(error: OSError) -> None:
    raise error


def configure_test_run(products: Path) -> None:
    """Use the same no-capture run config for both prebuilt XCTest invocations."""
    (runfile,) = products.glob("*.xctestrun")
    with runfile.open("rb") as stream:
        spec = plistlib.load(stream)
    if "TestConfigurations" in spec:
        (configuration,) = spec["TestConfigurations"]
        targets = configuration["TestTargets"]
    else:
        targets = [target for name, target in spec.items() if name != "__xctestrun_metadata__"]
    (target,) = targets
    if target.get("BlueprintName") != "AvibeRealGateUITests":
        raise ValueError
    target.update(SystemAttachmentLifetime="keepNever", UserAttachmentLifetime="keepNever",
                  PreferredScreenCaptureFormat="screenshots")
    # __TESTROOT__ still resolves to the original products directory.
    with (products / "ReviewRehearsal.xctestrun").open("xb") as stream:
        plistlib.dump(spec, stream)


def main(args: list[str]) -> int:
    if len(args) == 2 and args[0] == "configure-test-run":
        try:
            configure_test_run(Path(args[1]))
        except (KeyError, OSError, TypeError, ValueError, plistlib.InvalidFileException):
            return 1
        return 0
    if args == ["allow-dispatch-origin"]:
        try:
            with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
                value = json.load(stream)["inputs"]["instance_url"]
            return int(not isinstance(value, str) or not allowed_origin(value))
        except (KeyError, OSError, TypeError, ValueError):
            return 1
    if len(args) == 5 and args[0] == "report":
        return report(Path(args[1]), args[2], args[3], args[4])
    if len(args) == 3 and args[0] == "preflight":
        marker = sys.stdin.buffer.read(33)
        result = preflight(Path(args[1]), marker, args[2])
        print(f"[rehearsal] password_preflight={result}", flush=True)
        return int(result != "clean")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
