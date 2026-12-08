#!/usr/bin/env python3
"""Validate the dispatch, check synthetic XCTest evidence, and publish closed step records."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import subprocess
import sys
import time
from typing import BinaryIO, Iterator
from urllib.parse import quote, quote_plus

STEPS = (
    "signin_password", "list_instance", "open_instance", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
FAILURES = {
    "signin_password": "config not_hittable not_signed_in password_field_not_focused",
    "list_instance": "not_found",
    "open_instance": "not_hittable wrong_landing",
    "open_conversation": "new_conversation_unavailable",
    "send_message": "not_hittable no_bubble",
    "agent_reply": "no_reply",
    "voice_consent": "wrong_landing",
    "account_and_data": "not_hittable not_found",
    "privacy_policy": "not_hittable not_found",
    "delete_account_entry": "not_found",
}
PREFIX = b"[rehearsal] "
RECEIPT = PREFIX + b"synthetic_input=received"
EXPECTED_FAILURE = PREFIX + b"synthetic_case=expected_failure"
LINE = re.compile(
    rb"\[rehearsal\] step=(" + b"|".join(step.encode("ascii") for step in STEPS)
    + rb") result=(passed|failed|skipped) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|config|not_hittable|not_signed_in|password_field_not_focused|not_found|wrong_landing|no_bubble|no_reply|"
    rb"new_conversation_unavailable|unavailable|consent_state_unproven|consent_granted|"
    rb"after_failure|test_issue)"
    rb"(?: issue_phase=(none|row_lookup|tap|landing_probe) issue_type=(assertion|thrown|system|timeout|other|none)"
    rb" consent_tapped=(true|false) consent_outcome=(passed|not_passed|not_shown)(?: landing_reads=([1-3]))?)?"
    rb"(?: landing=(workbench|sign_in_page|welcome_or_list|consent_page|other|unread)"
    rb"(?: account_signed_in=(true|false|unknown))?(?: observation=(valid|ax_issue))?)?"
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
STAGE_KEYS = ("store_same", "route_open", "doc", "auth_nav_seen", "cookie_present")
UNKNOWN_STAGE = ("unknown",) * len(STAGE_KEYS)
STAGE_WINDOW_PREFIX = b"[rehearsal-stage-window]"
STAGE_WINDOW = re.compile(rb"\[rehearsal-stage-window\] end_ms=([1-9][0-9]{12})")
STAGE_CATEGORY = b"[bot.avibe.ios:RehearsalStageProbe]"
STAGE_BOOL = rb"(true|false|unknown)"
STAGE_LOG_LINE = re.compile(
    rb"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2})\.(?P<fraction>[0-9]{1,9})(?:\+0000)? +\S+ +"
    rb"Avibe\[(?P<pid>[1-9][0-9]{0,8}):[0-9a-fA-F]+\] " + re.escape(STAGE_CATEGORY)
    + rb" Review stage: seq=(?P<seq>[1-9][0-9]?) store_same=" + STAGE_BOOL + rb" route_open=" + STAGE_BOOL
    + rb" doc=(none|started|committed|failed|unknown) auth_nav_seen=" + STAGE_BOOL
    + rb" cookie_present=" + STAGE_BOOL
)
STAGE_LOG_LIMIT = 64 * 1024
STAGE_SOURCE_TOKENS = (b"RehearsalStageProbe", b"Review stage: seq=")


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


def valid_open_fields(result: str, detail: str, phase: str, issue_type: str, tapped: str, consent: str, reads: str,
                      landing: str, account: str, observation: str) -> bool:
    if not phase:
        return False  # Executed open_instance must always include phase, issue type and consent state.
    if detail == "test_issue":
        if phase == "none" or issue_type == "none" or bool(reads) != (phase == "landing_probe"):
            return False
    elif phase != "none" or issue_type != "none" or reads:
        return False
    if tapped == "true" and consent == "not_shown":
        return False
    if result == "passed":
        return (landing == "workbench" and not (account or observation)
                and (tapped, consent) in {("true", "passed"), ("false", "not_shown")})
    if consent == "passed" or (landing == "consent_page" and consent != "not_passed"):
        return False
    if phase == "row_lookup" or detail == "not_hittable":
        return not (landing or account or observation) and (tapped, consent) == ("false", "not_shown")
    if phase == "tap" and tapped == "true":
        return False  # A failed instance-row tap is observed, never followed by a consent tap.
    if landing == "workbench":
        return not account and observation == "valid" and (
            detail == "test_issue" or (detail, tapped, consent) == ("wrong_landing", "false", "not_passed")
        )
    # An AX issue in the landing read yields unread; its independently completed
    # Account read can still be definitive. An issue in Account yields unknown.
    return bool(landing and account and observation) and (
        observation != "ax_issue" or landing == "unread" or account == "unknown"
    )


def read_steps(stream: BinaryIO) -> list[tuple[str, int, str, str]]:
    records = []
    failed = False
    for raw in private_lines(stream):
        match = LINE.fullmatch(raw)
        if match is None or len(records) >= len(STEPS):
            break
        step, result, ms, detail, phase, kind, tapped, consent, reads, landing, account, observation = (
            (field or b"").decode("ascii") for field in match.groups()
        )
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
        if step == "open_instance" and result != "skipped":
            valid = valid and valid_open_fields(result, detail, phase, kind, tapped, consent, reads,
                                                landing, account, observation)
        else:
            valid = valid and not (phase or landing)  # The regex nests all other fields under these two.
        if not valid:
            break
        failed |= result == "failed"
        suffix = "".join(
            f" {key}={value}" for key, value in (
                ("issue_phase", phase), ("issue_type", kind), ("consent_tapped", tapped), ("consent_outcome", consent),
                ("landing_reads", reads), ("landing", landing), ("account_signed_in", account), ("observation", observation),
            ) if value
        )
        records.append((result, int(ms), detail, suffix))
    else:
        return records
    # A duplicate or unexpected candidate following a complete passing report invalidates it.
    if len(records) == len(STEPS) and not failed:
        records.pop()
    return records


def read_voice(log: Path) -> tuple[str, int, int, str, int, str]:
    def failure(detail):
        return "failed", 0, 0, "false", 0, detail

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
        if not valid:
            return failure("missing_evidence")
        return result, http, chars, words, ms, detail
    except OSError:
        return failure("missing_evidence")


def stage_window_end(log: Path) -> int | None:
    with log.open("rb") as stream:
        text = stream.read(MAX_LOG + 1)
    if len(text) > MAX_LOG:
        return None
    rows = text.split(b"\n")
    if rows[-1].startswith(STAGE_WINDOW_PREFIX):
        return None  # An unterminated receipt cannot establish the boundary.
    receipts = [row for row in rows[:-1] if row.startswith(STAGE_WINDOW_PREFIX)]
    if len(receipts) != 1:
        return None
    match = STAGE_WINDOW.fullmatch(receipts[0])
    return int(match[1]) if match else None


def parse_stage_log(log: bytes, start_s: int, end_ms: int) -> tuple[str, ...]:
    if len(log) > STAGE_LOG_LIMIT or not log.endswith(b"\n"):
        return UNKNOWN_STAGE
    start = datetime.fromtimestamp(start_s, tz=timezone.utc)
    end = datetime.fromtimestamp(0, tz=timezone.utc) + timedelta(milliseconds=end_ms)
    pid = None
    last_time = start
    stage = UNKNOWN_STAGE
    sequence = 0
    for row in log.split(b"\n"):
        if STAGE_CATEGORY not in row:
            continue  # The scoped query also emits a header and filter description.
        match = STAGE_LOG_LINE.fullmatch(row)
        if not match:
            return UNKNOWN_STAGE
        try:
            stamp = datetime.fromisoformat(match["date"].decode("ascii")).replace(
                tzinfo=timezone.utc, microsecond=int(match["fraction"][:6].ljust(6, b"0")),
            )
        except ValueError:
            return UNKNOWN_STAGE
        if not start <= stamp < end:
            continue  # The log query rounds its inclusive end up to a whole second.
        if pid not in (None, match["pid"]) or stamp < last_time or int(match["seq"]) != sequence + 1:
            return UNKNOWN_STAGE
        pid, last_time = match["pid"], stamp
        sequence += 1
        stage = tuple(value.decode("ascii") for value in match.groups()[4:])
    return stage


def collect_stage(directory: Path, simulator: str, started: str) -> tuple[str, ...]:
    if not (re.fullmatch(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", simulator)
            and re.fullmatch(r"[1-9][0-9]{9}", started)):
        return UNKNOWN_STAGE
    try:
        start_s = int(started)
        end_ms = stage_window_end(directory / "raw-rehearsal.log")
        if end_ms is None or not 0 < end_ms - start_s * 1000 <= 12 * 60 * 1000 or end_ms > time.time_ns() // 1000000:
            return UNKNOWN_STAGE
        # Like first-open rounds, query inside the dedicated simulator. Restrict
        # both the query and the parser; stdout is private memory and stderr discarded.
        result = subprocess.run([
            "/usr/bin/xcrun", "simctl", "spawn", simulator, "log", "show", "--style", "compact", "--timezone", "UTC",
            "--start", f"@{start_s}", "--end", f"@{(end_ms + 999) // 1000}",
            "--predicate", 'process == "Avibe" AND subsystem == "bot.avibe.ios" AND category == "RehearsalStageProbe"',
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=True,
            env={key: os.environ[key] for key in ("PATH", "DEVELOPER_DIR") if key in os.environ})
        return parse_stage_log(result.stdout, start_s, end_ms)
    except (OSError, ValueError, subprocess.SubprocessError):
        return UNKNOWN_STAGE


def source_excludes_stage_probe(app_source: Path) -> bool:
    """Require every production probe reference to sit inside a positive DEBUG branch."""
    seen = set()
    for source in app_source.rglob("*.swift"):
        debug_branches = []
        for raw in source.read_bytes().split(b"\n"):
            line = raw.strip()
            directive = line.split(maxsplit=1)
            if directive[:1] == [b"#if"]:
                debug_branches.append(directive[1:] == [b"DEBUG"])
            elif directive[:1] in ([b"#else"], [b"#elseif"]):
                debug_branches[-1] = False
            elif directive[:1] == [b"#endif"]:
                debug_branches.pop()
            hits = {token for token in STAGE_SOURCE_TOKENS if token in line}
            if hits and not any(debug_branches):
                return False
            seen.update(hits)
        if debug_branches:
            return False
    return seen == set(STAGE_SOURCE_TOKENS)


def render_report(directory: Path, preflight: str, voice_status: str, status: str, password_scan: str,
                  *, use_private: bool = True, stage: tuple[str, ...] = UNKNOWN_STAGE) -> tuple[bytes, int]:
    # If sign-in never ran, no credential-aware step scanned the report. Do not
    # publish even a well-formed voice line from that path: use fixed rows instead.
    inspect_private = use_private and voice_status == "success" and password_scan == "false"
    if inspect_private:
        voice, http, chars, words, ms, detail = read_voice(directory / "voice.log")
    else:
        voice, http, chars, words, ms, detail = ("failed", 0, 0, "false", 0, "missing_evidence")
    preflight_result = "clean" if preflight == "success" else "not_clean"
    rows = [f"[rehearsal] password_preflight_result={preflight_result}\n",
            f"[rehearsal] step={VOICE_STEP} result={voice} http={http} chars={chars} "
            f"words_match={words} ms={ms} detail={detail}\n"]
    records = []
    diagnostic = "missing_evidence"
    if inspect_private:
        try:
            with (directory / "raw-rehearsal.log").open("rb") as stream:
                records = read_steps(stream)
        except (OSError, ValueError):
            pass
        if status != "passed":
            diagnostic = "test_error"
            if len(records) == len(STEPS) and all(record[0] != "failed" for record in records):
                records.pop()  # A runner failure after the last line must not yield a green run.
    ui_failure = "none"
    ui_blocked = voice_status != "success"
    if password_scan != "false" and not ui_blocked:
        diagnostic = "password_scan_blocked"
    for index, step in enumerate(STEPS):
        observation = ""
        if ui_blocked or ui_failure != "none":
            result, ms, detail = "skipped", 0, "after_failure"
        elif index < len(records):
            result, ms, detail, observation = records[index]
        else:
            result, ms, detail = "failed", 0, diagnostic
        if result == "failed":
            ui_failure = step
        if inspect_private and step == "open_instance" and index < len(records) and result != "skipped":
            observation += "".join(f" {key}={value}" for key, value in zip(STAGE_KEYS, stage, strict=True))
        rows.append(f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{observation}\n")
    failed_step = VOICE_STEP if voice == "failed" else ui_failure
    if failed_step == "none" and preflight != "success":
        failed_step = "preflight_not_clean"
    overall = "passed" if failed_step == "none" else "failed"
    rows.append(f"[rehearsal] overall={overall} failed_step={failed_step}\n")
    return "".join(rows).encode("ascii"), int(failed_step != "none")


def publish_report(directory: Path, preflight: str, voice_status: str, password_scan: str) -> int:
    if password_scan == "false":
        try:
            candidate = (directory / "public-report.log").read_bytes()
            sys.stdout.buffer.write(candidate)
            return int(not candidate.endswith(b"[rehearsal] overall=passed failed_step=none\n"))
        except OSError:
            password_scan = "unknown"
    candidate, status = render_report(directory, preflight, voice_status, "failed", password_scan, use_private=False)
    sys.stdout.buffer.write(candidate)
    return status


def transformed_passwords(password: str) -> tuple[bytes, ...]:
    encoded = password.encode("utf-8")
    url = {quote(password), quote(password, safe=""), quote_plus(password, safe="")}
    url.update(re.sub(r"%[0-9A-F]{2}", lambda match: match[0].lower(), value) for value in tuple(url))
    encoded64 = {base64.b64encode(encoded), base64.urlsafe_b64encode(encoded)}
    escaped = {json.dumps(password, ensure_ascii=ascii_only)[1:-1] for ascii_only in (True, False)}
    escaped.update(value.replace("/", r"\/") for value in tuple(escaped))
    return (*{value.encode("utf-8") for value in {password, *url, *escaped}},
            *encoded64, *(value.rstrip(b"=") for value in encoded64))


def output_scan(candidate: bytes, password: str) -> str:
    if not password or not candidate or len(candidate) > MAX_LOG:
        return "unknown"
    return "true" if any(value in candidate for value in transformed_passwords(password)) else "false"


def preflight(directory: Path, marker: str, status: str, expected: str, candidate: bytes) -> str:
    """Return a closed verdict or reason; never return a private record or exception."""
    if not re.fullmatch(r"[!-~]{32,96}", marker) or expected not in {"passed", "failed"}:
        return "input"
    if status != expected:
        return "status"
    try:
        with (directory / "preflight.log").open("rb") as stream:
            receipts = [RECEIPT, EXPECTED_FAILURE] if expected == "failed" else [RECEIPT]
            if list(private_lines(stream)) != receipts:
                return "receipt"
        # Include every fixed preflight failure line the shell can publish. The
        # synthetic marker cannot affect which public text the shell formats.
        public = candidate + PREFIX + b"password_preflight=marker_found\n" + b"".join(
            PREFIX + f"password_preflight=incomplete case={case} reason={reason}\n".encode("ascii")
            for case in ("passed", "failed")
            for reason in ("status", "receipt", "input", "scan", "control", "io")
        )
        scan = output_scan(public, marker) if candidate else "unknown"
        if scan == "true":
            return "marker_found"
        if scan != "false":
            return "scan"
        if expected == "failed":
            # Distinct positive controls use the same scanner, never its output sink.
            checks = (marker.encode(), quote(marker, safe="").encode(),
                      base64.b64encode(marker.encode()), json.dumps(marker)[1:-1].encode())
            if len(set(checks)) != len(checks) or any(
                output_scan(b"control=" + value + b"\n", marker) != "true" for value in checks
            ):
                return "control"
        return "clean"
    except (OSError, ValueError):
        return "io"


def synthetic_status_tail(directory: Path, marker: str) -> bytes:
    """Temporary diagnostic: bounded, redacted stdout from the local synthetic fixture only."""
    if not re.fullmatch(r"[!-~]{32,96}", marker):
        return b""
    with (directory / "preflight.log").open("rb") as stream:
        raw = stream.read(MAX_LOG + 1)
    if len(raw) > MAX_LOG:
        return b""
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    prefix = b"[rehearsal-xcode] "
    spellings = sorted(transformed_passwords(marker), key=len, reverse=True)
    redact = re.compile(b"|".join(re.escape(value) for value in spellings))
    lines = []
    for line in raw.rsplit(b"\n", 150)[-150:] if raw else ():
        line = redact.sub(b"<synthetic>", line)
        line = re.sub(rb"[^ -~]", b"?", line)
        # A fixed prefix and inert command delimiters keep diagnostics as text.
        line = re.sub(rb"#{2,}(?=\[)", b"# #", re.sub(rb":{2,}", b": :", line))
        lines.append(prefix + line[:300 - len(prefix)] + b"\n")
    public = b"".join(lines)
    return public if output_scan(public, marker) == "false" else b""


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
    if len(args) == 2 and args[0] == "prove-stage-source":
        try:
            return int(not source_excludes_stage_probe(Path(args[1])))
        except (IndexError, OSError):
            return 1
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
        return publish_report(Path(args[1]), *args[2:])
    if args == ["synthetic-password"]:
        print('Aa9!/"\\?>' + secrets.token_urlsafe(27))
        return 0
    if len(args) == 2 and args[0] == "synthetic-status-tail":
        if os.environ.get("CREDENTIAL_RUN") != "false":
            return 1
        marker = os.environ.pop("REHEARSAL_SYNTHETIC_PASSWORD", "")
        try:
            public = synthetic_status_tail(Path(args[1]), marker)
        except (OSError, ValueError):
            return 1
        sys.stdout.buffer.write(public)
        return 0
    if len(args) == 4 and args[0] == "preflight":
        marker = os.environ.pop("REHEARSAL_SYNTHETIC_PASSWORD", "")
        try:
            candidate = sys.stdin.buffer.read(MAX_LOG + 1)
        except OSError:
            result = "io"
        else:
            result = preflight(Path(args[1]), marker, args[2], args[3], candidate)
        print(result, flush=True)
        return int(result != "clean")
    if len(args) == 3 and args[0] == "scan-password":
        password = os.environ.pop("TEST_RUNNER_REHEARSAL_PASSWORD", "")
        directory = Path(args[1])
        result = "unknown"
        try:
            stage = collect_stage(directory, os.environ.get("SIMULATOR_ID", ""), os.environ.get("REHEARSAL_STARTED_S", ""))
            candidate, _ = render_report(directory, os.environ.get("PREFLIGHT", ""), "success", args[2], "false", stage=stage)
            result = output_scan(candidate + b"[rehearsal] password_in_public_output=false\npassword_scan=false\n",
                                 password)
            if result == "false":
                with (directory / "public-report.log").open("xb") as output:
                    output.write(candidate)
        except (OSError, ValueError):
            result = "unknown"
        print(result, flush=True)
        return int(result != "false")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
