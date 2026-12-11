#!/usr/bin/env python3
"""Validate the dispatch, check synthetic XCTest evidence, and publish closed step records."""

from __future__ import annotations

import base64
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
from typing import BinaryIO, Iterator
from urllib.parse import quote, quote_plus

STEPS = (
    "signin_password", "list_instance", "open_instance", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
REVIEWER_STEPS = tuple(step for step in STEPS if step != "voice_consent")
FAILURES = {
    "signin_password": "config not_hittable not_signed_in password_field_not_focused",
    "list_instance": "not_found",
    "open_instance": "not_hittable wrong_landing",
    "open_conversation": "new_conversation_unavailable",
    "send_message": "not_hittable no_bubble",
    "agent_reply": "no_reply no_echo ax_unread",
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
ISSUE_CALLSITES = (
    "page_classify", "loading", "awaiting", "consent_recheck", "wrapper", "row_tap", "composer_query", "nav_query", "other",
)
READ_ONLY_CALLSITES = {"page_classify", "loading", "awaiting", "composer_query", "nav_query"}
ISSUE_KIND = rb"assertion|thrown|system|uncaught|unmatched_expected|performance|unknown_type"
ISSUE_CLASS = rb"snapshot_timeout|main_window|ax_cannot_complete|no_match|not_hittable|app_not_running|keyboard_focus|assertion_text|unrecognized"
ISSUE_RAW = (rb" issue_raw_type=([0-9]|1[0-5]|other) issue_raw_value=(none|0|[1-9][0-9]{0,3})"
             rb" issue_severity=([0-9]|unknown) issue_is_failure=(true|false|unknown)")
STEP_NAME = b"|".join(step.encode("ascii") for step in STEPS)
FIRST_ISSUE = (rb" issue_first_step=(" + STEP_NAME + rb"|between_steps|unknown)"
               rb" issue_first_phase=(row_lookup|tap|landing_probe|step_finalize|step_body|between_steps|unknown)")
POST_TAP = rb" row_tap_returned=(true|false) post_tap_nav=(left_list|still_list|unknown)"
SEND_FIELDS = (
    "source", "sheet_visible", "chat_back", "composer_empty", "marker_static", "create_failed", "first_unmet", "send_trace",
)
COMPOSER_FIELDS = (
    "value_state", "placeholder_state", "equals_ax_placeholder", "matches_known_chat_placeholder",
    "equals_draft", "value_contains_marker", "composer_len", "value_whitespace_only", "value_len_exact", "composer_match_kind",
)
SEND_GATE = rb"sheet_open|create_failed|chat_back|composer_cleared|marker|unknown"
SEND_TRACE_GATE = rb"(?:" + SEND_GATE + rb"|ready)"
SEND_TRI = rb"(true|false|unknown)"
SEND_DIAGNOSTICS = (
    rb" source=(wait|probe) sheet_visible=(true|false|unknown) chat_back=(true|false|unknown)"
    rb" composer_empty=(true|false|unknown) marker_static=([0-9]|unknown) create_failed=(true|false|unknown)"
    rb" first_unmet=(" + SEND_GATE + rb") send_trace=(5:" + SEND_TRACE_GATE
    + rb",15:" + SEND_TRACE_GATE + rb",30:" + SEND_TRACE_GATE + rb")"
    rb"(?: value_state=(nil|empty|text|non_text|unknown) placeholder_state=(absent|present|unknown)"
    rb" equals_ax_placeholder=" + SEND_TRI + rb" matches_known_chat_placeholder=" + SEND_TRI
    + rb" equals_draft=" + SEND_TRI + rb" value_contains_marker=" + SEND_TRI
    + rb" composer_len=(0|1-9|10-39|40\+|unknown)"
    + rb" value_whitespace_only=" + SEND_TRI + rb" value_len_exact=(0|1|2|3|4\+|unknown)"
    rb"(?: composer_match_kind=(text_view|text_field|none|ambiguous))?)?"
)
SEND_NOT_HITTABLE_FIELDS = (
    "target", "send_stage", "exists", "hittable", "enabled", "in_window", "in_viewport", "keyboard_up",
    "covered_by_keyboard", "covered_by_tabbar", "covered_by_cards", "composer_count",
    "home_cards_present", "scroll_needed",
)
SEND_NOT_HITTABLE_DIAGNOSTICS = (
    rb" target=(composer|send_button)"
    rb" send_stage=(composer_inspect|composer_tap|composer_draft|send_tap)"
    rb" exists=" + SEND_TRI + rb" hittable=" + SEND_TRI + rb" enabled=" + SEND_TRI
    + rb" in_window=" + SEND_TRI + rb" in_viewport=" + SEND_TRI + rb" keyboard_up=" + SEND_TRI
    + rb" covered_by_keyboard=" + SEND_TRI + rb" covered_by_tabbar=" + SEND_TRI
    + rb" covered_by_cards=" + SEND_TRI
    + rb" composer_count=(0|1|ambiguous|unknown)"
    + rb" home_cards_present=" + SEND_TRI + rb" scroll_needed=" + SEND_TRI
    + rb" send_unknowns=(" + rb",".join([rb"(?:known|budget_exhausted|late_issue|query_error|not_attempted)"] * 12) + rb")"
)
SEND_TAP_METRIC = rb"(unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
SEND_TAP_GEOMETRY_FIELDS = (
    "send_tap_x", "send_tap_y", "send_frame_x", "send_frame_y", "send_frame_w", "send_frame_h",
    "window_w", "window_h", "send_frame_settled", "send_before_tap_shot",
)
SEND_TAP_GEOMETRY_DIAGNOSTICS = (
    rb" send_tap_x=" + SEND_TAP_METRIC + rb" send_tap_y=" + SEND_TAP_METRIC
    + rb" send_frame_x=" + SEND_TAP_METRIC + rb" send_frame_y=" + SEND_TAP_METRIC
    + rb" send_frame_w=" + SEND_TAP_METRIC + rb" send_frame_h=" + SEND_TAP_METRIC
    + rb" window_w=" + SEND_TAP_METRIC + rb" window_h=" + SEND_TAP_METRIC
    + rb" send_frame_settled=" + SEND_TRI + rb" send_before_tap_shot=(ok|withheld)"
)
CONVERSATION_ENTRIES = ("home_composer", "plus_sheet")
SEND_BY_VALUES = ("hittable", "coordinate")
CONVERSATION_COUNTS = ("nav_containers", "inbox_items", "workbench_links", "new_in_bar", "new_total")
CONVERSATION_WINDOW_COUNTS = ("window_count", "window_valid_count")
CONVERSATION_DIMENSIONS = ("window_w", "window_h", "web_w", "web_h")
CONVERSATION_FRAMES = ("inbox_frame", "workbench_frame", "new1_frame", "new2_frame")
CONVERSATION_FIELDS = (
    *CONVERSATION_COUNTS, "lookup_path", "center_tapped", "sheet_title_seen", "sheet_error_seen", "no_project_seen",
    "last_unmet", "plus_tap_returned", "sheet_ready", "back_tapped_first", "landing_by",
    *CONVERSATION_WINDOW_COUNTS, *CONVERSATION_DIMENSIONS, *CONVERSATION_FRAMES,
)
CONVERSATION_COUNT = rb"(unknown|[0-9])"
BOUNDED_GEOMETRY_INTEGER = rb"(?:0|[1-9][0-9]{0,2})"
GEOMETRY_DIMENSION = rb"(unknown|" + BOUNDED_GEOMETRY_INTEGER + rb")"
GEOMETRY_FRAME = rb"(unknown|" + rb",".join((BOUNDED_GEOMETRY_INTEGER,) * 4) + rb")"
ACCOUNT_FIELDS = (
    "switch_instance_exists", "switch_instance_hittable", "avatar_exists", "avatar_hittable", "account_sheet_open",
    "entry_exists", "entry_hittable", "entry_enabled", "entry_in_window", "window_count", "window_valid_count",
    "sheet_present", "keyboard_up", "orientation", "first_unmet",
)
ACCOUNT_DIAGNOSTICS = (
    *((SEND_TRI,) * 9), CONVERSATION_COUNT, CONVERSATION_COUNT, SEND_TRI, SEND_TRI,
    rb"(portrait|landscape|unknown)", rb"(switch_instance|avatar|account_sheet|entry|unknown)",
)
ACCOUNT_ORIGIN = rb"(?:known|budget_exhausted|late_issue|query_error|not_attempted)"
ACCOUNT_ORIGINS = rb"(?: account_unknowns=(" + rb",".join([ACCOUNT_ORIGIN] * len(ACCOUNT_FIELDS)) + rb"))?"
LINE = re.compile(
    rb"\[rehearsal\] step=(" + STEP_NAME
    + rb") result=(passed|passed_with_issue|failed|skipped) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|config|not_hittable|not_signed_in|password_field_not_focused|not_found|wrong_landing|no_bubble|no_reply|"
    rb"no_echo|ax_unread|new_conversation_unavailable|unavailable|consent_state_unproven|consent_granted|"
    rb"after_failure|test_issue)"
    rb"(?: issue_phase=(none|row_lookup|tap|landing_probe|step_finalize)"
    rb" issue_type=(" + ISSUE_KIND + rb"|none)"
    rb"(?: issue_class=(" + ISSUE_CLASS + rb")"
    rb" issue_line=(absent|[1-9][0-9]{0,4}) issue_in_test_file=(true|false|unknown)"
    + ISSUE_RAW + rb" issue_callsite=(" + b"|".join(site.encode("ascii") for site in ISSUE_CALLSITES) + rb")"
    + FIRST_ISSUE + rb")?"
    rb" ax_issues=(0|[1-9][0-9]?)"
    rb" consent_tapped=(true|false) consent_outcome=(passed|not_passed|not_shown)" + POST_TAP
    + rb"(?: landing_reads=([1-3]))?)?"
    rb"(?: issue_type=(" + ISSUE_KIND + rb") issue_class=(" + ISSUE_CLASS + rb")" + ISSUE_RAW + FIRST_ISSUE + rb")?"
    rb"(?: landing=(workbench|workbench_member|sign_in_page|welcome_or_list|consent_page|other|unread)"
    rb"(?: account_signed_in=(true|false|unknown))?(?: observation=(valid|ax_issue)"
    rb"(?: bar_kinds=([a-z,-]{1,128}) nav_kinds=([a-z,]{1,40}) composer_exists=(true|false)"
    rb" keyboard_up=(true|false) listener_failure=(true|false) open_timeout=(true|false) web_error=(true|false))?)?)?"
    rb"(?: agent_bubble=(true|false|unknown))?"
    rb"(?: entry=(home_composer|plus_sheet))?"
    rb"(?:" + rb"".join(b" " + key.encode("ascii") + b"=" + CONVERSATION_COUNT for key in CONVERSATION_COUNTS)
    + rb" lookup_path=(name|semantic_nav|row_geometry|coordinate|none) center_tapped=(true|false) sheet_title_seen=(true|false)"
    rb" sheet_error_seen=(true|false) no_project_seen=(true|false)"
    rb" last_unmet=(no_project|invalid_window|web_frame_invalid|no_geometry_match|ambiguous|not_hittable|anchor_missing|tap_not_returned|"
    rb"sheet_title|sheet_not_opened|sheet_error|composer_not_ready|send_not_disabled|send_elsewhere|none)"
    rb" plus_tap_returned=(true|false|unknown) sheet_ready=(true|false|unknown)"
    rb" back_tapped_first=(true|false) landing_by=(tabbar|composer|unknown)"
    + rb"".join(b" " + key.encode("ascii") + b"=" + CONVERSATION_COUNT for key in CONVERSATION_WINDOW_COUNTS)
    + rb"".join(b" " + key.encode("ascii") + b"=" + GEOMETRY_DIMENSION for key in CONVERSATION_DIMENSIONS)
    + rb"".join(b" " + key.encode("ascii") + b"=" + GEOMETRY_FRAME for key in CONVERSATION_FRAMES)
    + rb")?"
    + rb"(?:" + SEND_DIAGNOSTICS + rb")?"
    + rb"(?:" + SEND_NOT_HITTABLE_DIAGNOSTICS + rb")?"
    rb"(?: composer_empty_by=(nil|empty|placeholder|whitespace|not_empty|unknown))?"
    rb"(?: send_by=(hittable|coordinate))?"
    + rb"(?:" + SEND_TAP_GEOMETRY_DIAGNOSTICS + rb")?"
    rb"(?:" + b"".join(b" " + key.encode("ascii") + b"=" + pattern for key, pattern in zip(ACCOUNT_FIELDS, ACCOUNT_DIAGNOSTICS))
    + ACCOUNT_ORIGINS + rb")?"
    rb"(?: issues_before=([1-9][0-9]?))?"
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
# The Account snapshot carries a bounded provenance token per field after the issue metadata.
STEP_LINE_LIMIT = 940
MAX_LOG = 32 * 1024 * 1024
SCAN_CLEAN_LINE = b"[rehearsal] password_in_public_output=false\n"
SIMULATOR_CLEARED = b"SIMULATOR_ID=\n"
SCREEN_READY_BUCKETS = ("lt256k", "256k-1m", "1m-2m", "2m-8m")
SCREEN_BUCKETS_BY_STATE = {
    "none": ("unknown",),
    "ready": SCREEN_READY_BUCKETS,
    "secure_field_present": ("unknown",),
    "secure_field_unreadable": ("unknown",),
    "capture_nil": ("unknown",),
    "png_signature": SCREEN_READY_BUCKETS,
    "png_too_large": ("gt8m",),
    "png_empty": ("lt256k",),
    "publication_unverified": ("unknown",),
}
SCREEN_RECEIPTS = tuple(f"{state} {bucket}" for state, buckets in SCREEN_BUCKETS_BY_STATE.items() for bucket in buckets)
# The post-cleanup upload can still fail. Certify both outcomes for a ready pair.
_SCREEN_PUBLIC = {"none": "screens=none", "ready": "screens=uploaded count=2"}
SCREEN_DISPOSITIONS = tuple(
    PREFIX + f"{_SCREEN_PUBLIC.get(state, f'screens=withheld reason={state}')} shot_bytes_class={bucket}\n".encode("ascii")
    for state, buckets in SCREEN_BUCKETS_BY_STATE.items()
    for bucket in buckets
)
SCREEN_ISSUE_PREFIX = b"[rehearsal-screenshot-issue]"
# The shell emits this fixed sequence after cleanup. No path or diagnostic text
# from cleanup is ever appended to the scanned report.
CLEANUP_TOKENS = ("simulator_terminate", "simulator_uninstall", "simulator_shutdown", "simulator_erase", "github_env",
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


WITHHELD_REASONS = ("alphabet", "consistency", "length", "prefix", "other")


def private_records(stream: BinaryIO, limit: int, *, prefix: bytes | tuple[bytes, ...] | None) -> Iterator[tuple[bytes, str]]:
    """Read bounded LF records; expose only fixed rejection categories alongside private bytes."""
    total = 0
    while raw := stream.readline(limit + 1):
        total += len(raw)
        candidate = prefix is None or raw.startswith(prefix)
        if len(raw) > limit:
            # Drain overlong physical lines without considering any continuation a candidate.
            while raw and not raw.endswith(b"\n") and total <= MAX_LOG:
                raw = stream.readline(limit + 1)
                total += len(raw)
            if total > MAX_LOG:
                raise LogTooLarge
            if candidate:
                yield b"", "length"
        elif total > MAX_LOG:
            raise LogTooLarge
        elif candidate:
            yield (raw[:-1], "") if raw.endswith(b"\n") else (b"", "other")


def private_lines(stream: BinaryIO, limit: int = LINE_LIMIT, *, records_only: bool = True) -> Iterator[bytes]:
    for raw, _ in private_records(stream, limit, prefix=PREFIX if records_only else None):
        yield raw


def note_withheld(counts: dict[str, int], reason: str) -> None:
    counts[reason] = min(99, counts.get(reason, 0) + 1)


def valid_open_fields(result: str, detail: str, phase: str, issue_type: str, issue_class: str, ax_issues: str,
                      tapped: str, consent: str, reads: str, landing: str, account: str, observation: str,
                      callsite: str) -> bool:
    if not phase:
        return False  # Executed open_instance must include strict issue, AX count and consent evidence.
    if (phase in ("row_lookup", "tap") or detail == "not_hittable") and ax_issues != "0":
        return False  # Those paths do not enter the read-only main landing loop.
    if detail == "test_issue":
        expected_reads = phase == "landing_probe" and result == "failed"
        if phase == "none" or issue_type == "none" or not issue_class or bool(reads) != expected_reads:
            return False
    elif phase != "none" or issue_type != "none" or issue_class or reads:
        return False
    if tapped == "true" and consent == "not_shown":
        return False
    if result == "passed_with_issue":
        return (detail == "test_issue" and phase == "landing_probe" and callsite in READ_ONLY_CALLSITES
                and landing in WORKBENCH_LANDINGS and not account and observation == "valid"
                and (tapped, consent) in {("false", "not_shown"), ("true", "passed")})
    if result == "passed":
        return (landing in WORKBENCH_LANDINGS and not (account or observation)
                and (tapped, consent) in {("true", "passed"), ("false", "not_shown")})
    if consent == "passed" or (landing == "consent_page" and consent != "not_passed"):
        return False
    if phase == "step_finalize" and not landing:
        return ax_issues == "0" and not (account or observation) and (tapped, consent) == ("false", "not_shown")
    if phase == "row_lookup" or detail == "not_hittable":
        return not (landing or account or observation) and (tapped, consent) == ("false", "not_shown")
    if phase == "tap" and tapped == "true":
        return False  # A failed instance-row tap is observed, never followed by a consent tap.
    if landing in WORKBENCH_LANDINGS:
        return not account and (
            (phase == "step_finalize" and not observation)
            or (observation == "valid" and (
                detail == "test_issue" or (detail, tapped, consent) == ("wrong_landing", "false", "not_passed")
            ))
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


CONVERSATION_BEFORE_TAP = {
    "no_project", "invalid_window", "web_frame_invalid", "no_geometry_match", "ambiguous", "not_hittable", "anchor_missing", "none",
}
HOME_CONVERSATION_UNMET = {
    "no_project", "sheet_error", "ambiguous", "composer_not_ready", "send_not_disabled", "none",
}


def valid_conversation_fields(fields: list[str], prior_landing: str, entry: str) -> bool:
    (nav, inbox, workbench, new_in_bar, new_total, lookup, tapped, title, error, no_project, unmet, returned, ready, _, landing_by,
     windows, valid_windows, window_w, window_h, web_w, web_h, *frames) = fields
    if prior_landing and landing_by != {"workbench": "composer", "workbench_member": "tabbar"}.get(prior_landing, "unknown"):
        return False
    if entry == "home_composer":
        return (
            all(value == "unknown" for value in (
                nav, inbox, workbench, new_in_bar, new_total, windows, valid_windows, window_w, window_h, web_w, web_h, *frames,
            ))
            and (lookup, tapped, title, returned, ready) == ("none", "false", "false", "unknown", "unknown")
            and (no_project == "true") == (unmet == "no_project")
            and (error == "true") == (unmet == "sheet_error")
            and unmet in HOME_CONVERSATION_UNMET
        )
    if entry != "plus_sheet":
        return False
    has_window = window_w != "unknown"
    has_web = web_w != "unknown"
    if has_window != (window_h != "unknown") or has_web != (web_h != "unknown"):
        return False
    if (windows == "unknown") != (valid_windows == "unknown"):
        return False
    if windows != "unknown" and int(valid_windows) > int(windows):
        return False
    if not (has_window or has_web) and any(frame != "unknown" for frame in frames):
        return False
    if unmet in {"invalid_window", "web_frame_invalid"} and has_web:
        return False
    if unmet == "invalid_window" and has_window:
        return False
    if lookup == "name" and (
        new_in_bar != "1" or (nav, inbox, workbench, new_total, windows, valid_windows) != ("unknown",) * 6 or has_window or has_web
    ):
        return False
    if (no_project == "true") != (unmet == "no_project"):
        return False
    if tapped == "false":
        return (lookup, returned, ready, title, error) == ("none", "unknown", "unknown", "false", "false") and unmet in CONVERSATION_BEFORE_TAP
    if lookup == "none" or (lookup != "coordinate" and new_in_bar in {"0", "unknown"}):
        return False
    if lookup == "coordinate" and landing_by not in {"composer", "tabbar"}:
        return False
    if returned == "false":
        return (ready, unmet, title, error) == ("unknown", "tap_not_returned", "false", "false")
    if returned != "true":
        return False
    if ready == "unknown":
        return (unmet, title, error) == ("none", "false", "false")
    if ready != "false":
        return False
    if unmet == "sheet_not_opened":
        return lookup == "coordinate" and title == "false" and error == "false"
    if no_project == "true":
        return True
    if error == "true":
        return unmet == "sheet_error"
    if title == "false":
        return lookup != "coordinate" and unmet == "sheet_title"
    return unmet in {"composer_not_ready", "send_not_disabled", "send_elsewhere"}


def valid_issue_source(raw_type: str, raw_value: str, first_step: str, first_phase: str, current_step: str) -> bool:
    legacy = raw_value if raw_value != "none" and int(raw_value) <= 15 else "other"
    if raw_type != legacy:
        return False
    if first_step in {"between_steps", "unknown"}:
        return first_step == first_phase
    if first_phase in {"between_steps", "unknown"} or STEPS.index(first_step) > STEPS.index(current_step):
        return False
    if first_step == "open_instance":
        return first_phase in {"row_lookup", "tap", "landing_probe", "step_finalize"}
    return first_phase == "step_body"


def valid_send_fields(fields: list[str]) -> bool:
    source, sheet, back, empty, count, create_failed, first_unmet, trace = fields
    final_trace = trace.rsplit(":", 1)[1]
    if source == "wait":
        # The decision poll short-circuits on a positive create-failed label;
        # it did not read the other four fields or a +30s probe.
        return (create_failed, first_unmet, final_trace) == ("true", "create_failed", "unknown") and all(
            field == "unknown" for field in (sheet, back, empty, count)
        )
    # Derive only the first gate positively known to be unmet. An unread
    # earlier gate must not promote a later one to "first".
    expected = "ready"
    for value, failed_value, gate in (
        (create_failed, "true", "create_failed"), (sheet, "true", "sheet_open"),
        (back, "false", "chat_back"), (empty, "false", "composer_cleared"), (count, "0", "marker"),
    ):
        if value in ("unknown", failed_value):
            expected = "unknown" if value == "unknown" else gate
            break
    # The timeout probe and the final snapshot are the same sample. Even a
    # ready sample here is diagnostic only; the decision wait already failed.
    return final_trace == expected and first_unmet == ("unknown" if expected == "ready" else expected)


def valid_composer_fields(fields: list[str]) -> bool:
    state, placeholder, ax_equal, known, draft, marker, length, whitespace, exact_len, _kind = fields
    if state not in {"empty", "text"}:
        return (ax_equal, known, draft, marker, length, whitespace, exact_len) == ("unknown",) * 7
    if placeholder == "present":
        if ax_equal not in {"true", "false"} or (state == "empty" and ax_equal == "true"):
            return False
    elif ax_equal != "unknown":
        return False
    if state == "empty":
        return (known, draft, marker, length, whitespace, exact_len) == ("false", "false", "false", "0", "true", "0")
    if whitespace == "unknown" or "unknown" in (known, draft, marker):
        return False
    if whitespace == "true" and (known, draft, marker) != ("false", "false", "false"):
        return False
    return (length == "1-9" and exact_len in {"1", "2", "3", "4+"}) or (
        length in {"10-39", "40+"} and exact_len == "4+"
    )


def valid_send_not_hittable_fields(fields: list[str], origins_raw: str) -> bool:
    (target, stage, exists, hittable, enabled, in_window, in_viewport, keyboard_up,
     covered_kb, covered_tab, covered_cards, composer_count, cards_present, scroll_needed) = fields
    expected_target = "send_button" if stage == "send_tap" else "composer"
    if target != expected_target:
        return False
    if keyboard_up == "false" and in_viewport == "true" and covered_kb != "false":
        return False
    if cards_present == "false" and covered_cards != "false":
        return False
    probed = (
        exists, hittable, enabled, in_window, in_viewport, keyboard_up,
        covered_kb, covered_tab, covered_cards, composer_count, cards_present, scroll_needed,
    )
    origins = origins_raw.split(",")
    return len(origins) == len(probed) and all(
        (value == "unknown") == (origin != "known") for value, origin in zip(probed, origins)
    )


def valid_send_tap_geometry_fields(fields: list[str], send_by: str) -> bool:
    tap_x, tap_y, _fx, _fy, _fw, _fh, win_w, win_h, _settled, _shot = fields
    if (tap_x == "unknown") != (tap_y == "unknown"):
        return False
    if (win_w == "unknown") != (win_h == "unknown"):
        return False
    if send_by == "coordinate" and tap_x == "unknown":
        return False
    return True


def read_steps(stream: BinaryIO) -> tuple[dict[str, tuple[str, int, str, str]], dict[str, int]]:
    # XCTest chatter is outside the reserved protocol. Only reserved-marker lines are records.
    records = {}
    withheld: dict[str, int] = {}
    # `last_index` advances only on an accepted row; a withheld row cannot set the failure latch.
    last_index = -1
    failed = False
    continued = False
    prior_landing = ""
    last_issues = 0
    for raw, reason in private_records(stream, STEP_LINE_LIMIT, prefix=PREFIX[:-1]):
        if reason or not raw.startswith(PREFIX):
            note_withheld(withheld, reason or "prefix")
            continue
        match = LINE.fullmatch(raw)
        if match is None:
            note_withheld(withheld, "alphabet")
            continue
        (step, result, ms, detail, phase, kind, issue_class, issue_line, issue_in_test_file, issue_raw_type,
         issue_raw_value, severity, is_failure, issue_callsite, first_step, first_phase, ax_issues, tapped, consent,
         row_returned, post_tap, reads, other_kind, other_class, other_raw_type, other_raw_value, other_severity,
         other_is_failure, other_first_step, other_first_phase,
         landing, account, observation, *tail) = (
            (field or b"").decode("ascii") for field in match.groups()
        )
        page = tail[:len(PAGE_FIELDS)]
        agent_bubble, entry, *diagnostics = tail[len(PAGE_FIELDS):]
        tail_start = len(diagnostics) - len(ACCOUNT_FIELDS) - len(SEND_TAP_GEOMETRY_FIELDS) - 4
        empty_by, send_by, *rest_tail = diagnostics[tail_start:]
        send_geom = rest_tail[:len(SEND_TAP_GEOMETRY_FIELDS)]
        *account_diag, account_origins, issues_before = rest_tail[len(SEND_TAP_GEOMETRY_FIELDS):]
        diagnostics = diagnostics[:tail_start]
        conversation = diagnostics[:len(CONVERSATION_FIELDS)]
        send_start = len(CONVERSATION_FIELDS)
        composer_start = send_start + len(SEND_FIELDS)
        not_hittable_start = composer_start + len(COMPOSER_FIELDS)
        send = diagnostics[send_start:composer_start]
        composer = diagnostics[composer_start:not_hittable_start]
        send_not_hittable = diagnostics[not_hittable_start:not_hittable_start + len(SEND_NOT_HITTABLE_FIELDS)]
        send_not_hittable_origins = diagnostics[not_hittable_start + len(SEND_NOT_HITTABLE_FIELDS)]
        index = STEPS.index(step)
        if index <= last_index:
            note_withheld(withheld, "consistency")
            continue
        if failed:
            valid = (result, detail) == ("skipped", "after_failure")
        elif (result, detail) == ("skipped", "after_failure"):
            # A withheld/missing earlier step may be the failure that caused this skip.
            valid = index > len(records)
        elif result == "passed":
            valid = detail == "ok"
        elif result == "passed_with_issue":
            valid = (step == "open_instance" and detail == "test_issue"
                     and all(records.get(key, (None,))[0] == "passed" for key in STEPS[:2]))
        elif result == "failed":
            valid = detail == "test_issue" or detail in FAILURES[step].split()
        else:
            valid = step == "voice_consent" and detail in ("unavailable", "consent_state_unproven", "consent_granted")
        if step == "open_instance" and result != "skipped":
            valid = valid and valid_open_fields(result, detail, phase, kind, issue_class, ax_issues, tapped, consent,
                                                reads, landing, account, observation, issue_callsite)
            valid = valid and not other_kind
            if issue_raw_value:
                valid = valid and valid_issue_source(issue_raw_type, issue_raw_value, first_step, first_phase, step)
            if result in {"passed", "passed_with_issue"}:
                valid = valid and (row_returned, post_tap) == ("true", "left_list")
            if row_returned == "false":
                valid = valid and post_tap == "unknown"
            if phase == "row_lookup" or detail == "not_hittable":
                valid = valid and row_returned == "false"
            if page[0]:
                valid = (valid and result == "failed" and ordered_kinds(page[0], BAR_KINDS)
                         and ordered_kinds(page[1], NAV_KINDS))
        else:
            valid = valid and not (phase or landing)  # The regex nests other open-instance fields under these two.
            needs_issue = (result, detail) == ("failed", "test_issue") and step != "open_instance"
            valid = valid and bool(other_kind) == needs_issue
            if other_kind:
                valid = valid and valid_issue_source(other_raw_type, other_raw_value, other_first_step, other_first_phase, step)
        if step == "agent_reply" and result != "skipped":
            expected_bubble = {"no_reply": "false", "no_echo": "true", "ax_unread": "unknown"}.get(detail)
            valid = valid and bool(agent_bubble) and (expected_bubble is None or agent_bubble == expected_bubble)
        else:
            valid = valid and not agent_bubble
        needs_entry = step == "open_conversation" and (
            result == "passed" or (result, detail) == ("failed", "new_conversation_unavailable")
        )
        valid = valid and bool(entry) == needs_entry
        needs_conversation = (step, result, detail) == ("open_conversation", "failed", "new_conversation_unavailable")
        valid = valid and bool(conversation[0]) == needs_conversation
        if needs_conversation:
            valid = valid and valid_conversation_fields(conversation, prior_landing, entry)
        needs_send = (step, result, detail) == ("send_message", "failed", "no_bubble")
        valid = valid and bool(send[0]) == needs_send
        if needs_send:
            valid = valid and valid_send_fields(send)
            needs_composer = send[0] == "probe" and send[6] == "composer_cleared"
            valid = valid and bool(composer[0]) == needs_composer
            if needs_composer:
                valid = valid and valid_composer_fields(composer)
        needs_send_not_hittable = (step, result, detail) == ("send_message", "failed", "not_hittable")
        valid = valid and bool(send_not_hittable[0]) == needs_send_not_hittable
        if needs_send_not_hittable:
            valid = valid and valid_send_not_hittable_fields(send_not_hittable, send_not_hittable_origins)
        valid = valid and bool(empty_by) == (step == "send_message")
        valid = valid and bool(send_by) == (step == "send_message" and result != "skipped")
        needs_send_geom = step == "send_message" and (result == "failed" or send_by == "coordinate")
        valid = valid and bool(send_geom[0]) == needs_send_geom
        if needs_send_geom:
            valid = valid and valid_send_tap_geometry_fields(send_geom, send_by)
        if step == "send_message":
            if result == "passed":
                valid = valid and empty_by in {"nil", "empty", "placeholder", "whitespace"}
            elif not needs_send or send[0] == "wait":
                valid = valid and empty_by == "unknown"
            if needs_send_not_hittable:
                valid = valid and send_by == "hittable"
        valid = valid and bool(account_diag[0]) == (step == "account_and_data" and result == "failed")
        if account_diag[0]:
            count_windows, count_valid = account_diag[9:11]
            if count_windows != "unknown" and count_valid != "unknown":
                valid = valid and int(count_valid) <= int(count_windows)
            valid = valid and account_diag[-1] in {
                "not_hittable": {"switch_instance", "avatar", "unknown"},
                "not_found": {"account_sheet", "entry", "unknown"},
                "test_issue": {"unknown"},
            }.get(detail, set())
            if account_origins:
                origins = account_origins.split(",")
                valid = valid and all((value == "unknown") == (origin != "known")
                                      for value, origin in zip(account_diag, origins))
                if detail == "test_issue":
                    valid = valid and origins[-1] in {"late_issue", "not_attempted"}
        count = int(issues_before) if issues_before else 0
        if continued:
            valid = valid and count >= max(1, last_issues)
            if (result, detail) not in (("failed", "test_issue"), ("skipped", "after_failure")):
                # A second strict issue must stop the path, not permit another UI action.
                valid = valid and count == 1
        else:
            valid = valid and not issues_before
        if not valid:
            note_withheld(withheld, "consistency")
            continue
        continued |= result == "passed_with_issue"
        if step == "open_instance" and result in ("passed", "passed_with_issue"):
            prior_landing = landing
        last_issues = count
        failed |= result == "failed" or detail == "after_failure"
        last_index = index
        suffix = "".join(
            f" {key}={value}" for key, value in (
                ("issue_phase", phase), ("issue_type", kind), ("issue_class", issue_class),
                ("issue_line", issue_line), ("issue_in_test_file", issue_in_test_file), ("issue_raw_type", issue_raw_type),
                ("issue_raw_value", issue_raw_value), ("issue_severity", severity), ("issue_is_failure", is_failure),
                ("issue_callsite", issue_callsite),
                ("issue_first_step", first_step), ("issue_first_phase", first_phase), ("ax_issues", ax_issues),
                ("consent_tapped", tapped), ("consent_outcome", consent),
                ("row_tap_returned", row_returned), ("post_tap_nav", post_tap), ("landing_reads", reads),
                ("issue_type", other_kind), ("issue_class", other_class), ("issue_raw_type", other_raw_type),
                ("issue_raw_value", other_raw_value), ("issue_severity", other_severity), ("issue_is_failure", other_is_failure),
                ("issue_first_step", other_first_step), ("issue_first_phase", other_first_phase),
                ("landing", landing), ("account_signed_in", account), ("observation", observation),
                *zip(PAGE_FIELDS, page),  # Length checked above; macOS system Python 3.9 has no strict=.
                ("agent_bubble", agent_bubble), ("entry", entry), *zip(CONVERSATION_FIELDS, conversation),
                *zip(SEND_FIELDS, send), *zip(COMPOSER_FIELDS, composer),
                *zip(SEND_NOT_HITTABLE_FIELDS, send_not_hittable), ("send_unknowns", send_not_hittable_origins),
                ("composer_empty_by", empty_by), ("send_by", send_by),
                *zip(SEND_TAP_GEOMETRY_FIELDS, send_geom), *zip(ACCOUNT_FIELDS, account_diag),
                ("account_unknowns", account_origins), ("issues_before", issues_before),
            ) if value
        )
        records[step] = (result, int(ms), detail, suffix)
    return records, withheld


def parse_voice_match(match: re.Match[bytes]) -> tuple[str, int, int, str, int, str] | None:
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


def read_voice(log: Path) -> tuple[tuple[str, int, int, str, int, str], dict[str, int], bool]:
    voice = None
    withheld: dict[str, int] = {}
    output_failed = False
    try:
        with open_log(log) as stream:
            # Unlike mixed XCTest stdout, this file is reserved for protocol records only.
            for raw, reason in private_records(stream, LINE_LIMIT, prefix=None):
                if reason or not raw.startswith(PREFIX):
                    note_withheld(withheld, reason or "prefix")
                elif raw == VOICE_OUTPUT_ERROR:
                    if voice is not None and not output_failed:
                        output_failed = True
                    else:
                        note_withheld(withheld, "consistency")
                elif (match := VOICE_LINE.fullmatch(raw)) is None:
                    note_withheld(withheld, "alphabet")
                elif voice is not None or (parsed := parse_voice_match(match)) is None:
                    note_withheld(withheld, "consistency")
                else:
                    voice = parsed
    except FileNotFoundError:
        pass  # Voice is independent of the UI evidence.
    except (OSError, LogTooLarge):
        return ("failed", 0, 0, "false", 0, "unreadable_evidence"), {}, False
    return voice or MISSING_VOICE, withheld, output_failed


LIFECYCLE_ENTERED = b"[rehearsal-lifecycle] event=test_entered"
LIFECYCLE_LAUNCH_RETURNED = b"[rehearsal-lifecycle] event=app_launch_returned"
XCODE_WAIT_STATES = {"exited", "signal", "timeout", "unknown"}


def missing_ui_lifecycle(directory: Path, xcode_wait: str) -> str:
    # Missing or malformed evidence is not proof that a boundary was not crossed.
    entered = launched = "unknown"
    first = second = 0
    try:
        with open_log(directory / "raw-rehearsal.log") as stream:
            for row in private_lines(stream, records_only=False):
                if row == LIFECYCLE_ENTERED:
                    first = min(2, first + 1)
                elif row == LIFECYCLE_LAUNCH_RETURNED:
                    second = min(2, second + 1) if first == 1 else 2
        if first == 1:
            entered = "true"
            if second == 1:
                launched = "true"
    except (OSError, LogTooLarge):
        pass
    readable = "unknown"
    bundle = directory / "Rehearsal.xcresult"
    if bundle.is_dir() and not bundle.is_symlink():
        try:
            probe = subprocess.run(
                ["/usr/bin/xcrun", "xcresulttool", "get", "test-results", "tests", "--path", str(bundle)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                env={key: os.environ[key] for key in ("PATH", "DEVELOPER_DIR") if key in os.environ}, check=False,
            )
            if probe.returncode == 0:
                readable = "true"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return (f"[rehearsal] xctest_lifecycle detail=missing_evidence test_entered={entered}"
            f" app_launch_returned={launched} xcresult_readable={readable} xcode_wait={xcode_wait}\n")


DEVICES = frozenset({"iphone-18-pro-max", "iphone-17e", "ipad-a16"})
WINDOW_PREFIX = b"[rehearsal-window]"
WINDOW = re.compile(rb"\[rehearsal-window\] screen_w=([1-9][0-9]{0,3}) screen_h=([1-9][0-9]{0,3})")


def read_window(stream: BinaryIO) -> tuple[int, int]:
    size = (0, 0)
    seen = False
    for raw, reason in private_records(stream, 64, prefix=WINDOW_PREFIX):
        if seen or reason or (match := WINDOW.fullmatch(raw)) is None:
            return (0, 0)
        w, h = (int(value) for value in match.groups())
        if not 1 <= w < h <= 4096:
            return (0, 0)
        size, seen = (w, h), True
    return size


COMPLETION_PREFIX = b"[rehearsal-completion]"
COMPLETION = re.compile(rb"\[rehearsal-completion\] strict_issues=(0|1|multiple)")
FINAL_STEP_PREFIX = PREFIX + b"step=delete_account_entry "


def read_submission_end(stream: BinaryIO) -> tuple[str | None, bool]:
    """Verify a unique completion receipt after the last step; keep it private."""
    count = None
    final_step_seen = receipt_seen = invalid = screenshot_issue = False
    prefixes = (FINAL_STEP_PREFIX, COMPLETION_PREFIX, SCREEN_ISSUE_PREFIX)
    for row, problem in private_records(stream, STEP_LINE_LIMIT, prefix=prefixes):
        if problem:
            # A rejected reserved row cannot be identified after the bounded reader drains it.
            invalid = True
        elif row.startswith(SCREEN_ISSUE_PREFIX):
            screenshot_issue = True
        elif row.startswith(FINAL_STEP_PREFIX):
            invalid |= receipt_seen or final_step_seen
            final_step_seen = True
        else:
            match = COMPLETION.fullmatch(row)
            invalid |= receipt_seen or not final_step_seen or match is None
            receipt_seen = True
            if match:
                count = match[1].decode("ascii")
    return (None if invalid else count), screenshot_issue


def step_fields(suffix: str) -> dict[str, str]:
    return dict(token.split("=", 1) for token in suffix.split())


def submission_verdict(steps: dict[str, tuple[str, dict[str, str]]], *, password_in_public_output: str,
                       cleanup: str, preflight: str, ui_withheld: bool = False, device: str | None = None,
                       window_size: tuple[int, int] = (0, 0), status: str | None = None,
                       xcode_wait: str | None = None, final_strict_issues: str | None = None,
                       strict_screenshot_issue: bool = False) -> bytes:
    # `counts` does not mean issue-free: every reviewer step has positive evidence,
    # and the only allowed limits are the declared raw-102 landing-probe limit and
    # the guarded single center-coordinate Send fallback (`send_by=coordinate`).
    # Voice probes and descriptive diagnostics (e.g. severity or agent_bubble) are not gates.
    reason = None
    has_102_limit = False
    has_coordinate_limit = False
    if password_in_public_output != "false":
        reason = "publication_unverified"
    elif cleanup != "ok":
        reason = "cleanup"
    elif preflight != "clean":
        reason = "preflight_not_clean"
    elif device == "ipad-a16" and not 1 <= window_size[0] < window_size[1] <= 4096:
        reason = "window_unobserved"
    elif strict_screenshot_issue:
        reason = "unallowed_issue"
    elif ui_withheld:
        reason = "ui_records_withheld"
    else:
        for step in REVIEWER_STEPS:
            result, fields = steps.get(step, ("unknown", {}))
            if result == "passed_with_issue" and step == "open_instance":
                allowed = {
                    "issue_raw_value": "102", "issue_callsite": "page_classify",
                    "issue_first_step": "open_instance", "issue_first_phase": "landing_probe", "row_tap_returned": "true",
                    "post_tap_nav": "left_list", "landing": "workbench",
                }
                if not all(fields.get(key) == value for key, value in allowed.items()):
                    reason = "unallowed_issue"
                    break
                has_102_limit = True
            elif result != "passed":
                reason = "reviewer_step_unproven"
                break
            if step == "open_conversation":
                entry = fields.get("entry")
                if (status is not None and entry not in CONVERSATION_ENTRIES) or (
                    entry is not None and entry not in CONVERSATION_ENTRIES
                ):
                    reason = "reviewer_step_unproven"
                    break
            if step == "send_message":
                send_by = fields.get("send_by")
                if (status is not None and send_by not in SEND_BY_VALUES) or (
                    send_by is not None and send_by not in SEND_BY_VALUES
                ):
                    reason = "reviewer_step_unproven"
                    break
                if send_by == "coordinate":
                    has_coordinate_limit = True
            if (fields.get("ax_issues", "0") != "0"
                    or fields.get("issues_before", "0") not in ({"0", "1"} if has_102_limit else {"0"})
                    or (result == "passed" and (fields.get("issue_type", "none") != "none" or "issue_raw_value" in fields))):
                reason = "unallowed_issue"
                break
    # Historical already-scanned rows have no run status/receipt and are replayed only
    # by the fixture test. A live report always requires independent end evidence.
    if not reason and status is not None:
        expected_count = "1" if has_102_limit else "0"
        if final_strict_issues == "multiple" or final_strict_issues == "1" and expected_count == "0":
            reason = "unallowed_issue"
        elif (final_strict_issues != expected_count or xcode_wait != "exited"
              or status not in ({"passed", "failed"} if has_102_limit else {"passed"})):
            reason = "xctest_unproven"
    limits = []
    if has_102_limit:
        limits.append("issue_102_landing_probe")
    if has_coordinate_limit:
        limits.append("send_by_coordinate")
    limit = "+".join(limits) or "none"
    tokens = f"fails reason={reason}" if reason else f"counts limit={limit}"
    return PREFIX + f"verdict={tokens}\n".encode("ascii")


def render_report(directory: Path, preflight: str, status: str, xcode_wait: str | None = None,
                  device: str | None = None, *, submission: bool = False) -> bytes:
    if device is not None and device not in DEVICES:
        raise ValueError
    # Called only by the scanner. Voice can produce evidence even if its
    # consent gate prevented XCTest from running.
    records = {}
    ui_withheld: dict[str, int] = {}
    ui_ran = status != "voice_gate"
    width = height = 0
    final_strict_issues = None
    strict_screenshot_issue = False
    if ui_ran:
        with open_log(directory / "raw-rehearsal.log") as stream:
            records, ui_withheld = read_steps(stream)
            if submission:
                stream.seek(0)
                final_strict_issues, strict_screenshot_issue = read_submission_end(stream)
            if device is not None:
                stream.seek(0)
                width, height = read_window(stream)
    voice_data, voice_withheld, voice_output_failed = read_voice(directory / "voice.log")
    withheld = min(99, sum(ui_withheld.values()) + sum(voice_withheld.values()))
    voice, http, chars, words, ms, detail = voice_data
    preflight_result = "clean" if preflight == "success" else "not_clean"
    rows = [f"[rehearsal] password_preflight_result={preflight_result}\n",
            f"[rehearsal] step={VOICE_STEP} result={voice} http={http} chars={chars} "
            f"words_match={words} ms={ms} detail={detail}\n"]
    if device is not None:
        rows.append(f"[rehearsal] device={device} screen_w={width} screen_h={height}\n")
    if voice_output_failed:
        rows.append(VOICE_OUTPUT_ERROR.decode("ascii") + "\n")
    if not ui_ran:
        rows.append("[rehearsal] ui_not_run=voice_gate\n")
    if status == "timeout":
        rows.append("[rehearsal] xctest=timeout\n")
    if ui_ran and xcode_wait is not None and any(step not in records for step in STEPS):
        rows.append(missing_ui_lifecycle(directory, xcode_wait))
    ui_failure = "none"
    for step in STEPS:
        result, ms, detail, observation = (records.get(step, ("failed", 0, "missing_evidence", "")) if ui_ran
                                           else ("skipped", 0, "after_failure", ""))
        if step == "send_message" and step not in records:
            observation = " composer_empty_by=unknown"
        if result in ("failed", "passed_with_issue") and ui_failure == "none":
            ui_failure = step
        rows.append(f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{observation}\n")
    if withheld:
        rows.append(f"[rehearsal] lines_withheld={withheld}\n")
        for source, counts in (("ui", ui_withheld), ("voice", voice_withheld)):
            for reason in WITHHELD_REASONS:
                if count := counts.get(reason, 0):
                    rows.append(f"[rehearsal] withheld_reason={reason} source={source} count={count}\n")
    # A continued strict issue remains the run's failure even if later evidence is red too.
    continued = records.get("open_instance", (None,))[0] == "passed_with_issue"
    failed_step = VOICE_STEP if voice == "failed" and not continued else ui_failure
    if failed_step == "none" and preflight != "success":
        failed_step = "preflight_not_clean"
    if failed_step == "none" and voice_output_failed:
        failed_step = VOICE_STEP
    if failed_step == "none" and status != "passed":
        failed_step = "test_error" if ui_ran else "voice_gate"
    if failed_step == "none" and withheld:
        failed_step = "lines_withheld"
    if failed_step == "none" and device == "ipad-a16" and not width:
        failed_step = "compatibility_window"
    overall = "passed" if failed_step == "none" else "failed"
    rows.append(f"[rehearsal] overall={overall} failed_step={failed_step}\n")
    body = "".join(rows).encode("ascii")
    if not submission:
        return body
    # Private staging frame: two verdict lines (cleanup ok / failed), then one
    # shared report body. Nothing publishes these alternatives together.
    steps = {step: (row[0], step_fields(row[3])) for step, row in records.items()}
    return b"".join(
        submission_verdict(steps, password_in_public_output="false", cleanup=cleanup,
                           preflight=preflight_result, ui_withheld=bool(ui_withheld), device=device,
                           window_size=(width, height), status=status, xcode_wait=xcode_wait,
                           final_strict_issues=final_strict_issues, strict_screenshot_issue=strict_screenshot_issue)
        for cleanup in ("ok", "failed")
    ) + body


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
    command_lines = (SIMULATOR_CLEARED, *(f"screens={value}\n".encode("ascii") for value in SCREEN_RECEIPTS))
    if any(value in line for line in command_lines for value in spellings):
        return "true"
    # Cleanup and upload run after the scanner. Cover the report and every fixed
    # screenshot outcome, including any match spanning the report's final LF.
    clean_verdict, failed_verdict, body = candidate.split(b"\n", 2)
    for size in range(len(CLEANUP_TOKENS) + 1):
        for tokens in combinations(CLEANUP_TOKENS, size):
            cleanup = PREFIX + b"cleanup=" + (",".join(tokens) or "ok").encode("ascii") + b"\n"
            verdict = failed_verdict if tokens else clean_verdict
            public = SCAN_CLEAN_LINE + cleanup + verdict + b"\n" + body
            for value in spellings:
                if value in public or any(value in (public[-len(value):] + line) for line in SCREEN_DISPOSITIONS):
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


ACCOUNT_SCREEN_NAMES = ("previous_step.png", "account_step_failed.png")
SEND_SCREEN_NAMES = ("send_before_tap.png", "send_after_tap.png")
SCREEN_PAIRS = {"account": ACCOUNT_SCREEN_NAMES, "send": SEND_SCREEN_NAMES}
SCREEN_NAMES = (*ACCOUNT_SCREEN_NAMES, *SEND_SCREEN_NAMES)
SCREEN_LIMIT = 8 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SCREEN_UNVERIFIED = "publication_unverified unknown"


def stage_failure_screens(source: Path, destination: Path, kind: str = "account") -> str:
    """Stage an all-or-nothing pair from the private XCTest writer, never read the result bundle."""
    expected_names = SCREEN_PAIRS.get(kind)
    if expected_names is None or source.is_symlink() or not source.is_dir():
        return SCREEN_UNVERIFIED
    try:
        names = {entry.name for entry in source.iterdir()}
        with open_log(source / "screens.status") as receipt:
            raw = receipt.read(max(map(len, SCREEN_RECEIPTS)) + 2)
        if not raw.endswith(b"\n"):
            return SCREEN_UNVERIFIED
        status = raw[:-1].decode("ascii")
        if status not in SCREEN_RECEIPTS:
            return SCREEN_UNVERIFIED
        state, bucket = status.split(" ")
        if state != "ready":
            return status if state != "none" and names == {"screens.status"} else SCREEN_UNVERIFIED
        if names != {"screens.status", *expected_names}:
            return SCREEN_UNVERIFIED
        images = []
        for name in expected_names:
            with open_log(source / name) as image:
                data = image.read(SCREEN_LIMIT + 1)
            if not len(PNG_SIGNATURE) < len(data) <= SCREEN_LIMIT or not data.startswith(PNG_SIGNATURE):
                return SCREEN_UNVERIFIED
            images.append(data)
        size = max(map(len, images))
        boundaries = (256 * 1024, 1024 * 1024, 2 * 1024 * 1024)
        if bucket != SCREEN_READY_BUCKETS[sum(size >= limit for limit in boundaries)]:
            return SCREEN_UNVERIFIED
        destination.mkdir(mode=0o700)
        try:
            for name, data in zip(expected_names, images):
                with (destination / name).open("xb") as image:
                    if image.write(data) != len(data):
                        raise OSError
        except OSError:
            # We created this directory; remove only the two exact names we could have written.
            for name in expected_names:
                (destination / name).unlink(missing_ok=True)
            destination.rmdir()
            return SCREEN_UNVERIFIED
        return status
    except (OSError, UnicodeDecodeError, LogTooLarge):
        return SCREEN_UNVERIFIED


def main(args: list[str]) -> int:
    if len(args) in (3, 4) and args[0] == "stage-failure-screens":
        kind = args[3] if len(args) == 4 else "account"
        print(stage_failure_screens(Path(args[1]), Path(args[2]), kind))
        return 0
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
    if len(args) in (3, 4, 5) and args[0] == "scan-password":
        password = os.environ.pop("TEST_RUNNER_REHEARSAL_PASSWORD", "")
        directory = Path(args[1])
        result, reason = "unknown", "scanner_crashed"
        attestation = ""
        xcode_wait = args[3] if len(args) >= 4 else None
        device = args[4] if len(args) == 5 else None
        wait_valid = xcode_wait is None or (
            xcode_wait in XCODE_WAIT_STATES
            and (xcode_wait == "timeout") == (args[2] == "timeout")
            and (args[2] != "passed" or xcode_wait == "exited")
            and (args[2] != "voice_gate" or xcode_wait == "unknown")
        )
        try:
            if (password and wait_valid and (device is None or device in DEVICES)
                    and args[2] in {"passed", "failed", "timeout", "voice_gate"}):
                try:
                    candidate = render_report(directory, os.environ.get("PREFLIGHT", ""), args[2], xcode_wait, device,
                                              submission=True)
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
