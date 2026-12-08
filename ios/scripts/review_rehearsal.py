#!/usr/bin/env python3
"""Validate the dispatch, check synthetic XCTest evidence, and publish closed step records."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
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
WORKBENCH_LANDINGS = {"workbench", "workbench_member"}
PAGE_FIELDS = ("bar_kinds", "nav_kinds", "composer_exists", "keyboard_up", "listener_failure", "open_timeout", "web_error")
BAR_KINDS = ("back", "switch-bot", "actions", "attach", "voice", "send", "main-bot", "new", "inbox", "workbench",
             "projects", "capabilities", "apps", "settings", "account")
NAV_KINDS = ("inbox", "workbench", "capabilities", "apps")
LINE = re.compile(
    rb"\[rehearsal\] step=(" + b"|".join(step.encode("ascii") for step in STEPS)
    + rb") result=(passed|failed|skipped) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|config|not_hittable|not_signed_in|password_field_not_focused|not_found|wrong_landing|no_bubble|no_reply|"
    rb"new_conversation_unavailable|unavailable|consent_state_unproven|consent_granted|"
    rb"after_failure|test_issue)"
    rb"(?: issue_phase=(none|row_lookup|tap|landing_probe) issue_type=(assertion|thrown|system|timeout|other|none)"
    rb" consent_tapped=(true|false) consent_outcome=(passed|not_passed|not_shown)(?: landing_reads=([1-3]))?)?"
    rb"(?: landing=(workbench|workbench_member|sign_in_page|welcome_or_list|consent_page|other|unread)"
    rb"(?: account_signed_in=(true|false|unknown))?(?: observation=(valid|ax_issue)"
    rb"(?: bar_kinds=([a-z,-]{1,128}) nav_kinds=([a-z,]{1,40}) composer_exists=(true|false)"
    rb" keyboard_up=(true|false) listener_failure=(true|false) open_timeout=(true|false) web_error=(true|false))?)?)?"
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
STEP_LINE_LIMIT = 576  # The closed maximum with 15 bar and 4 nav tokens is 519 bytes including LF.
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
SCAN_CLEAN_LINE = b"[rehearsal] password_in_public_output=false\n"
SIMULATOR_CLEARED = b"SIMULATOR_ID=\n"
# The shell emits this fixed sequence after cleanup. No path or diagnostic text
# from cleanup is ever appended to the scanned report.
CLEANUP_TOKENS = ("simulator_terminate", "simulator_uninstall", "simulator_shutdown", "simulator_delete", "github_env",
                  "evidence_remove", "evidence_remains")
VOICE_OUTPUT_ERROR = PREFIX + b"voice_delivery=github_output"
PUBLIC_REPORT_LIMIT = 16 * 1024  # Must match the shell's bounded read, including its overflow sentinel.


class LogTooLarge(ValueError):
    pass


def open_log(path: Path) -> BinaryIO:
    # Neither follow a replacement symlink nor block on opening a non-file.
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    stream = open(path, "rb", opener=opener)
    try:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError
        if info.st_size > MAX_LOG:
            raise LogTooLarge
    except (OSError, LogTooLarge):
        stream.close()
        raise
    return stream


def allowed_origin(value: str) -> bool:
    # No URL normalization: reject credentials, port, other hosts, paths, escapes and whitespace.
    return value in ("https://demo-app.avibe.bot", "https://demo-app.avibe.bot/")


def private_lines(stream: BinaryIO, limit: int = LINE_LIMIT, *, records_only: bool = True) -> Iterator[bytes]:
    """Read LF-delimited private records; do not treat control bytes as separators."""
    total = 0
    while raw := stream.readline(limit + 1):
        total += len(raw)
        candidate = not records_only or raw.startswith(PREFIX)
        if len(raw) > limit:
            # Drain overlong physical lines without considering any continuation a candidate.
            while raw and not raw.endswith(b"\n") and total <= MAX_LOG:
                raw = stream.readline(limit + 1)
                total += len(raw)
            if total > MAX_LOG:
                raise LogTooLarge
            if candidate:
                yield b""
        elif total > MAX_LOG:
            raise LogTooLarge
        elif candidate:
            yield raw.removesuffix(b"\n") if raw.endswith(b"\n") else b""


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
        return (landing in WORKBENCH_LANDINGS and not (account or observation)
                and (tapped, consent) in {("true", "passed"), ("false", "not_shown")})
    if consent == "passed" or (landing == "consent_page" and consent != "not_passed"):
        return False
    if phase == "row_lookup" or detail == "not_hittable":
        return not (landing or account or observation) and (tapped, consent) == ("false", "not_shown")
    if phase == "tap" and tapped == "true":
        return False  # A failed instance-row tap is observed, never followed by a consent tap.
    if landing in WORKBENCH_LANDINGS:
        return not account and observation == "valid" and (
            detail == "test_issue" or (detail, tapped, consent) == ("wrong_landing", "false", "not_passed")
        )
    # An AX issue in the landing read yields unread; its independently completed
    # Account read can still be definitive. An issue in Account yields unknown.
    return bool(landing and account and observation) and (
        observation != "ax_issue" or landing == "unread" or account == "unknown"
    )


def ordered_kinds(value: str, allowed: tuple[str, ...]) -> bool:
    if value == "none":
        return True
    kinds = value.split(",")
    return kinds == [kind for kind in allowed if kind in kinds]


def read_steps(stream: BinaryIO) -> tuple[dict[str, tuple[str, int, str, str]], int]:
    # XCTest chatter is outside the reserved protocol. Only prefixed lines are records.
    records = {}
    withheld = 0
    # `last_index` advances only on an accepted row; a withheld row cannot set the failure latch.
    last_index = -1
    failed = False
    for raw in private_lines(stream, STEP_LINE_LIMIT):
        match = LINE.fullmatch(raw)
        if match is None:
            withheld = min(99, withheld + 1)
            continue
        step, result, ms, detail, phase, kind, tapped, consent, reads, landing, account, observation, *page = (
            (field or b"").decode("ascii") for field in match.groups()
        )
        index = STEPS.index(step)
        if len(page) != len(PAGE_FIELDS) or index <= last_index:
            withheld = min(99, withheld + 1)
            continue
        if failed:
            valid = (result, detail) == ("skipped", "after_failure")
        elif (result, detail) == ("skipped", "after_failure"):
            # A withheld/missing earlier step may be the failure that caused this skip.
            valid = index > len(records)
        elif result == "passed":
            valid = detail == "ok"
        elif result == "failed":
            valid = detail == "test_issue" or detail in FAILURES[step].split()
        else:
            valid = step == "voice_consent" and detail in ("unavailable", "consent_state_unproven", "consent_granted")
        if step == "open_instance" and result != "skipped":
            valid = valid and valid_open_fields(result, detail, phase, kind, tapped, consent, reads,
                                                landing, account, observation)
            if page[0]:
                valid = (valid and result == "failed" and ordered_kinds(page[0], BAR_KINDS)
                         and ordered_kinds(page[1], NAV_KINDS))
        else:
            valid = valid and not (phase or landing)  # The regex nests all other fields under these two.
        if not valid:
            withheld = min(99, withheld + 1)
            continue
        failed |= result == "failed" or detail == "after_failure"
        last_index = index
        suffix = "".join(
            f" {key}={value}" for key, value in (
                ("issue_phase", phase), ("issue_type", kind), ("consent_tapped", tapped), ("consent_outcome", consent),
                ("landing_reads", reads), ("landing", landing), ("account_signed_in", account), ("observation", observation),
                *zip(PAGE_FIELDS, page),  # Length checked above; macOS system Python 3.9 has no strict=.
            ) if value
        )
        records[step] = (result, int(ms), detail, suffix)
    return records, withheld


def parse_voice(raw: bytes) -> tuple[str, int, int, str, int, str] | None:
    match = VOICE_LINE.fullmatch(raw)
    if match is None:
        return None
    result, http_raw, chars_raw, words, ms_raw, detail = (field.decode("ascii") for field in match.groups())
    http, chars, ms = int(http_raw), int(chars_raw), int(ms_raw)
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
    return (result, http, chars, words, ms, detail) if valid else None


MISSING_VOICE = ("failed", 0, 0, "false", 0, "missing_evidence")


def read_voice(log: Path) -> tuple[tuple[str, int, int, str, int, str], int, bool]:
    voice = None
    withheld = 0
    output_failed = False
    try:
        with open_log(log) as stream:
            for raw in private_lines(stream, records_only=False):
                if raw == VOICE_OUTPUT_ERROR and voice is not None and not output_failed:
                    output_failed = True
                    continue
                parsed = parse_voice(raw) if voice is None else None
                if parsed is None:
                    withheld = min(99, withheld + 1)
                else:
                    voice = parsed
    except FileNotFoundError:
        pass  # Voice is independent of the UI evidence.
    except (OSError, LogTooLarge):
        return ("failed", 0, 0, "false", 0, "unreadable_evidence"), 0, False
    return voice or MISSING_VOICE, withheld, output_failed


def stage_window_end(log: Path) -> int | None:
    with open_log(log) as stream:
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
    except (OSError, ValueError, LogTooLarge, subprocess.SubprocessError):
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


def render_report(directory: Path, preflight: str, status: str) -> bytes:
    # Called only by the scanner. Voice can produce evidence even if its
    # consent gate prevented XCTest from running.
    records = {}
    stage = UNKNOWN_STAGE
    withheld = 0
    ui_ran = status != "voice_gate"
    if ui_ran:
        with open_log(directory / "raw-rehearsal.log") as stream:
            records, withheld = read_steps(stream)
        if "open_instance" in records and records["open_instance"][0] != "skipped":
            stage = collect_stage(directory, os.environ.get("SIMULATOR_ID", ""),
                                  os.environ.get("REHEARSAL_STARTED_S", ""))
    voice_data, voice_withheld, voice_output_failed = read_voice(directory / "voice.log")
    withheld = min(99, withheld + voice_withheld)
    voice, http, chars, words, ms, detail = voice_data
    preflight_result = "clean" if preflight == "success" else "not_clean"
    rows = [f"[rehearsal] password_preflight_result={preflight_result}\n",
            f"[rehearsal] step={VOICE_STEP} result={voice} http={http} chars={chars} "
            f"words_match={words} ms={ms} detail={detail}\n"]
    if voice_output_failed:
        rows.append(VOICE_OUTPUT_ERROR.decode("ascii") + "\n")
    if not ui_ran:
        rows.append("[rehearsal] ui_not_run=voice_gate\n")
    if status == "timeout":
        rows.append("[rehearsal] xctest=timeout\n")
    ui_failure = "none"
    for step in STEPS:
        result, ms, detail, observation = (records.get(step, ("failed", 0, "missing_evidence", "")) if ui_ran
                                           else ("skipped", 0, "after_failure", ""))
        if result == "failed" and ui_failure == "none":
            ui_failure = step
        if step == "open_instance" and step in records and result != "skipped":
            # Both tuples come from the fixed five-field stage grammar, on Python 3.9 too.
            observation += "".join(f" {key}={value}" for key, value in zip(STAGE_KEYS, stage))
        rows.append(f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{observation}\n")
    if withheld:
        rows.append(f"[rehearsal] lines_withheld={withheld}\n")
    failed_step = VOICE_STEP if voice == "failed" else ui_failure
    if failed_step == "none" and preflight != "success":
        failed_step = "preflight_not_clean"
    if failed_step == "none" and voice_output_failed:
        failed_step = VOICE_STEP
    if failed_step == "none" and status != "passed":
        failed_step = "test_error" if ui_ran else "voice_gate"
    if failed_step == "none" and withheld:
        failed_step = "lines_withheld"
    overall = "passed" if failed_step == "none" else "failed"
    rows.append(f"[rehearsal] overall={overall} failed_step={failed_step}\n")
    return "".join(rows).encode("ascii")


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


def scan_publication(candidate: bytes, password: str) -> str:
    if not password or not 0 < len(candidate) < PUBLIC_REPORT_LIMIT:
        return "unknown"
    spellings = transformed_passwords(password)
    if any(value in SIMULATOR_CLEARED for value in spellings):
        return "true"
    # Cleanup runs after the scanner. Certify every possible successful-scan
    # publication, including the separators between its fixed lines and report.
    for size in range(len(CLEANUP_TOKENS) + 1):
        for tokens in combinations(CLEANUP_TOKENS, size):
            cleanup = PREFIX + b"cleanup=" + (",".join(tokens) or "ok").encode("ascii") + b"\n"
            if any(value in SCAN_CLEAN_LINE + cleanup + candidate for value in spellings):
                return "true"
    return "false"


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
        result, reason = "unknown", "scanner_crashed"
        attestation = ""
        try:
            if password and args[2] in {"passed", "failed", "timeout", "voice_gate"}:
                try:
                    candidate = render_report(directory, os.environ.get("PREFLIGHT", ""), args[2])
                except FileNotFoundError:
                    reason = "raw_log_missing"
                except (OSError, LogTooLarge):
                    reason = "raw_log_unreadable"
                else:
                    result = scan_publication(candidate, password)
                    if result == "false":
                        with (directory / "public-report.log").open("xb") as output:
                            if output.write(candidate) != len(candidate):
                                raise OSError
                        attestation = hashlib.sha256(candidate).hexdigest()
            else:
                reason = "other"
        except Exception:
            # No traceback or exception message may reach this credentialed command's output.
            result, reason = "unknown", "scanner_crashed"
        print(f"false {attestation}" if result == "false" else f"unknown {reason}" if result == "unknown" else result,
              flush=True)
        return int(result != "false")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
