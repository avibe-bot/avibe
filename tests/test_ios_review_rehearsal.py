"""Public log grammar, synthetic evidence, and the workflow's credential boundary."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from textwrap import dedent
from urllib.parse import quote, quote_plus

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ios-review-rehearsal.yml"
SCRIPT = ROOT / "ios/scripts/review_rehearsal.py"
SPEC = importlib.util.spec_from_file_location("review_rehearsal", SCRIPT)
assert SPEC and SPEC.loader
rehearsal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rehearsal)

STEPS = (
    "signin_password", "list_instance", "open_instance", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
LINE = re.compile(
    r"\[rehearsal\] step=(?:" + "|".join(STEPS) + r") result=(?:passed|passed_with_issue|failed|skipped) ms=[0-9]{1,6} "
    r"detail=(?:ok|unavailable|after_failure|config|not_hittable|not_signed_in|not_found|wrong_landing|"
    r"consent_state_unproven|consent_granted|no_bubble|no_reply|no_echo|ax_unread|test_issue|missing_evidence|"
    r"password_field_not_focused|new_conversation_unavailable)"
    r"(?: issue_phase=(?:none|row_lookup|tap|landing_probe|step_finalize)"
    r" issue_type=(?:assertion|thrown|system|uncaught|unmatched_expected|performance|unknown_type|none)"
    r"(?: issue_class=(?:snapshot_timeout|main_window|ax_cannot_complete|no_match|not_hittable|app_not_running|"
    r"keyboard_focus|assertion_text|unrecognized) issue_line=(?:absent|[1-9][0-9]{0,4})"
    r" issue_in_test_file=(?:true|false|unknown) issue_raw_type=(?:[0-9]|1[0-5]|other)"
    r" issue_raw_value=(?:none|0|[1-9][0-9]{0,3})"
    r" issue_severity=(?:[0-9]|unknown) issue_is_failure=(?:true|false|unknown)"
    r" issue_callsite=(?:page_classify|loading|awaiting|consent_recheck|wrapper|row_tap|composer_query|nav_query|other)"
    r" issue_first_step=[a-z_]+ issue_first_phase=[a-z_]+)?"
    r" ax_issues=(?:0|[1-9][0-9]?)"
    r" consent_tapped=(?:true|false) consent_outcome=(?:passed|not_passed|not_shown)"
    r" row_tap_returned=(?:true|false) post_tap_nav=(?:left_list|still_list|unknown)(?: landing_reads=[1-3])?)?"
    r"(?: issue_type=[a-z_]+ issue_class=[a-z_]+ issue_raw_type=(?:[0-9]|1[0-5]|other)"
    r" issue_raw_value=(?:none|0|[1-9][0-9]{0,3})"
    r" issue_severity=(?:[0-9]|unknown) issue_is_failure=(?:true|false|unknown) issue_first_step=[a-z_]+ issue_first_phase=[a-z_]+)?"
    r"(?: landing=(?:workbench|workbench_member|sign_in_page|welcome_or_list|consent_page|other|unread)"
    r"(?: account_signed_in=(?:true|false|unknown))?(?: observation=(?:valid|ax_issue)"
    r"(?: bar_kinds=[a-z,-]+ nav_kinds=[a-z,]+ composer_exists=(?:true|false) keyboard_up=(?:true|false)"
    r" listener_failure=(?:true|false) open_timeout=(?:true|false) web_error=(?:true|false))?)?)?"
    r"(?: agent_bubble=(?:true|false|unknown))?"
    r"(?: entry=(?:home_composer|plus_sheet))?"
    r"(?: nav_containers=(?:unknown|[0-9]) inbox_items=(?:unknown|[0-9]) workbench_links=(?:unknown|[0-9])"
    r" new_in_bar=(?:unknown|[0-9]) new_total=(?:unknown|[0-9])"
    r" lookup_path=(?:name|semantic_nav|row_geometry|coordinate|none) center_tapped=(?:true|false) sheet_title_seen=(?:true|false)"
    r" sheet_error_seen=(?:true|false) no_project_seen=(?:true|false)"
    r" last_unmet=(?:no_project|invalid_window|web_frame_invalid|no_geometry_match|ambiguous|not_hittable|anchor_missing|tap_not_returned|"
    r"sheet_title|sheet_not_opened|sheet_error|composer_not_ready|send_not_disabled|send_elsewhere|none)"
    r" plus_tap_returned=(?:true|false|unknown) sheet_ready=(?:true|false|unknown)"
    r" back_tapped_first=(?:true|false) landing_by=(?:tabbar|composer|unknown)"
    r" window_count=(?:unknown|[0-9]) window_valid_count=(?:unknown|[0-9])"
    r" window_w=(?:unknown|[0-9]{1,3}) window_h=(?:unknown|[0-9]{1,3})"
    r" web_w=(?:unknown|[0-9]{1,3}) web_h=(?:unknown|[0-9]{1,3})"
    r" inbox_frame=(?:unknown|[0-9]{1,3}(?:,[0-9]{1,3}){3}) workbench_frame=(?:unknown|[0-9]{1,3}(?:,[0-9]{1,3}){3})"
    r" new1_frame=(?:unknown|[0-9]{1,3}(?:,[0-9]{1,3}){3}) new2_frame=(?:unknown|[0-9]{1,3}(?:,[0-9]{1,3}){3}))?"
    r"(?: source=(?:wait|probe) sheet_visible=(?:true|false|unknown) chat_back=(?:true|false|unknown)"
    r" composer_empty=(?:true|false|unknown) marker_static=(?:[0-9]|unknown) create_failed=(?:true|false|unknown)"
    r" first_unmet=(?:sheet_open|create_failed|chat_back|composer_cleared|marker|unknown)"
    r" send_trace=5:[a-z_]+,15:[a-z_]+,30:[a-z_]+"
    r"(?: value_state=(?:nil|empty|text|non_text|unknown) placeholder_state=(?:absent|present|unknown)"
    r" equals_ax_placeholder=(?:true|false|unknown) matches_known_chat_placeholder=(?:true|false|unknown)"
    r" equals_draft=(?:true|false|unknown) value_contains_marker=(?:true|false|unknown)"
    r" composer_len=(?:0|1-9|10-39|40\+|unknown)"
    r" value_whitespace_only=(?:true|false|unknown) value_len_exact=(?:0|1|2|3|4\+|unknown)"
    r"(?: composer_match_kind=(?:text_view|text_field|none|ambiguous))?)?)?"
    r"(?: target=(?:composer|send_button) send_stage=(?:composer_inspect|composer_tap|composer_draft|send_tap)"
    r" exists=(?:true|false|unknown) hittable=(?:true|false|unknown) enabled=(?:true|false|unknown)"
    r" in_window=(?:true|false|unknown) in_viewport=(?:true|false|unknown) keyboard_up=(?:true|false|unknown)"
    r" covered_by_keyboard=(?:true|false|unknown) covered_by_tabbar=(?:true|false|unknown)"
    r" covered_by_cards=(?:true|false|unknown) composer_count=(?:0|1|ambiguous|unknown)"
    r" home_cards_present=(?:true|false|unknown) scroll_needed=(?:true|false|unknown)"
    r" send_unknowns=(?:known|budget_exhausted|late_issue|query_error|not_attempted)"
    r"(?:,(?:known|budget_exhausted|late_issue|query_error|not_attempted)){11})?"
    r"(?: composer_empty_by=(?:nil|empty|placeholder|whitespace|not_empty|unknown))?"
    r"(?: send_by=(?:hittable|coordinate))?"
    r"(?: send_tap_x=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_tap_y=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_frame_x=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_frame_y=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_frame_w=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_frame_h=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" window_w=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" window_h=(?:unknown|0|[1-9][0-9]{0,2}|1[0-9]{3}|2000)"
    r" send_frame_settled=(?:true|false|unknown) send_before_tap_shot=(?:ok|withheld))?"
    r"(?: issues_before=[1-9][0-9]?)?"
)
SUMMARY = re.compile(
    r"\[rehearsal\] overall=(?:passed|failed) failed_step=(?:none|voice_transcribe|preflight_not_clean|test_error|lines_withheld|"
    + "|".join(STEPS) + ")"
)
UNVERIFIED_VERDICT = b"[rehearsal] verdict=fails reason=publication_unverified\n"
VOICE_PASS = b"[rehearsal] step=voice_transcribe result=passed http=200 chars=16 words_match=true ms=42 detail=ok\n"
VOICE_LINE = re.compile(
    r"\[rehearsal\] step=voice_transcribe result=(?:passed|failed|skipped) http=(?:0|[1-5][0-9]{2}) "
    r"chars=[0-9]{1,3} words_match=(?:true|false) ms=[0-9]{1,6} detail=[a-z_]+"
)
TAP_RETURNED = " row_tap_returned=true post_tap_nav=unknown"
TAP_LEFT_LIST = " row_tap_returned=true post_tap_nav=left_list"
FIRST_OPEN_ISSUE = " issue_first_step=open_instance issue_first_phase=landing_probe"
NO_ISSUE = " issue_phase=none issue_type=none ax_issues=0 consent_tapped=false consent_outcome=not_shown" + TAP_RETURNED
ISSUE_SOURCE = " issue_line=1500 issue_in_test_file=true issue_raw_type=7 issue_raw_value=7 issue_severity=unknown issue_is_failure=unknown issue_callsite=page_classify" + FIRST_OPEN_ISSUE
MAX_ISSUE_SOURCE = (
    " issue_line=absent issue_in_test_file=unknown issue_raw_type=other issue_raw_value=9999 issue_severity=unknown issue_is_failure=unknown issue_callsite=consent_recheck" + FIRST_OPEN_ISSUE
)
PASSED_SUFFIX = {
    "open_instance": NO_ISSUE.replace(TAP_RETURNED, TAP_LEFT_LIST) + " landing=workbench",
    "open_conversation": " entry=home_composer",
    "agent_reply": " agent_bubble=unknown",
    "send_message": " composer_empty_by=empty send_by=hittable",
}
CANDIDATES = [
    f"[rehearsal] step={step} result=passed ms=42 detail=ok{PASSED_SUFFIX.get(step, '')}\n".encode()
    for step in STEPS
]
OPEN_INSTANCE = STEPS.index("open_instance")
OPEN_CONVERSATION = STEPS.index("open_conversation")
SEND_MESSAGE = STEPS.index("send_message")
SEND_WAIT = (
    " source=wait sheet_visible=unknown chat_back=unknown composer_empty=unknown marker_static=unknown"
    " create_failed=true first_unmet=create_failed send_trace=5:unknown,15:unknown,30:unknown"
)
SEND_PROBE = (
    " source=probe sheet_visible=false chat_back=true composer_empty=true marker_static=0"
    " create_failed=false first_unmet=marker send_trace=5:chat_back,15:composer_cleared,30:marker"
)
SEND_COMPOSER = (
    " source=probe sheet_visible=false chat_back=true composer_empty=false marker_static=2"
    " create_failed=false first_unmet=composer_cleared send_trace=5:composer_cleared,15:unknown,30:composer_cleared"
)
COMPOSER_TEXT = (
    " value_state=text placeholder_state=present equals_ax_placeholder=false matches_known_chat_placeholder=false"
    " equals_draft=true value_contains_marker=true composer_len=40+ value_whitespace_only=false value_len_exact=4+"
    " composer_match_kind=text_view"
)
COMPOSER_UNREAD = (
    " value_state=unknown placeholder_state=unknown equals_ax_placeholder=unknown matches_known_chat_placeholder=unknown"
    " equals_draft=unknown value_contains_marker=unknown composer_len=unknown value_whitespace_only=unknown value_len_exact=unknown"
)
SEND_NOT_HITTABLE_SEND = (
    " target=send_button send_stage=send_tap exists=true hittable=false enabled=true in_window=true in_viewport=false keyboard_up=true"
    " covered_by_keyboard=true covered_by_tabbar=false covered_by_cards=false composer_count=1 home_cards_present=true"
    " scroll_needed=false send_unknowns=" + ",".join(["known"] * 12)
)
SEND_NOT_HITTABLE_COMPOSER = (
    " target=composer send_stage=composer_tap exists=true hittable=false enabled=true in_window=false in_viewport=false keyboard_up=false"
    " covered_by_keyboard=false covered_by_tabbar=true covered_by_cards=false composer_count=1 home_cards_present=true"
    " scroll_needed=true send_unknowns=" + ",".join(["known"] * 12)
)
SEND_TAP_GEOMETRY = (
    " send_tap_x=396 send_tap_y=548 send_frame_x=376 send_frame_y=528 send_frame_w=40 send_frame_h=40"
    " window_w=440 window_h=956 send_frame_settled=true send_before_tap_shot=ok"
)
SEND_TAP_GEOMETRY_UNKNOWN = (
    " send_tap_x=unknown send_tap_y=unknown send_frame_x=unknown send_frame_y=unknown send_frame_w=unknown"
    " send_frame_h=unknown window_w=unknown window_h=unknown send_frame_settled=unknown send_before_tap_shot=withheld"
)
CONVERSATION_ROW = b"[rehearsal] step=open_conversation result=failed ms=999999 detail=new_conversation_unavailable"
CONVERSATION_DIAGNOSTICS = (
    b" entry=plus_sheet nav_containers=0 inbox_items=1 workbench_links=1 new_in_bar=2 new_total=2 lookup_path=none"
    b" center_tapped=false sheet_title_seen=false sheet_error_seen=false no_project_seen=false"
    b" last_unmet=ambiguous plus_tap_returned=unknown sheet_ready=unknown back_tapped_first=false landing_by=composer"
    b" window_count=unknown window_valid_count=unknown window_w=unknown window_h=unknown web_w=440 web_h=868"
    b" inbox_frame=10,89,79,48 workbench_frame=30,89,79,48"
    b" new1_frame=48,89,48,48 new2_frame=52,89,48,48"
)
HOME_CONVERSATION_DIAGNOSTICS = (
    b" entry=home_composer nav_containers=unknown inbox_items=unknown workbench_links=unknown new_in_bar=unknown"
    b" new_total=unknown lookup_path=none center_tapped=false sheet_title_seen=false sheet_error_seen=false"
    b" no_project_seen=false last_unmet=composer_not_ready plus_tap_returned=unknown sheet_ready=unknown"
    b" back_tapped_first=false landing_by=composer window_count=unknown window_valid_count=unknown"
    b" window_w=unknown window_h=unknown web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown"
    b" new1_frame=unknown new2_frame=unknown"
)
DEFAULT_DEVICE_ROW = b"[rehearsal] device=iphone-18-pro-max screen_w=0 screen_h=0\n"
COMMAND_FILES = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY", "GITHUB_PATH", "GITHUB_STATE")
POISONS = (
    b"canary@example.invalid", b"https://secret.invalid/path", b"private-message-title", b"ses_ABC123",
    b"pass-word!", b"\x1b[31m\r\x00", "１２３".encode(), b"9" * 4096,
)
MARKER = 'Aa9!/"\\?>1234567890abcdef1234567890abcdefx'


def _run_report(tmp_path, contents, status="passed", *, preflight="success", voice=VOICE_PASS):
    if contents is not None:
        (tmp_path / "raw-rehearsal.log").write_bytes(contents)
    if voice is not None:
        (tmp_path / "voice.log").write_bytes(voice)
    candidate = rehearsal.render_report(tmp_path, preflight, status)
    rc = int(not candidate.endswith(b"[rehearsal] overall=passed failed_step=none\n"))
    lines = candidate.decode("ascii").splitlines()
    while lines[-2].startswith("[rehearsal] withheld_reason="):
        assert re.fullmatch(r"\[rehearsal\] withheld_reason=(?:alphabet|consistency|length|prefix|other) "
                            r"source=(?:ui|voice) count=[1-9][0-9]?", lines.pop(-2))
    assert len(lines) in (len(STEPS) + 3, len(STEPS) + 4)
    if len(lines) == len(STEPS) + 4:
        assert re.fullmatch(r"\[rehearsal\] lines_withheld=[1-9][0-9]?", lines.pop(-2))
    assert lines[0] == "[rehearsal] password_preflight_result=" + ("clean" if preflight == "success" else "not_clean")
    assert VOICE_LINE.fullmatch(lines[1])
    for step, line in zip(STEPS, lines[2:-1], strict=True):
        assert LINE.fullmatch(line)
        assert f" step={step} " in line
    assert SUMMARY.fullmatch(lines[-1])
    return rc, lines[2:]


def _submission_line(steps, **overrides):
    gates = {"password_in_public_output": "false", "cleanup": "ok", "preflight": "clean", **overrides}
    return rehearsal.submission_verdict(steps, **gates)


@pytest.mark.parametrize(("mode", "expected"), [
    ("no_issue", b"counts limit=none"),
    ("landing_102", b"counts limit=issue_102_landing_probe"),
    ("coord_only", b"counts limit=send_by_coordinate"),
    ("coord_and_102", b"counts limit=issue_102_landing_probe+send_by_coordinate"),
    ("coord_reply_failed", b"fails reason=reviewer_step_unproven"),
    ("coord_send_failed", b"fails reason=reviewer_step_unproven"),
    ("coord_unexpected_issue", b"fails reason=unallowed_issue"),
    ("bad_send_by", b"fails reason=reviewer_step_unproven"),
    ("tap_102", b"fails reason=unallowed_issue"),
    ("other_raw", b"fails reason=unallowed_issue"),
    ("other_callsite", b"fails reason=unallowed_issue"),
    ("unknown_phase", b"fails reason=unallowed_issue"),
    ("unknown_first_step", b"fails reason=unallowed_issue"),
    ("tap_not_returned", b"fails reason=unallowed_issue"),
    ("unknown_nav", b"fails reason=unallowed_issue"),
    ("other_landing", b"fails reason=unallowed_issue"),
    ("extra_ax_issue", b"fails reason=unallowed_issue"),
    ("second_strict_issue", b"fails reason=unallowed_issue"),
    ("agent_reply_failed", b"fails reason=reviewer_step_unproven"),
    ("open_instance_failed", b"fails reason=reviewer_step_unproven"),
    ("step_skipped", b"fails reason=reviewer_step_unproven"),
    ("step_unknown", b"fails reason=reviewer_step_unproven"),
    ("step_missing", b"fails reason=reviewer_step_unproven"),
    ("scan_missing", b"fails reason=publication_unverified"),
    ("scan_unknown", b"fails reason=publication_unverified"),
    ("scan_true", b"fails reason=publication_unverified"),
    ("cleanup_failed", b"fails reason=cleanup"),
    ("preflight_not_clean", b"fails reason=preflight_not_clean"),
    ("ui_withheld", b"fails reason=ui_records_withheld"),
])
def test_submission_verdict_truth_table(mode, expected):
    steps = {step: ("passed", {}) for step in STEPS}
    steps["voice_consent"] = ("unknown", {})
    steps["voice_transcribe"] = ("failed", {})
    open_fields = {
        "issue_raw_value": "102", "issue_callsite": "page_classify", "issue_first_step": "open_instance",
        "issue_first_phase": "landing_probe", "row_tap_returned": "true", "post_tap_nav": "left_list",
        "landing": "workbench", "ax_issues": "0", "issue_severity": "unknown", "issue_is_failure": "unknown",
    }
    steps["agent_reply"][1]["agent_bubble"] = "unknown"
    steps["send_message"][1]["send_by"] = "hittable"
    if mode not in {"no_issue", "coord_only", "coord_reply_failed", "coord_send_failed", "coord_unexpected_issue", "bad_send_by"}:
        steps["open_instance"] = ("passed_with_issue", open_fields)
    if mode in {"coord_only", "coord_and_102", "coord_reply_failed", "coord_send_failed", "coord_unexpected_issue"}:
        steps["send_message"][1]["send_by"] = "coordinate"
    if mode == "bad_send_by":
        steps["send_message"][1]["send_by"] = "magic"
    if mode == "coord_reply_failed":
        steps["agent_reply"] = ("failed", {"agent_bubble": "false"})
    if mode == "coord_send_failed":
        steps["send_message"] = ("failed", {"send_by": "coordinate"})
    if mode == "coord_unexpected_issue":
        steps["agent_reply"][1]["issues_before"] = "1"
    changes = {
        "tap_102": ("issue_first_phase", "tap"), "other_raw": ("issue_raw_value", "103"),
        "other_callsite": ("issue_callsite", "nav_query"), "unknown_phase": ("issue_first_phase", "unknown"),
        "unknown_first_step": ("issue_first_step", "unknown"), "tap_not_returned": ("row_tap_returned", "false"),
        "unknown_nav": ("post_tap_nav", "unknown"), "other_landing": ("landing", "workbench_member"),
        "extra_ax_issue": ("ax_issues", "1"),
    }
    if mode in changes:
        key, value = changes[mode]
        open_fields[key] = value
    if mode == "second_strict_issue":
        steps["agent_reply"][1]["issues_before"] = "2"
    if mode in {"agent_reply_failed", "open_instance_failed"}:
        steps[mode.removesuffix("_failed")] = ("failed", {})
    if mode in {"step_skipped", "step_unknown"}:
        steps["account_and_data"] = (mode.removeprefix("step_"), {})
    if mode == "step_missing":
        del steps["account_and_data"]
    gates = {
        "scan_missing": {"password_in_public_output": ""}, "scan_unknown": {"password_in_public_output": "unknown"},
        "scan_true": {"password_in_public_output": "true"}, "cleanup_failed": {"cleanup": "simulator_erase"},
        "preflight_not_clean": {"preflight": "not_clean"}, "ui_withheld": {"ui_withheld": True},
    }
    assert _submission_line(steps, **gates.get(mode, {})) == b"[rehearsal] verdict=" + expected + b"\n"


@pytest.mark.parametrize(("run_id", "expected"), [
    ("48406171638", b"fails reason=reviewer_step_unproven"),  # 15: row tap hard failure (no raw value recorded)
    ("48421560385", b"fails reason=reviewer_step_unproven"),  # 16: Send failed after landing recovery
    ("48432574843", b"fails reason=reviewer_step_unproven"),  # 17: Send failed after landing recovery
    ("48444144981", b"counts limit=issue_102_landing_probe"),  # 18: reviewer evidence positive; audio failed
    ("48458397544", b"counts limit=issue_102_landing_probe"),  # iPhone 17e
])
def test_submission_verdict_on_historical_public_reports(run_id, expected):
    # These already-scanned public rows predate the current private Swift protocol.
    # Replay their recorded decisions without filling in values that were never recorded.
    report = Path(__file__).with_name("fixtures") / "ios_rehearsal_public" / f"{run_id}.txt"
    steps, headers = {}, {}
    for line in report.read_text(encoding="ascii").splitlines():
        assert line.startswith("[rehearsal] ")
        fields = rehearsal.step_fields(line.removeprefix("[rehearsal] "))
        if step := fields.get("step"):
            assert step not in steps
            steps[step] = fields["result"], fields
        else:
            headers.update(fields)
    assert set(steps) == {*STEPS, "voice_transcribe"}
    assert headers["overall"] == "failed"
    assert rehearsal.submission_verdict(
        steps, password_in_public_output=headers.get("password_in_public_output", ""), cleanup=headers.get("cleanup", ""),
        preflight=headers.get("password_preflight_result", ""), device=headers.get("device"),
        window_size=(int(headers.get("screen_w", 0)), int(headers.get("screen_h", 0))),
    ) == b"[rehearsal] verdict=" + expected + b"\n"


@pytest.mark.parametrize(("status", "wait", "device", "window", "result"), [
    ("passed", "exited", "iphone-17e", b"", b"counts limit=none"),
    ("failed", "exited", "iphone-17e", b"", b"fails reason=xctest_unproven"),
    ("timeout", "timeout", "iphone-17e", b"", b"fails reason=xctest_unproven"),
    ("passed", "exited", "ipad-a16", b"", b"fails reason=window_unobserved"),
    ("passed", "exited", "ipad-a16", b"[rehearsal-window] screen_w=375 screen_h=667\n", b"counts limit=none"),
])
def test_submission_verdict_requires_xctest_and_ipad_evidence(tmp_path, status, wait, device, window, result):
    (tmp_path / "raw-rehearsal.log").write_bytes(window + b"".join(CANDIDATES) + b"[rehearsal-completion] strict_issues=0\n")
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    frame = rehearsal.render_report(tmp_path, "success", status, wait, device, submission=True)
    assert frame.splitlines()[0] == b"[rehearsal] verdict=" + result


ACCOUNT_SNAPSHOT = (
    " switch_instance_exists=false switch_instance_hittable=unknown avatar_exists=true avatar_hittable=false"
    " account_sheet_open=false entry_exists=false entry_hittable=unknown entry_enabled=unknown entry_in_window=unknown"
    " window_count=1 window_valid_count=1 sheet_present=false keyboard_up=false orientation=portrait first_unmet=switch_instance"
)


ACCOUNT_ORIGINS = " account_unknowns=known,budget_exhausted,known,known,known,known,budget_exhausted,late_issue,query_error,known,known,known,known,known,known"


@pytest.mark.parametrize(("suffix", "valid"), [
    (ACCOUNT_SNAPSHOT, True), (ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS, True), ("", False),
    (ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS.replace("budget_exhausted", "known", 1), False),
    (ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS.replace("known", "not_attempted", 1), False),
    (ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS.removesuffix(",known"), False),
    (ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS.replace("late_issue", "private"), False),
    (ACCOUNT_SNAPSHOT.replace("portrait", "upside_down"), False),
    (ACCOUNT_SNAPSHOT.replace("window_valid_count=1", "window_valid_count=2"), False),
    (ACCOUNT_SNAPSHOT.removesuffix("switch_instance") + "entry", False),
    (ACCOUNT_SNAPSHOT.replace("entry_exists=false", "entry_exists=private"), False),
])
def test_account_failure_parser_requires_bounded_snapshot(suffix, valid):
    row = _step_row("account_and_data", "failed", "not_hittable", suffix)
    records, withheld = rehearsal.read_steps(io.BytesIO(row))
    assert bool(records) is valid
    assert bool(withheld) is not valid
    if valid:
        assert records["account_and_data"][3] == suffix


@pytest.mark.parametrize("detail", ("unavailable", "consent_state_unproven", "consent_granted"))
def test_pass_and_optional_voice_skip(tmp_path, detail):
    rows = CANDIDATES.copy()
    index = STEPS.index("voice_consent")
    rows[index] = rows[index].replace(b"passed ms=42 detail=ok", f"skipped ms=42 detail={detail}".encode())
    rc, lines = _run_report(tmp_path, b"unrelated private lines\n" + b"\n".join(POISONS) + b"\n" + b"".join(rows))
    assert rc == 0
    assert lines[-1] == "[rehearsal] overall=passed failed_step=none"
    assert lines[index] == f"[rehearsal] step=voice_consent result=skipped ms=42 detail={detail}"


@pytest.mark.parametrize("preflight", ("success", "failure"))
@pytest.mark.parametrize(("detail", "phase"), (("wrong_landing", "none"), ("test_issue", "landing_probe")))
@pytest.mark.parametrize("landing", ("sign_in_page", "welcome_or_list", "other"))
@pytest.mark.parametrize("account", ("true", "false", "unknown"))
def test_scan_and_publish_closed_instance_landing(tmp_path, detail, phase, landing, account, preflight):
    suffix = NO_ISSUE if phase == "none" else (
        " issue_phase=landing_probe issue_type=system issue_class=snapshot_timeout" + ISSUE_SOURCE
        + " ax_issues=2 consent_tapped=false consent_outcome=not_shown" + TAP_RETURNED + " landing_reads=3"
    )
    row = (f"[rehearsal] step=open_instance result=failed ms=42 detail={detail}{suffix}"
           f" landing={landing} account_signed_in={account} observation=valid\n").encode()
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "PREFLIGHT": preflight},
                          capture_output=True, check=False)
    report = _scanned_candidate(tmp_path, scan)
    (tmp_path / "raw-rehearsal.log").unlink()
    (tmp_path / "voice.log").unlink()
    lines = report.splitlines(keepends=True)
    assert lines[0] == b"[rehearsal] password_preflight_result=" + (b"clean\n" if preflight == "success" else b"not_clean\n")
    assert [line for line in lines if line.startswith(b"[rehearsal] step=open_instance ")] == [row]
    assert report.endswith(b"overall=failed failed_step=open_instance\n")


@pytest.mark.parametrize("needle", (
    "issue_phase=landing_probe", "issue_type=system", "issue_class=snapshot_timeout", "ax_issues=2",
    "issue_line=1500", "issue_in_test_file=true", "issue_raw_type=7", "issue_raw_value=7", "issue_callsite=page_classify",
    "issue_severity=unknown", "issue_is_failure=unknown",
    "consent_tapped=true", "consent_outcome=not_passed", "landing_reads=3", "consent_page account_signed_in=unknown", "observation=ax_issue",
))
def test_password_scan_covers_instance_observation_suffix(tmp_path, needle):
    row = (b"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue"
           b" issue_phase=landing_probe issue_type=system issue_class=snapshot_timeout" + ISSUE_SOURCE.encode()
           + b" ax_issues=2 consent_tapped=true consent_outcome=not_passed" + TAP_RETURNED.encode()
           + b" landing_reads=3 landing=consent_page account_signed_in=unknown observation=ax_issue\n")
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    # This synthetic password occurs only in the new observation fields.
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": needle},
                          capture_output=True, check=False)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"true\n", b"")
    assert not (tmp_path / "public-report.log").exists()
    assert needle.encode() not in scan.stdout


@pytest.mark.parametrize("field", (
    b"issue_phase", b"issue_type", b"issue_class", b"ax_issues", b"consent_tapped", b"consent_outcome", b"landing_reads", b"landing",
    b"account_signed_in", b"observation", b"issue_line", b"issue_in_test_file", b"issue_raw_type", b"issue_raw_value", b"issue_callsite",
))
@pytest.mark.parametrize("poison", POISONS + (b"tap\n::warning::private",))
def test_instance_observation_rejects_poison(tmp_path, field, poison):
    row = (b"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue"
           b" issue_phase=landing_probe issue_type=system issue_class=snapshot_timeout" + ISSUE_SOURCE.encode()
           + b" ax_issues=2 consent_tapped=true consent_outcome=not_passed" + TAP_RETURNED.encode()
           + b" landing_reads=3 landing=consent_page account_signed_in=unknown observation=ax_issue\n")
    bad = re.sub(rb"(?<= " + field + rb"=)[a-z0-9_]+", lambda _: poison, row)
    assert bad != row
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_INSTANCE]) + bad)
    assert rc == 1
    assert lines[OPEN_INSTANCE] == "[rehearsal] step=open_instance result=failed ms=0 detail=missing_evidence"


@pytest.mark.parametrize("replacement", (
    b"", b" ax_issues=", b" ax_issues=-1", b" ax_issues=+1", b" ax_issues=00", b" ax_issues=09",
    b" ax_issues=100", b" ax_issues=3 ax_issues=4", b" ax_issues=3\n::warning::private",
))
def test_main_ax_count_rejects_missing_or_noncanonical_values(tmp_path, replacement):
    rows = CANDIDATES.copy()
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(b" ax_issues=0", replacement)
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[OPEN_INSTANCE].endswith("detail=missing_evidence")
    assert "::warning::private" not in "\n".join(lines)


INSTANCE_ISSUE = (" issue_phase=landing_probe issue_type=system issue_class=snapshot_timeout" + ISSUE_SOURCE
                  + " ax_issues=2 consent_tapped=false consent_outcome=not_shown" + TAP_RETURNED)


PAGE_IDENTITY = (
    " bar_kinds=back,switch-bot,actions,attach,voice,send,main-bot,new,inbox,workbench,projects,capabilities,apps,settings,account"
    " nav_kinds=inbox,workbench,capabilities,apps composer_exists=true keyboard_up=false"
    " listener_failure=true open_timeout=false web_error=true"
)
MAX_OPEN_FAILURE = (
    "[rehearsal] step=open_instance result=failed ms=999999 detail=test_issue"
    " issue_phase=landing_probe issue_type=unmatched_expected issue_class=ax_cannot_complete"
    + MAX_ISSUE_SOURCE + " ax_issues=99 consent_tapped=false consent_outcome=not_passed row_tap_returned=true post_tap_nav=still_list"
    + " landing_reads=3 landing=welcome_or_list account_signed_in=unknown observation=ax_issue"
    + PAGE_IDENTITY.replace("=true", "=false")
)


@pytest.mark.parametrize("ax_issues", (0, 1, 99))
@pytest.mark.parametrize("approved", (False, True))
def test_member_workbench_passes_with_or_without_previously_granted_oauth(tmp_path, approved, ax_issues):
    rows = CANDIDATES.copy()
    row = rows[OPEN_INSTANCE].replace(b"landing=workbench", b"landing=workbench_member")
    row = row.replace(b"ax_issues=0", f"ax_issues={ax_issues}".encode())
    if approved:
        row = row.replace(b"consent_tapped=false consent_outcome=not_shown", b"consent_tapped=true consent_outcome=passed")
    rows[OPEN_INSTANCE] = row
    rc, parsed = _run_report(tmp_path, b"".join(rows))
    assert rc == 0 and parsed[OPEN_INSTANCE].encode() + b"\n" == row
    assert parsed[OPEN_INSTANCE + 1].startswith("[rehearsal] step=open_conversation result=passed ")


@pytest.mark.parametrize(("old", "new"), [
    ("back,switch-bot", "switch-bot,back"), ("back,switch-bot", "back,back"), ("back,switch-bot", "logout"),
    ("back,switch-bot", "none,back"), ("inbox,workbench,capabilities,apps composer", "workbench,inbox composer"),
    ("inbox,workbench,capabilities,apps composer", "inbox,projects composer"),
    ("composer_exists=false", "composer_exists=unknown"), ("keyboard_up=false", "keyboard_up=1"),
    ("listener_failure=false", "listener_failure=host.private"), ("open_timeout=false", "open_timeout=12"),
    ("web_error=false", "web_error=::warning::private"), (" open_timeout=false", ""),
    ("bar_kinds=back", "bar_kinds=private@example.invalid"), ("observation=ax_issue ", ""),
])
def test_failed_open_page_identity_rejects_poison_or_ambiguous_lists(tmp_path, old, new):
    assert MAX_OPEN_FAILURE.count(old) == 1  # Each poison must actually replace exactly one field.
    bad = MAX_OPEN_FAILURE.replace(old, new, 1)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_INSTANCE]) + bad.encode() + b"\n")
    assert rc == 1 and lines[OPEN_INSTANCE].endswith("detail=missing_evidence")


@pytest.mark.parametrize("password", (MARKER, "nav_kinds=inbox,workbench,capabilities,apps", "ax_issues=99",
                                      "issue_type=unmatched_expected", "issue_class=ax_cannot_complete"))
def test_maximal_open_identity_fits_the_scanned_candidate(tmp_path, password):
    row = MAX_OPEN_FAILURE.encode() + b"\n"
    assert len(row) <= rehearsal.STEP_LINE_LIMIT
    raw = tmp_path / "raw-rehearsal.log"
    voice = tmp_path / "voice.log"
    raw.write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    voice.write_bytes(VOICE_PASS)
    env = {"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": "success"}
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env=env, capture_output=True, check=False)
    if password != MARKER:
        assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"true\n", b"")
        assert not (tmp_path / "public-report.log").exists()
    else:
        report = _scanned_candidate(tmp_path, scan)
        assert [line for line in report.splitlines(keepends=True) if b"step=open_instance " in line] == [row]


@pytest.mark.parametrize(("result", "detail", "suffix"), [
    ("failed", "test_issue", INSTANCE_ISSUE.replace(" issue_class=snapshot_timeout", "")
     + " landing_reads=1 landing=unread account_signed_in=unknown observation=valid"),
    ("failed", "test_issue", INSTANCE_ISSUE.replace("issue_type=system", "issue_type=none")
     + " landing_reads=1 landing=unread account_signed_in=unknown observation=valid"),
    ("failed", "wrong_landing", NO_ISSUE.replace("issue_type=none", "issue_type=unknown_type issue_class=unrecognized")
     + " landing=unread account_signed_in=unknown observation=valid"),
    ("passed", "ok", NO_ISSUE.replace("issue_type=none", "issue_type=unknown_type issue_class=unrecognized")
     + " landing=workbench"),
    ("failed", "test_issue", INSTANCE_ISSUE.replace("issue_type=system", "issue_type=other")
     + " landing_reads=1 landing=unread account_signed_in=unknown observation=valid"),
    ("passed", "ok", NO_ISSUE.replace("ax_issues=0", "issue_class=unrecognized ax_issues=0") + " landing=workbench"),
    ("failed", "not_hittable", NO_ISSUE.replace("ax_issues=0", "ax_issues=3")),
    ("failed", "test_issue", " issue_phase=row_lookup issue_type=uncaught issue_class=unrecognized ax_issues=1 consent_tapped=false consent_outcome=not_shown"),
    ("failed", "test_issue", " issue_phase=tap issue_type=uncaught issue_class=unrecognized ax_issues=1 consent_tapped=false consent_outcome=not_shown"
     " landing=workbench_member observation=valid"),
    ("passed", "ok", " landing=workbench"),
    ("passed", "ok", NO_ISSUE + " landing=workbench account_signed_in=true"),
    ("passed", "ok", NO_ISSUE + " landing=consent_page"),
    ("passed", "ok", NO_ISSUE.replace("not_shown", "not_passed") + " landing=workbench_member"),
    ("passed", "ok", NO_ISSUE + " landing=workbench_member observation=valid" + PAGE_IDENTITY),
    ("failed", "wrong_landing", NO_ISSUE + " landing=workbench_member observation=valid" + PAGE_IDENTITY),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing_reads=2 landing=workbench_member account_signed_in=unknown observation=valid"),
    ("passed", "ok", NO_ISSUE.replace("not_shown", "passed") + " landing=workbench"),
    ("passed", "ok", NO_ISSUE.replace("not_shown", "not_passed") + " landing=workbench"),
    ("failed", "wrong_landing", NO_ISSUE + " landing=consent_page account_signed_in=unknown observation=valid"),
    ("failed", "wrong_landing", NO_ISSUE + " landing=workbench observation=valid"),
    ("failed", "test_issue", NO_ISSUE + " landing=unread account_signed_in=unknown observation=ax_issue"),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing=unread account_signed_in=unknown observation=valid"),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing_reads=4 landing=unread account_signed_in=unknown observation=valid"),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing_reads=1 landing=other account_signed_in=true observation=ax_issue"),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing_reads=1 landing=workbench observation=ax_issue"),
    ("failed", "test_issue", INSTANCE_ISSUE + " landing_reads=1 landing=unread account_signed_in=unknown"),
    ("failed", "test_issue", INSTANCE_ISSUE.replace("landing_probe", "tap").replace("tapped=false", "tapped=true")
     + " landing=unread account_signed_in=unknown observation=valid"),
    ("failed", "test_issue", INSTANCE_ISSUE.replace("landing_probe", "row_lookup")
     + " landing=unread account_signed_in=unknown observation=valid"),
])
def test_instance_observation_rejects_inconsistent_outcomes(tmp_path, result, detail, suffix):
    row = f"[rehearsal] step=open_instance result={result} ms=42 detail={detail}{suffix}\n".encode()
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    assert rc == 1 and lines[OPEN_INSTANCE].endswith("ms=0 detail=missing_evidence")


@pytest.mark.parametrize("suffix", (NO_ISSUE.encode(), b" ax_issues=3", b" issue_class=unrecognized", b" landing=workbench",
                                    b" landing=other account_signed_in=unknown observation=valid" + PAGE_IDENTITY.encode()))
def test_instance_observation_rejects_fields_on_other_steps(tmp_path, suffix):
    first = CANDIDATES[0].rstrip(b"\n") + suffix + b"\n"
    rc, lines = _run_report(tmp_path, first + b"".join(CANDIDATES[1:]))
    assert rc == 1 and lines[0].endswith("ms=0 detail=missing_evidence")


def test_skipped_open_instance_cannot_carry_ax_count(tmp_path):
    rows = CANDIDATES[:1] + [b"[rehearsal] step=list_instance result=failed ms=42 detail=not_found\n"]
    rows.append(b"[rehearsal] step=open_instance result=skipped ms=0 detail=after_failure" + NO_ISSUE.encode() + b"\n")
    rc, lines = _run_report(tmp_path, b"".join(rows), "failed")
    assert rc == 1
    assert "ax_issues=" not in lines[OPEN_INSTANCE]
    assert lines[OPEN_INSTANCE].endswith("detail=missing_evidence")


@pytest.mark.parametrize(("phase", "kind", "observation"), [
    ("row_lookup", "assertion", ""), ("tap", "thrown", " landing=workbench observation=valid"),
    ("landing_probe", "system", " landing_reads=1 landing=unread account_signed_in=unknown observation=ax_issue"),
    ("landing_probe", "system", " landing_reads=1 landing=unread account_signed_in=true observation=ax_issue"),
    ("landing_probe", "system", " landing_reads=2 landing=sign_in_page account_signed_in=unknown observation=valid"),
    ("landing_probe", "uncaught", " landing_reads=2 landing=workbench_member observation=valid" + PAGE_IDENTITY),
    ("landing_probe", "assertion", " landing_reads=3 landing=welcome_or_list account_signed_in=unknown observation=ax_issue"),
    ("landing_probe", "unknown_type", " landing_reads=1 landing=unread account_signed_in=unknown observation=valid"),
    ("step_finalize", "unknown_type", " landing=workbench_member"),
    ("landing_probe", "unmatched_expected", " landing_reads=3 landing=unread account_signed_in=unknown observation=valid"),
])
def test_open_instance_preserves_test_issue_and_observation(tmp_path, phase, kind, observation):
    ax_issues = 2 if phase == "landing_probe" else 0
    tap = " row_tap_returned=false post_tap_nav=unknown" if phase == "row_lookup" else TAP_RETURNED
    source = ISSUE_SOURCE.replace("issue_first_phase=landing_probe", f"issue_first_phase={phase}")
    row = (f"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue issue_phase={phase} issue_type={kind}"
           f" issue_class=unrecognized{source} ax_issues={ax_issues} consent_tapped=false consent_outcome=not_shown{tap}{observation}")
    tail = [_step_row(step, "skipped", "after_failure", ms=0) for step in STEPS[OPEN_INSTANCE + 1:]]
    rc, lines = _run_report(tmp_path, b"".join([*CANDIDATES[:OPEN_INSTANCE], row.encode() + b"\n", *tail]), "failed")
    assert rc == 1 and lines[OPEN_INSTANCE] == row
    assert all("detail=after_failure" in line for line in lines[OPEN_INSTANCE+1:-1])


@pytest.mark.parametrize(("returned", "navigation", "valid"), [
    ("true", "still_list", True), ("true", "left_list", True), ("true", "unknown", True),
    ("false", "unknown", True), ("false", "left_list", False), ("false", "still_list", False),
])
def test_open_instance_tap_issue_stays_strict_regardless_of_navigation(tmp_path, returned, navigation, valid):
    row = (
        "[rehearsal] step=open_instance result=failed ms=10626 detail=test_issue issue_phase=tap"
        " issue_type=unknown_type issue_class=unrecognized issue_line=absent issue_in_test_file=unknown"
        " issue_raw_type=other issue_raw_value=16 issue_severity=unknown issue_is_failure=unknown issue_callsite=row_tap"
        " issue_first_step=open_instance issue_first_phase=tap ax_issues=0 consent_tapped=false consent_outcome=not_shown"
        f" row_tap_returned={returned} post_tap_nav={navigation}"
        " landing=unread account_signed_in=unknown observation=ax_issue"
    )
    rows = [*CANDIDATES[:OPEN_INSTANCE], row.encode() + b"\n", *(
        _step_row(step, "skipped", "after_failure") for step in STEPS[OPEN_INSTANCE + 1:]
    )]
    rc, lines = _run_report(tmp_path, b"".join(rows), "failed")
    assert rc == 1
    if valid:
        assert lines[OPEN_INSTANCE] == row
    else:
        assert lines[OPEN_INSTANCE].endswith("detail=missing_evidence")
    assert lines[OPEN_INSTANCE + 1].endswith("detail=after_failure")
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_instance"


@pytest.mark.parametrize("suffix", (
    " landing_reads=1 landing=workbench_member",
    " landing=workbench_member observation=ax_issue",
    " landing=other observation=valid",
))
def test_late_issue_cannot_claim_a_probe_or_inconsistent_landing(tmp_path, suffix):
    row = _step_row("open_instance", "failed", "test_issue", INSTANCE_ISSUE.replace("landing_probe", "step_finalize") + suffix)
    _, lines = _run_report(tmp_path, b"".join([*CANDIDATES[:OPEN_INSTANCE], row]))
    assert lines[OPEN_INSTANCE].endswith("detail=missing_evidence")


def test_unapproved_consent_cannot_pass_on_stable_workbench(tmp_path):
    row = ("[rehearsal] step=open_instance result=failed ms=42 detail=wrong_landing"
           + NO_ISSUE.replace("not_shown", "not_passed") + " landing=workbench observation=valid")
    tail = [_step_row(step, "skipped", "after_failure", ms=0) for step in STEPS[OPEN_INSTANCE + 1:]]
    rc, lines = _run_report(tmp_path, b"".join([*CANDIDATES[:OPEN_INSTANCE], row.encode() + b"\n", *tail]))
    assert rc == 1 and lines[OPEN_INSTANCE] == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_instance"
    assert lines[OPEN_INSTANCE + 1:-1] == [record.decode().rstrip("\n") for record in tail]


def test_landed_after_authorized_consent(tmp_path):
    rows = CANDIDATES.copy()
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(
        b"consent_tapped=false consent_outcome=not_shown", b"consent_tapped=true consent_outcome=passed"
    )
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 0 and lines[OPEN_INSTANCE].encode() + b"\n" == rows[OPEN_INSTANCE]


@pytest.mark.parametrize("field", ("step", "result", "ms", "detail", "overall", "failed_step", "suffix"))
@pytest.mark.parametrize("poison", POISONS)
def test_every_field_rejects_poison_and_cannot_forge_a_report(tmp_path, field, poison):
    bad = CANDIDATES[0]
    if field in ("overall", "failed_step"):
        bad = b"[rehearsal] overall=passed failed_step=none\n"
    if field == "suffix":
        bad = bad.rstrip(b"\n") + b" " + poison + b"\n"
    else:
        bad = re.sub(rb"(?<= " + field.encode() + rb"=)[a-z0-9_]+", lambda _: poison, bad)
    rc, lines = _run_report(tmp_path, bad + b"".join(CANDIDATES[1:]))
    assert rc == 1
    assert lines[-1] == "[rehearsal] overall=failed failed_step=signin_password"
    assert lines[0].endswith("result=failed ms=0 detail=missing_evidence")
    assert lines[1:-1] == [row.decode().strip() for row in CANDIDATES[1:]]


def test_records_preserve_first_failure_and_do_not_allow_progress_after_it(tmp_path):
    rows = CANDIDATES.copy()
    index = STEPS.index("agent_reply")
    rows[index] = b"[rehearsal] step=agent_reply result=failed ms=120000 detail=no_reply agent_bubble=false\n"
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[index] == "[rehearsal] step=agent_reply result=failed ms=120000 detail=no_reply agent_bubble=false"
    assert all(line.endswith("result=failed ms=0 detail=missing_evidence") for line in lines[index + 1:-1])
    assert lines[-1] == "[rehearsal] overall=failed failed_step=agent_reply"


@pytest.mark.parametrize(("contents", "status", "failed_step", "missing_step"), [
    (b"", "failed", "signin_password", "signin_password"),
    (b"".join(CANDIDATES), "failed", "test_error", None),
    (b"".join(CANDIDATES + CANDIDATES[:1]), "passed", "lines_withheld", None),
    (b"".join(CANDIDATES)[:-1], "passed", "delete_account_entry", "delete_account_entry"),
    (b"\x00\r" + b"".join(CANDIDATES), "passed", "signin_password", "signin_password"),
    (b"\x00" * 4096 + b"".join(CANDIDATES), "passed", "signin_password", "signin_password"),
    (CANDIDATES[0].replace(b"detail=ok", b"detail=no_reply"), "passed", "signin_password", "signin_password"),
])
def test_fail_closed_on_incomplete_or_inconsistent_evidence(tmp_path, contents, status, failed_step, missing_step):
    rc, lines = _run_report(tmp_path, contents, status)
    assert rc == 1
    if missing_step:
        assert f"[rehearsal] step={missing_step} result=failed ms=0 detail=missing_evidence" in lines
    assert lines[-1].endswith(f"overall=failed failed_step={failed_step}")


@pytest.mark.parametrize("field", (b"step", b"result", b"http", b"chars", b"words_match", b"ms", b"detail", b"suffix"))
@pytest.mark.parametrize("poison", POISONS)
def test_voice_report_reconstructs_without_echoing_poison(tmp_path, field, poison):
    bad = (VOICE_PASS.rstrip(b"\n") + b" " + poison + b"\n" if field == b"suffix" else
           re.sub(rb"(?<= " + field + rb"=)[a-z0-9_]+", lambda _: poison, VOICE_PASS))
    (tmp_path / "raw-rehearsal.log").touch()
    (tmp_path / "voice.log").write_bytes(bad)
    candidate = rehearsal.render_report(tmp_path, "success", "passed")
    assert candidate.splitlines()[1] == (
        b"[rehearsal] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=0 detail=missing_evidence"
    )
    assert candidate.splitlines()[-1] == b"[rehearsal] overall=failed failed_step=voice_transcribe"


@pytest.mark.parametrize(("bad", "withheld"), [
    (None, {}), (VOICE_PASS * 2, {"consistency": 1}), (VOICE_PASS[:-1], {"other": 1}),
    (VOICE_PASS.replace(b"chars=16", b"chars=1000"), {"alphabet": 1}),
    (VOICE_PASS.replace(b"chars=16", b"chars=0"), {"consistency": 1}),
    (VOICE_PASS.replace(b"http=200", b"http=403"), {"consistency": 1}),
    (VOICE_PASS.replace(b"result=passed", b"result=skipped"), {"consistency": 1}),
    (VOICE_PASS.replace(b"words_match=true", b"words_match=false"), {"consistency": 1}),
])
def test_voice_evidence_is_complete_unique_and_consistent(tmp_path, bad, withheld):
    log = tmp_path / "voice.log"
    if bad is not None:
        log.write_bytes(bad)
    expected = ("passed", 200, 16, "true", 42, "ok") if bad == VOICE_PASS * 2 else rehearsal.MISSING_VOICE
    assert rehearsal.read_voice(log) == (expected, withheld, False)


def test_asr_failure_can_leave_ui_evidence_but_never_yields_green(tmp_path):
    failure = b"[rehearsal] step=voice_transcribe result=failed http=200 chars=16 words_match=false ms=2 detail=words_mismatch\n"
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES), voice=failure)
    assert rc == 1 and lines[0] == CANDIDATES[0].decode().strip()
    assert lines[-1] == "[rehearsal] overall=failed failed_step=voice_transcribe"


@pytest.mark.parametrize("origin", [
    "https://demo-app.avibe.bot", "https://demo-app.avibe.bot/", "http://demo-app.avibe.bot",
    "https://demo-app.avibe.bot.evil.invalid", "https://demo-app.avibe.bot@evil.invalid",
    "https://user:password@demo-app.avibe.bot", "https://demo-app.avibe.bot:443",
    "https://demo-app.avibe.bot/#", "https://demo-app.avibe.bot?", "https://demo-app.avibe.bot//",
    "https://demo-app.avibe.bot\n", " https://demo-app.avibe.bot", "https://demo-app.avibe.bot.",
    "https://%64emo-app.avibe.bot", "https://avibe.bot", "", "https://DEMO-app.avibe.bot",
])
def test_only_the_literal_demo_origin(origin):
    assert rehearsal.allowed_origin(origin) == (origin in ("https://demo-app.avibe.bot", "https://demo-app.avibe.bot/"))


def test_dispatch_origin_is_read_without_echoing_workflow_input(tmp_path):
    event = tmp_path / "event.json"
    for value, expected in (("https://demo-app.avibe.bot", 0), ("::warning::private", 1), (None, 1)):
        event.write_text(json.dumps({"inputs": {"instance_url": value}}))
        run = subprocess.run([sys.executable, str(SCRIPT), "allow-dispatch-origin"],
                             env={"GITHUB_EVENT_PATH": str(event)}, capture_output=True, check=False)
        assert (run.returncode, run.stdout, run.stderr) == (expected, b"", b"")


def test_system_python_sources_fit_python_39():
    workflow_text = WORKFLOW.read_text()
    sources = {name: (SCRIPT.parent / name).read_text() for name in re.findall(
        r'git show "\$GITHUB_SHA:ios/scripts/([a-z_]+\.py)"', workflow_text
    )}
    assert set(sources) == {"review_rehearsal.py", "review_voice_probe.py", "check_rehearsal_instance_copy.py",
                            "select_simulator.py", "helper_crash_report.py"}
    # The same interpreter executes the inline dispatch and simulator checks.
    inline = re.findall(r"/usr/bin/python3 -I - (?:\"\$@\" )?<<'PY'\n(.*?)^          PY$", workflow_text, flags=re.M | re.S)
    inline += re.findall(r"/usr/bin/python3 -I -c '([^']+)'", workflow_text)
    assert len(inline) == 3
    for name, source in [*sources.items(), *(("workflow", dedent(code)) for code in inline)]:
        tree = ast.parse(source, filename=name, feature_version=(3, 9))
        assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "zip"
                       and any(arg.arg == "strict" for arg in node.keywords) for node in ast.walk(tree)), name


def test_prebuilt_run_applies_private_output_settings_to_only_its_target(tmp_path):
    target = {"BlueprintName": "AvibeRealGateUITests", "TestHostPath": "__TESTROOT__/Debug-iphonesimulator/runner"}
    original = tmp_path / "original.xctestrun"
    original.write_bytes(plistlib.dumps({"TestConfigurations": [{"TestTargets": [target]}]}))
    rehearsal.configure_test_run(tmp_path)
    copy = plistlib.loads((tmp_path / "ReviewRehearsal.xctestrun").read_bytes())
    assert copy["TestConfigurations"][0]["TestTargets"] == [{
        **target, "SystemAttachmentLifetime": "keepNever", "UserAttachmentLifetime": "keepNever",
        "PreferredScreenCaptureFormat": "screenshots",
    }]
    assert plistlib.loads(original.read_bytes())["TestConfigurations"][0]["TestTargets"] == [target]


@pytest.mark.parametrize("encode", [
    str.encode,
    lambda value: quote(value, safe="").encode(),
    lambda value: quote_plus(value, safe="").encode(),
    lambda value: base64.b64encode(value.encode()),
    lambda value: base64.urlsafe_b64encode(value.encode()).rstrip(b"="),
    lambda value: json.dumps(value)[1:-1].encode(),
], ids=["raw", "url", "form", "base64", "base64url", "json"])
def test_preflight_rejects_each_transformed_public_candidate_not_private_evidence(tmp_path, encode):
    raw = tmp_path / "preflight.log"
    encoded = encode(MARKER)
    raw.write_bytes(b"private=" + encoded + b"\n[rehearsal] synthetic_input=received\n")
    assert rehearsal.preflight(tmp_path, MARKER, "passed", "passed", b"public\n") == "clean"
    assert rehearsal.preflight(tmp_path, MARKER, "passed", "passed", b"public=" + encoded + b"\n") == "marker_found"


@pytest.mark.parametrize(("marker", "status", "expected", "raw", "candidate", "reason"), [
    ("invalid\n::warning::private", "passed", "passed", b"", b"public\n", b"input"),
    (MARKER, "passed", "unexpected\n::warning::private", b"", b"public\n", b"input"),
    (MARKER, "failed", "passed", rehearsal.RECEIPT + b"\n", b"public\n", b"status"),
    (MARKER, "passed", "failed", rehearsal.RECEIPT + b"\n", b"public\n", b"status"),
    (MARKER, "failed", "failed", rehearsal.RECEIPT + b"\n", b"public\n", b"receipt"),
    (MARKER, "passed", "passed", b"prefix " + rehearsal.RECEIPT + b"\n", b"public\n", b"receipt"),
    (MARKER, "passed", "passed", (rehearsal.RECEIPT + b"\n") * 2, b"public\n", b"receipt"),
    (MARKER, "passed", "passed", rehearsal.RECEIPT + b"\n", b"", b"scan"),
    (MARKER, "passed", "passed", None, b"public\n", b"io"),
    (MARKER, "passed", "passed", rehearsal.RECEIPT + b"\n", b"public\n", b"clean"),
    (MARKER, "failed", "failed", b"\n".join((rehearsal.RECEIPT, rehearsal.EXPECTED_FAILURE, b"")),
     b"public\n", b"clean"),
    ("a" * 36, "failed", "failed", b"\n".join((rehearsal.RECEIPT, rehearsal.EXPECTED_FAILURE, b"")),
     b"public\n", b"control"),
    (MARKER, "failed", "failed", b"\n".join((rehearsal.EXPECTED_FAILURE, rehearsal.RECEIPT, b"")),
     b"public\n", b"receipt"),
])
def test_preflight_cli_returns_only_the_closed_verdict(tmp_path, marker, status, expected, raw, candidate, reason):
    if raw is not None:
        (tmp_path / "preflight.log").write_bytes(raw + b"private=do not publish\n")
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "preflight", str(tmp_path), status, expected],
                            input=candidate, env={"REHEARSAL_SYNTHETIC_PASSWORD": marker}, capture_output=True,
                            check=False, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (int(reason != b"clean"), reason + b"\n", b"")


@pytest.mark.parametrize("preflight", ("success", "failure", "::warning::private"))
@pytest.mark.parametrize(("password", "scan"), [(MARKER, b"false"), ("42", b"true"), ("", b"unknown"),
                                                 ("simulator_shutdown,simulator_erase", b"true")])
def test_scanner_seals_only_a_clean_candidate(tmp_path, password, scan, preflight):
    (tmp_path / "raw-rehearsal.log").write_bytes(MARKER.encode() + b"\n" + b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "passed"],
                            env={"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": preflight},
                            capture_output=True, check=False)
    if scan == b"false":
        report = _scanned_candidate(tmp_path, result)
        assert all(line in report for line in CANDIDATES)
        if preflight != "success":
            assert report.endswith(b"[rehearsal] overall=failed failed_step=preflight_not_clean\n")
        assert MARKER.encode() not in report
    else:
        verdict = b"unknown other\n" if scan == b"unknown" else b"true\n"
        assert (result.returncode, result.stdout, result.stderr) == (1, verdict, b"")
        assert not (tmp_path / "public-report.log").exists()


def _scan_report(tmp_path, python, status="passed", password=MARKER):
    return subprocess.run([python, "-I", str(SCRIPT), "scan-password", str(tmp_path), status],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": "success"},
                          capture_output=True, check=False, timeout=8)


def _scanned_candidate(tmp_path, scan):
    candidate = (tmp_path / "public-report.log").read_bytes()
    digest = hashlib.sha256(candidate).hexdigest().encode()
    assert 0 < len(candidate) < 16384 and candidate.endswith(b"\n") and b"\0" not in candidate
    assert (scan.returncode, scan.stdout, scan.stderr) == (0, b"false " + digest + b"\n", b"")
    return _staged_report(candidate)[1]


def _staged_report(frame, cleanup="ok"):
    clean, failed, body = frame.split(b"\n", 2)
    assert clean.startswith(b"[rehearsal] verdict=")
    assert failed == b"[rehearsal] verdict=fails reason=cleanup"
    return (clean if cleanup == "ok" else failed) + b"\n", body


def _published_report(frame, cleanup="ok"):
    verdict, body = _staged_report(frame, cleanup)
    return f"[rehearsal] password_in_public_output=false\n[rehearsal] cleanup={cleanup}\n".encode() + verdict + body


def _step_row(step, result, detail, suffix="", *, ms=42, empty_by=None, send_by=None, send_geom=None):
    if step == "send_message":
        fields, sep, before = suffix.partition(" issues_before=")
        extra = ""
        if empty_by != "":
            how = empty_by or ("empty" if result == "passed" else "unknown")
            extra += f" composer_empty_by={how}"
        effective_send_by = None
        if send_by != "" and result != "skipped":
            effective_send_by = send_by or "hittable"
            extra += f" send_by={effective_send_by}"
        elif send_by:
            effective_send_by = send_by
            extra += f" send_by={send_by}"
        if send_geom == "":
            pass
        elif send_geom is not None:
            extra += send_geom
        elif result == "failed" or effective_send_by == "coordinate":
            extra += SEND_TAP_GEOMETRY if effective_send_by == "coordinate" else SEND_TAP_GEOMETRY_UNKNOWN
        suffix = f"{fields}{extra}" + sep + before
    return f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{suffix}\n".encode()


@pytest.mark.parametrize(("fields", "first", "final"), [
    (("true", "unknown", "unknown", "unknown", "false"), "sheet_open", "sheet_open"),
    (("false", "false", "unknown", "unknown", "false"), "chat_back", "chat_back"),
    (("false", "true", "false", "0", "false"), "composer_cleared", "composer_cleared"),
    (("false", "true", "true", "0", "false"), "marker", "marker"),
    (("unknown", "false", "false", "0", "false"), "unknown", "unknown"),
    (("false", "true", "unknown", "0", "false"), "unknown", "unknown"),
    (("false", "true", "true", "unknown", "false"), "unknown", "unknown"),
    (("false", "true", "true", "9", "false"), "unknown", "ready"),
    (("true", "false", "false", "0", "true"), "create_failed", "create_failed"),
    (("true", "false", "false", "0", "unknown"), "unknown", "unknown"),
])
def test_send_timeout_snapshot_and_trace_preserve_first_proven_unmet(tmp_path, fields, first, final):
    sheet, back, empty, count, create_failed = fields
    suffix = (f" source=probe sheet_visible={sheet} chat_back={back} composer_empty={empty} marker_static={count}"
              f" create_failed={create_failed} first_unmet={first} send_trace=5:chat_back,15:composer_cleared,30:{final}")
    if first == "composer_cleared":
        suffix += COMPOSER_UNREAD
    row = _step_row("send_message", "failed", "no_bubble", suffix)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].encode() + b"\n" == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=send_message"


def test_send_create_failed_stays_an_early_decision_wait_observation(tmp_path):
    row = _step_row("send_message", "failed", "no_bubble", SEND_WAIT, ms=750)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].encode() + b"\n" == row
    stale = row.replace(b"composer_empty_by=unknown", b"composer_empty_by=whitespace")
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + stale, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize(("old", "new"), [
    ("source=probe", "source=wait"), ("source=probe", "source=private"),
    ("sheet_visible=false", "sheet_visible=0"), ("chat_back=true", "chat_back=\"Back\""),
    ("composer_empty=true", "composer_empty=false"), ("composer_empty=true", "composer_empty=unknown"),
    ("marker_static=0", "marker_static=10"), ("marker_static=0", "marker_static=00"),
    ("marker_static=0", "marker_count=0"),
    ("create_failed=false", "create_failed=true"), ("first_unmet=marker", "first_unmet=ready"),
    ("first_unmet=marker", "first_unmet=chat_back"), ("15:composer_cleared", "11:composer_cleared"),
    ("15:composer_cleared", "15:private"), ("30:marker", "30:unknown"), ("30:marker", "30:ready"),
    ("30:marker", "30:marker account=demo"), ("30:marker", "30:marker\r"),
    (SEND_PROBE, ""),
])
def test_send_diagnostics_reject_out_of_alphabet_or_inconsistent_fields(tmp_path, old, new):
    assert SEND_PROBE.count(old) == 1
    row = _step_row("send_message", "failed", "no_bubble", SEND_PROBE.replace(old, new, 1))
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize(("step", "result", "detail"), [
    ("send_message", "passed", "ok"), ("send_message", "failed", "not_hittable"),
    ("agent_reply", "failed", "no_bubble"), ("signin_password", "failed", "no_bubble"),
])
def test_send_diagnostics_only_publish_on_send_no_bubble(tmp_path, step, result, detail):
    index = STEPS.index(step)
    row = _step_row(step, result, detail, SEND_PROBE)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:index]) + row, "failed")
    assert rc == 1 and "detail=missing_evidence" in lines[index]


@pytest.mark.parametrize("password", (MARKER, "equals_draft=true"))
def test_send_diagnostics_are_scanned_and_do_not_clear_recovered_open_issue(credential_step, password):
    env, sign_in, _ = credential_step
    env["TEST_RUNNER_REHEARSAL_PASSWORD"] = password
    env["XCODE_STATUS"] = "65"
    row = _step_row("send_message", "failed", "no_bubble", SEND_COMPOSER + COMPOSER_TEXT + " issues_before=1")
    skipped = [_step_row(step, "skipped", "after_failure", " issues_before=1") for step in STEPS[SEND_MESSAGE + 1:]]
    rows = [*_continued_rows()[:SEND_MESSAGE], row, *skipped]
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows))
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    if password == MARKER:
        frame = Path(env["SCANNED"]).read_bytes()
        report = _staged_report(frame)[1]
        assert run.stdout == _published_report(frame)
        assert report.splitlines(keepends=True)[1:] == [VOICE_PASS, DEFAULT_DEVICE_ROW, *rows, b"[rehearsal] overall=failed failed_step=open_instance\n"]
    else:
        assert run.stdout == b"[rehearsal] password_in_public_output=true reason=password_found\n[rehearsal] cleanup=ok\n" + UNVERIFIED_VERDICT
        assert not Path(env["SCANNED"]).exists()
    _assert_screens_handoff(env, rehearsal.SCREEN_UNVERIFIED if password == MARKER else None)


@pytest.mark.parametrize(("composer", "base"), [
    (COMPOSER_TEXT, SEND_COMPOSER),
    (COMPOSER_UNREAD, SEND_COMPOSER),
    (COMPOSER_UNREAD.replace("value_state=unknown", "value_state=nil") + " composer_match_kind=none", SEND_COMPOSER),
    (COMPOSER_UNREAD.replace("value_state=unknown", "value_state=non_text") + " composer_match_kind=ambiguous", SEND_COMPOSER),
    (" value_state=empty placeholder_state=present equals_ax_placeholder=false matches_known_chat_placeholder=false"
     " equals_draft=false value_contains_marker=false composer_len=0 value_whitespace_only=true value_len_exact=0"
     " composer_match_kind=text_field", SEND_COMPOSER),
    (" value_state=text placeholder_state=absent equals_ax_placeholder=unknown matches_known_chat_placeholder=false"
     " equals_draft=false value_contains_marker=false composer_len=1-9 value_whitespace_only=true value_len_exact=1"
     " composer_match_kind=text_view", SEND_COMPOSER),
    (COMPOSER_TEXT.replace("placeholder_state=present equals_ax_placeholder=false",
                           "placeholder_state=absent equals_ax_placeholder=unknown"), SEND_COMPOSER),
])
def test_send_composer_observation_reconstructs_without_changing_failure(tmp_path, composer, base):
    row = _step_row("send_message", "failed", "no_bubble", base + composer)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].encode() + b"\n" == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=send_message"


@pytest.mark.parametrize(("old", "new"), [
    (COMPOSER_TEXT, ""), (SEND_COMPOSER, SEND_WAIT), (SEND_COMPOSER, SEND_PROBE),
    ("value_state=text", "value_state=private"), ("value_state=text", "value_state=nil"),
    ("placeholder_state=present", "placeholder_state=absent"), ("equals_ax_placeholder=false", "equals_ax_placeholder=unknown"),
    ("equals_draft=true", "equals_draft=private"), ("value_contains_marker=true", "value_contains_marker=unknown"),
    ("matches_known_chat_placeholder=false", ""), ("composer_len=40+", "composer_len=0"),
    ("composer_len=40+", "composer_len=52"), ("composer_len=40+", "composer_len=unknown"),
    ("value_len_exact=4+", "value_len_exact=3"), ("value_len_exact=4+", "value_len_exact=22"),
    ("value_whitespace_only=false", "value_whitespace_only=true"),
    ("composer_match_kind=text_view", "composer_match_kind=unknown"),
    ("composer_match_kind=text_view", "composer_match_kind=text_view value=private"),
])
def test_send_composer_observation_rejects_out_of_scope_or_inconsistent_fields(tmp_path, old, new):
    suffix = SEND_COMPOSER + COMPOSER_TEXT
    assert suffix.count(old) == 1
    row = _step_row("send_message", "failed", "no_bubble", suffix.replace(old, new, 1))
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize(("result", "detail", "empty_by", "accepted"), [
    ("passed", "ok", "whitespace", True), ("passed", "ok", "placeholder", True),
    ("passed", "ok", "not_empty", False), ("passed", "ok", "unknown", False), ("passed", "ok", "", False),
    ("failed", "no_bubble", "whitespace", True), ("failed", "no_bubble", "not_empty", True),
    ("failed", "not_hittable", "unknown", True), ("failed", "not_hittable", "whitespace", False),
    ("skipped", "after_failure", "unknown", True), ("skipped", "after_failure", "whitespace", False),
])
def test_send_empty_reason_only_reports_a_strict_observation(tmp_path, result, detail, empty_by, accepted):
    prefix = CANDIDATES[:SEND_MESSAGE]
    if result == "skipped":
        prefix = [CANDIDATES[0], _step_row("list_instance", "failed", "not_found")]
    extra = SEND_PROBE if detail == "no_bubble" else (SEND_NOT_HITTABLE_SEND if detail == "not_hittable" else "")
    row = _step_row("send_message", result, detail, extra, empty_by=empty_by)
    _, lines = _run_report(tmp_path, b"".join([*prefix, row]), "failed")
    assert (lines[SEND_MESSAGE].encode() + b"\n" == row) is accepted
    if not accepted:
        assert lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize("snapshot", [
    SEND_NOT_HITTABLE_SEND,
    SEND_NOT_HITTABLE_COMPOSER,
    SEND_NOT_HITTABLE_COMPOSER.replace("send_stage=composer_tap", "send_stage=composer_inspect")
    .replace("composer_count=1", "composer_count=ambiguous"),
    SEND_NOT_HITTABLE_COMPOSER.replace("send_stage=composer_tap", "send_stage=composer_draft")
    .replace("home_cards_present=true", "home_cards_present=false"),
    " target=composer send_stage=composer_inspect exists=false hittable=unknown enabled=unknown in_window=unknown in_viewport=unknown"
    " keyboard_up=true covered_by_keyboard=unknown covered_by_tabbar=false covered_by_cards=false composer_count=0"
    " home_cards_present=false scroll_needed=unknown"
    " send_unknowns=known,query_error,late_issue,not_attempted,not_attempted,known,not_attempted,known,known,known,known,budget_exhausted",
    # QuickPath intro panel case: `keyboard_up=false` while `in_viewport=false` and `covered_by_keyboard=true`
    SEND_NOT_HITTABLE_SEND.replace("keyboard_up=true", "keyboard_up=false"),
])
def test_send_not_hittable_diagnostics_reconstruct_for_composer_and_send_button(tmp_path, snapshot):
    row = _step_row("send_message", "failed", "not_hittable", snapshot)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].encode() + b"\n" == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=send_message"


@pytest.mark.parametrize(("old", "new"), [
    (SEND_NOT_HITTABLE_SEND, ""),
    ("target=send_button", "target=composer"),
    ("send_stage=send_tap", "send_stage=composer_tap"),
    ("send_stage=send_tap", "send_stage=private"),
    ("kb_false_in_viewport_true_covered_true", ""),
    ("in_viewport=false", "in_viewport=yes"),
    ("in_viewport=false", "in_viewport=unknown"),
    ("cards_false_with_covered_true", ""),
    ("cards_false_with_covered_unknown", ""),
    ("composer_count=1", "composer_count=2"),
    ("composer_count=1", "composer_count=unknown"),
    ("hittable=false", "hittable=unknown"),
    ("scroll_needed=false", "scroll_needed=yes"),
    ("send_unknowns=" + ",".join(["known"] * 12), "send_unknowns=" + ",".join(["known"] * 11)),
    ("send_unknowns=" + ",".join(["known"] * 12), "send_unknowns=query_error," + ",".join(["known"] * 11)),
    ("send_unknowns=" + ",".join(["known"] * 12), "send_unknowns=" + ",".join(["known"] * 12) + " extra=1"),
])
def test_send_not_hittable_diagnostics_reject_inconsistent_or_out_of_alphabet_fields(tmp_path, old, new):
    base = SEND_NOT_HITTABLE_SEND
    if old == "kb_false_in_viewport_true_covered_true":
        mutated = base.replace("in_viewport=false", "in_viewport=true").replace("keyboard_up=true", "keyboard_up=false")
    elif old == "cards_false_with_covered_true":
        mutated = base.replace("covered_by_cards=false", "covered_by_cards=true").replace(
            "home_cards_present=true", "home_cards_present=false"
        )
    elif old == "cards_false_with_covered_unknown":
        mutated = (
            base.replace("covered_by_cards=false", "covered_by_cards=unknown")
            .replace("home_cards_present=true", "home_cards_present=false")
            .replace("send_unknowns=" + ",".join(["known"] * 12),
                     "send_unknowns=" + ",".join(["known"] * 8 + ["query_error"] + ["known"] * 3))
        )
    else:
        assert base.count(old) == 1
        mutated = base.replace(old, new, 1)
    row = _step_row("send_message", "failed", "not_hittable", mutated)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize(("step", "result", "detail"), [
    ("send_message", "passed", "ok"),
    ("send_message", "failed", "no_bubble"),
    ("send_message", "skipped", "after_failure"),
    ("open_conversation", "failed", "new_conversation_unavailable"),
])
def test_send_not_hittable_diagnostics_only_publish_on_send_not_hittable(tmp_path, step, result, detail):
    index = STEPS.index(step)
    prefix = [CANDIDATES[0], _step_row("list_instance", "failed", "not_found")] if result == "skipped" else CANDIDATES[:index]
    row = _step_row(step, result, detail, SEND_NOT_HITTABLE_SEND)
    rc, lines = _run_report(tmp_path, b"".join([*prefix, row]), "failed")
    assert rc == 1 and "detail=missing_evidence" in lines[index]


@pytest.mark.parametrize("password", (MARKER, "covered_by_keyboard=true", "target=send_button", "send_stage=send_tap"))
def test_send_not_hittable_diagnostics_are_covered_by_credential_scan(credential_step, password):
    env, sign_in, _ = credential_step
    env["TEST_RUNNER_REHEARSAL_PASSWORD"] = password
    env["XCODE_STATUS"] = "65"
    row = _step_row("send_message", "failed", "not_hittable", SEND_NOT_HITTABLE_SEND + " issues_before=1")
    skipped = [_step_row(step, "skipped", "after_failure", " issues_before=1") for step in STEPS[SEND_MESSAGE + 1:]]
    rows = [*_continued_rows()[:SEND_MESSAGE], row, *skipped]
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows))
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    if password == MARKER:
        frame = Path(env["SCANNED"]).read_bytes()
        report = _staged_report(frame)[1]
        assert run.stdout == _published_report(frame)
        assert report.splitlines(keepends=True)[1:] == [
            VOICE_PASS, DEFAULT_DEVICE_ROW, *rows, b"[rehearsal] overall=failed failed_step=open_instance\n"
        ]
    else:
        assert run.stdout == b"[rehearsal] password_in_public_output=true reason=password_found\n[rehearsal] cleanup=ok\n" + UNVERIFIED_VERDICT
        assert not Path(env["SCANNED"]).exists()
    _assert_screens_handoff(env, rehearsal.SCREEN_UNVERIFIED if password == MARKER else None)


@pytest.mark.parametrize(("result", "detail", "send_by", "accepted"), [
    ("passed", "ok", "hittable", True),
    ("passed", "ok", "coordinate", True),
    ("passed", "ok", "", False),
    ("passed", "ok", "magic", False),
    ("failed", "no_bubble", "hittable", True),
    ("failed", "no_bubble", "coordinate", True),
    ("failed", "no_bubble", "", False),
    ("failed", "not_hittable", "hittable", True),
    ("failed", "not_hittable", "coordinate", False),
    ("failed", "not_hittable", "", False),
    ("skipped", "after_failure", "", True),
    ("skipped", "after_failure", "hittable", False),
])
def test_send_by_field_enforces_closed_alphabet_and_step_scope(tmp_path, result, detail, send_by, accepted):
    prefix = [CANDIDATES[0], _step_row("list_instance", "failed", "not_found")] if result == "skipped" else CANDIDATES[:SEND_MESSAGE]
    extra = SEND_PROBE if detail == "no_bubble" else (SEND_NOT_HITTABLE_SEND if detail == "not_hittable" else "")
    row = _step_row("send_message", result, detail, extra, send_by=send_by)
    _, lines = _run_report(tmp_path, b"".join([*prefix, row]), "failed")
    assert (lines[SEND_MESSAGE].encode() + b"\n" == row) is accepted
    if not accepted:
        assert lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize(("raw_102", "coord", "reply_failed", "receipt", "status", "expected"), [
    (False, False, False, b"0\n", "passed", b"counts limit=none"),
    (False, True, False, b"0\n", "passed", b"counts limit=send_by_coordinate"),
    (True, True, False, b"1\n", "failed", b"counts limit=issue_102_landing_probe+send_by_coordinate"),
    (False, True, True, b"0\n", "failed", b"fails reason=reviewer_step_unproven"),
    (False, True, False, b"1\n", "failed", b"fails reason=unallowed_issue"),
    (False, True, False, b"0\n", "failed", b"fails reason=xctest_unproven"),
])
def test_submission_verdict_handles_send_by_coordinate_and_combined_102_limits(
    tmp_path, raw_102, coord, reply_failed, receipt, status, expected
):
    rows = (_raw_102_continued_rows() if raw_102 else CANDIDATES).copy()
    if coord:
        rows[SEND_MESSAGE] = rows[SEND_MESSAGE].replace(
            b"send_by=hittable", b"send_by=coordinate" + SEND_TAP_GEOMETRY.encode()
        )
    if reply_failed:
        reply_idx = STEPS.index("agent_reply")
        rows[reply_idx] = _step_row("agent_reply", "failed", "no_reply", " agent_bubble=false")
        rows[reply_idx + 1:] = [_step_row(step, "skipped", "after_failure") for step in STEPS[reply_idx + 1:]]
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows) + b"[rehearsal-completion] strict_issues=" + receipt)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    verdict, _ = _staged_report(rehearsal.render_report(tmp_path, "success", status, "exited", submission=True))
    assert verdict == b"[rehearsal] verdict=" + expected + b"\n"


@pytest.mark.parametrize("password", [
    "send_by=coordinate",
    "verdict=counts limit=send_by_coordinate",
    "verdict=counts limit=issue_102_landing_probe+send_by_coordinate",
])
def test_send_by_coordinate_verdict_is_covered_by_credential_scan(credential_step, password):
    env, sign_in, _ = credential_step
    rows = _raw_102_continued_rows() if "102" in password else CANDIDATES.copy()
    rows[SEND_MESSAGE] = rows[SEND_MESSAGE].replace(
        b"send_by=hittable", b"send_by=coordinate" + SEND_TAP_GEOMETRY.encode()
    )
    receipt = b"[rehearsal-completion] strict_issues=1\n" if "102" in password else b"[rehearsal-completion] strict_issues=0\n"
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows) + receipt)
    env.update(XCODE_STATUS="65" if "102" in password else "0", TEST_RUNNER_REHEARSAL_PASSWORD=password)
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    assert b"password_in_public_output=true reason=password_found\n" in run.stdout
    assert not Path(env["SCANNED"]).exists()


@pytest.mark.parametrize(("result", "detail", "bubble", "accepted"), [
    ("passed", "ok", "true", True), ("passed", "ok", "false", True), ("passed", "ok", "unknown", True),
    ("failed", "no_reply", "false", True), ("failed", "no_echo", "true", True), ("failed", "ax_unread", "unknown", True),
    ("failed", "test_issue", "unknown", True), ("failed", "no_reply", "unknown", False),
    ("failed", "no_echo", "false", False), ("failed", "ax_unread", "true", False), ("passed", "ok", "", False),
])
def test_reply_bubble_is_a_secondary_signal_not_a_pass_gate(tmp_path, result, detail, bubble, accepted):
    rows = CANDIDATES.copy()
    index = STEPS.index("agent_reply")
    suffix = f" agent_bubble={bubble}" if bubble else ""
    if detail == "test_issue":
        suffix = (" issue_type=unknown_type issue_class=unrecognized issue_raw_type=other issue_raw_value=16 issue_severity=unknown issue_is_failure=unknown"
                  " issue_first_step=agent_reply issue_first_phase=step_body" + suffix)
    row = _step_row("agent_reply", result, detail, suffix)
    rc, lines = _run_report(tmp_path, b"".join([*rows[:index], row]))
    assert rc == 1  # Later steps are intentionally absent, regardless of this row's acceptance.
    assert (lines[index].encode() + b"\n" == row) is accepted
    if not accepted:
        assert lines[index].endswith("detail=missing_evidence")


def test_missing_reply_bubble_does_not_reclassify_other_step_poison(tmp_path):
    row = CANDIDATES[0].rstrip(b"\n") + b" agent_bubble=true\n"
    _, lines = _run_report(tmp_path, row)
    assert lines[0].endswith("detail=missing_evidence")
    assert all("agent_bubble" not in line for line in lines)


def test_system_python_scans_and_publishes_member_and_voice(tmp_path):
    python = "/usr/bin/python3" if sys.platform == "darwin" else shutil.which("python3.9")
    if not python:
        pytest.skip("Python 3.9 is not installed; the static compat test still runs")
    rows = CANDIDATES.copy()
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(b"landing=workbench", b"landing=workbench_member").replace(
        b"ax_issues=0", b"ax_issues=99"
    )
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows))
    voice = b"[rehearsal] step=voice_transcribe result=skipped http=200 chars=0 words_match=false ms=42 detail=consent_not_granted\n"
    (tmp_path / "voice.log").write_bytes(voice)
    scan = _scan_report(tmp_path, python)
    report = _scanned_candidate(tmp_path, scan)
    assert report.splitlines(keepends=True)[1:-1] == [voice, *rows]
    voice_run = subprocess.run([python, "-I", str(SCRIPT.with_name("review_voice_probe.py"))],
                               env={"PRIVATE_DIR": str(tmp_path)}, capture_output=True, check=False, timeout=8)
    assert (voice_run.returncode, voice_run.stderr) == (1, b"")
    assert re.fullmatch(rb"\[rehearsal\] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=\d+ detail=missing_password\n",
                        voice_run.stdout)


@pytest.mark.parametrize(("mode", "expected_count", "failed_step", "reasons"), [
    ("unknown_seed", 2, "lines_withheld", (("alphabet", "ui", 1), ("prefix", "voice", 1))),
    ("inconsistent", 1, "open_instance", (("consistency", "ui", 1),)),
    ("truncated", 1, "delete_account_entry", (("other", "ui", 1),)),
    ("clamped", 99, "lines_withheld", (("alphabet", "ui", 1), ("prefix", "voice", 99))),
])
def test_scan_withholds_invalid_rows_and_publishes_other_evidence(tmp_path, mode, expected_count, failed_step, reasons):
    raw = tmp_path / "raw-rehearsal.log"
    voice = tmp_path / "voice.log"
    rows = CANDIDATES.copy()
    original_voice = VOICE_PASS
    if mode == "unknown_seed":
        rows.insert(OPEN_INSTANCE, b"[rehearsal] unknown=" + MARKER.encode() + b"\n")
        original_voice = b"private " + MARKER.encode() + b"\n" + VOICE_PASS
    elif mode == "inconsistent":
        # Known vocabulary, wrong combination: cannot claim passed with unapproved consent.
        rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(b"not_shown", b"not_passed")
    elif mode == "truncated":
        rows[-1] = rows[-1][:-1]
    else:
        rows.insert(1, b"[rehearsal] " + MARKER.encode() + b"\n")
        original_voice = VOICE_PASS + (b"unrecognized " + MARKER.encode() + b"\n") * 100
    raw.write_bytes(b"XCTest noise unrelated to the protocol\n" + b"".join(rows))
    voice.write_bytes(original_voice)
    scan = _scan_report(tmp_path, sys.executable, "failed" if mode == "truncated" else "passed")
    report = _scanned_candidate(tmp_path, scan)
    assert MARKER.encode() not in scan.stdout + report
    assert b"unknown=" not in report and b"not_passed" not in report
    expected = CANDIDATES.copy()
    if failed_step in STEPS:
        expected[STEPS.index(failed_step)] = _step_row(failed_step, "failed", "missing_evidence").replace(b"ms=42", b"ms=0")
    assert report.splitlines(keepends=True)[1:] == [
        VOICE_PASS, *expected, f"[rehearsal] lines_withheld={expected_count}\n".encode(),
        *(f"[rehearsal] withheld_reason={reason} source={source} count={count}\n".encode()
          for reason, source, count in reasons),
        f"[rehearsal] overall=failed failed_step={failed_step}\n".encode(),
    ]


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing", "raw_log_missing"), ("not_a_file", "raw_log_unreadable"),
    ("too_large", "raw_log_unreadable"), ("scanner_exception", "scanner_crashed"),
])
def test_scan_blocked_reason_stays_closed(tmp_path, fault, reason):
    raw = tmp_path / "raw-rehearsal.log"
    if fault == "not_a_file":
        os.mkfifo(raw)
    elif fault == "too_large":
        with raw.open("wb") as stream:
            stream.truncate(rehearsal.MAX_LOG + 1)
    elif fault == "scanner_exception":
        raw.write_bytes(b"".join(CANDIDATES))
        # Inject an unexpected exception at the real CLI boundary without adding a product test seam.
        broken = tmp_path / "broken.py"
        broken.write_text(SCRIPT.read_text().replace("    match = LINE.fullmatch(raw)",
                                                    f"    raise TypeError({MARKER!r})", 1))
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    if fault == "scanner_exception":
        scan = subprocess.run([sys.executable, "-I", str(broken), "scan-password", str(tmp_path), "passed"],
                              env={"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER}, capture_output=True, check=False, timeout=8)
    else:
        scan = _scan_report(tmp_path, sys.executable)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, f"unknown {reason}\n".encode(), b"")
    assert not (tmp_path / "public-report.log").exists()
    assert MARKER.encode() not in scan.stdout


def test_workflow_secret_environment_and_bounded_media():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert not re.search(r"recordVideo|\$\{?GITHUB_STEP_SUMMARY", text, re.I)
    assert not re.search(r"APP_STORE_CONNECT|\bASC_|SIGNING_CERT|\.p12\b|FASTLANE|\bMATCH_", text, re.I)
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert list(workflow["on"]) == ["workflow_dispatch"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "env" not in workflow["jobs"]["rehearsal"]
    job = workflow["jobs"]["rehearsal"]
    assert job["environment"] == "ios-review-rehearsal"
    steps = job["steps"]
    release, = (i for i, step in enumerate(steps) if "prove it excludes" in step.get("name", ""))
    preflight, = (i for i, step in enumerate(steps) if step.get("id") == "password-preflight")
    transcribe, = (i for i, step in enumerate(steps) if step.get("id") == "voice-transcribe")
    sign_in, = (i for i, step in enumerate(steps) if step.get("id") == "signin")
    assert release < preflight < transcribe < sign_in
    assert steps[preflight]["env"] == {"CREDENTIAL_RUN": "${{ inputs.credential_run }}"}
    # Github maps the preflight's raw failure outcome to a successful
    # conclusion only when this typed dispatch boolean is true.
    assert steps[preflight]["continue-on-error"] == "${{ inputs.credential_run }}"
    assert all("continue-on-error" not in step for i, step in enumerate(steps) if i != preflight)
    assert steps[transcribe]["env"] == {"REHEARSAL_VOICE_PASSWORD": "${{ secrets.APP_REVIEW_DEMO_PASSWORD }}"}
    assert steps[sign_in]["env"] == {
        "TEST_RUNNER_REHEARSAL_PASSWORD": "${{ secrets.APP_REVIEW_DEMO_PASSWORD }}",
        "TEST_RUNNER_REHEARSAL_VOICE_CONSENT_PROBE": "${{ inputs.voice_consent_probe }}",
        "TEST_RUNNER_REHEARSAL_VOICE_CONSENT_STATE": "${{ steps.voice-transcribe.outputs.consent_state }}",
        "PREFLIGHT": "${{ steps.password-preflight.outcome }}",
        "VOICE_STATUS": "${{ steps.voice-transcribe.outcome }}",
    }
    diagnostics, cleanup, upload, disposition = steps[sign_in + 1:]
    assert "env" not in diagnostics and "uses" not in diagnostics
    assert cleanup["id"] == "final-cleanup" and cleanup["if"] == "${{ always() }}"
    assert upload["id"] == "upload-failure-screens"
    assert upload["if"] == ("${{ !cancelled() && inputs.credential_run && steps.final-cleanup.outcome == 'success'"
                            " && contains(fromJSON('[\"ready lt256k\",\"ready 256k-1m\",\"ready 1m-2m\",\"ready 2m-8m\"]'),"
                            " steps.signin.outputs.screens) }}")
    assert upload["with"] == {
        "name": "rehearsal-screens-${{ github.run_id }}", "retention-days": "3", "if-no-files-found": "error",
        "path": "".join("${{ runner.temp }}/review-rehearsal-screens/" + name + "\n" for name in rehearsal.SCREEN_NAMES),
    }
    assert disposition["if"] == ("${{ always() && inputs.credential_run && steps.signin.outcome != ''"
                                 " && steps.signin.outcome != 'skipped' }}")
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["credential_run"]["type"] == "boolean" and inputs["credential_run"]["default"] == "false"
    assert "destination" not in inputs and "capture_screens" not in inputs
    assert inputs["device"] == {
        "description": "Pinned iOS 27.2 rehearsal simulator", "type": "choice", "required": "true",
        "default": "iphone-18-pro-max", "options": ["iphone-18-pro-max", "iphone-17e", "ipad-a16"],
    }
    voice = inputs["voice_consent_probe"]
    assert voice["type"] == "boolean" and voice["default"] == "false"
    assert len(re.findall(r"\$\{\{\s*secrets\b", text)) == 2
    assert text.count("secrets.APP_REVIEW_DEMO_PASSWORD") == 2
    assert steps[transcribe]["if"] == "${{ inputs.credential_run && success() && runner.debug != '1' }}"
    assert steps[sign_in]["if"] == ("${{ inputs.credential_run && !cancelled() && (steps.voice-transcribe.outcome == 'success'"
                                     " || steps.voice-transcribe.outcome == 'failure') && runner.debug != '1' }}")
    assert '"$PRIVATE_DIR/voice.log" 2>/dev/null' in steps[transcribe]["run"]
    assert [step["uses"].split("@", 1)[0] for step in steps if "uses" in step] == [
        "actions/checkout", "actions/setup-node", "actions/upload-artifact",
    ]
    assert all(not re.search(r"\$\{\{[^}]*secrets\b", step.get("run", "")) for step in steps)
    for i in (transcribe, sign_in):
        run = steps[i]["run"]
        assert run.splitlines()[0] == "set +x"
        assert not re.search(r"\becho\b|\bset\s+-\S*x|\bxtrace\b", run)
    assert all("xcresulttool" not in step.get("run", "") for step in steps)


def test_voice_shell_keeps_only_closed_consent_output(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "voice.py").write_text('''import os
import sys
assert not {"GITHUB_ENV", "GITHUB_STEP_SUMMARY", "GITHUB_PATH", "GITHUB_STATE"} & os.environ.keys()
password = os.environ.pop("REHEARSAL_VOICE_PASSWORD")
assert password and password not in sys.argv
with open(os.environ["GITHUB_OUTPUT"], "a") as out:
    out.write("consent_state=declined\\n")
print(password)
print(password, file=sys.stderr)
''')
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    block = next(step["run"] for step in steps if step.get("id") == "voice-transcribe")
    block = block.replace("/usr/bin/python3", shlex.quote(sys.executable))
    files = {key: str(tmp_path / key) for key in COMMAND_FILES}
    ran = subprocess.run(["/bin/bash", "-c", block], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "REHEARSAL_VOICE_PASSWORD": MARKER, **files,
    })
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, b"", b"")
    assert Path(files["GITHUB_OUTPUT"]).read_text() == "consent_state=declined\n"
    assert not any(Path(files[key]).exists() for key in COMMAND_FILES if key != "GITHUB_OUTPUT")
    assert (private / "voice.log").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("wrong_revision", [False, True], ids=["workflow-revision", "source-helper-rejected"])
def test_verify_checkout_stages_workflow_revision_tools(tmp_path, wrong_revision):
    # Execute the actual step, with different bytes at the two Git revisions.
    # Selecting the checked-out copy must not satisfy the staging contract.
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step, = (step for step in workflow["jobs"]["rehearsal"]["steps"]
             if step.get("env", {}).get("SOURCE_SHA") == "${{ steps.dispatch.outputs.source_sha }}")
    checkout, trusted, private, tools, xcode = (tmp_path / name for name in ("source", "trusted", "private", "bin", "Xcode"))
    for directory in (checkout, trusted, tools, xcode):
        directory.mkdir()
    staged_names = {
        "review_rehearsal.py": "report.py",
        "helper_crash_report.py": "helper_crash_report.py",
        "review_voice_probe.py": "voice.py",
        "check_rehearsal_instance_copy.py": "check-copy.py",
        "select_simulator.py": "select-simulator.py",
    }
    for tree, marker in ((checkout, "selected source revision"), (trusted, "trusted workflow revision")):
        scripts = tree / "ios/scripts"
        scripts.mkdir(parents=True)
        for name in staged_names:
            script = f"# {marker}: {name}\n"
            if name == "review_rehearsal.py":
                script += "import sys\nassert sys.argv[1:] == ['allow-dispatch-origin']\n"
            if name == "check_rehearsal_instance_copy.py":
                script += ("import sys\nassert sys.argv[1:] == "
                           "['ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift', 'ui/src/i18n']\n")
            (scripts / name).write_text(script, encoding="utf-8")
    driver = checkout / "ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift"
    driver.parent.mkdir()
    driver.touch()
    for name, script in {
        "git": """#!/bin/bash
set -eu
case "$1" in
  rev-parse) [[ "$2" == HEAD ]]; printf '%s\\n' "$SOURCE_SHA" ;;
  merge-base)
    [[ "$2:$3:$4" == "--is-ancestor:$SOURCE_SHA:origin/master" ]]
    printf 'approved checkout\\n' >> "$GIT_CHECKS" ;;
  show)
    ref=${2%%:*}
    path=${2#*:}
    case "$ref" in
      "$GITHUB_SHA") tree=$TRUSTED_TREE ;;
      HEAD|"$SOURCE_SHA") tree=$PWD ;;
      *) exit 2 ;;
    esac
    if [[ "$SERVE_SOURCE_HELPER" == 1 && "$path" == ios/scripts/review_voice_probe.py ]]; then tree=$PWD; fi
    /bin/cat "$tree/$path" ;;
  diff)
    [[ "$2:$3:$4:$5" == "--quiet:$GITHUB_SHA:HEAD:--" ]]
    [[ "$6" == ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift ]]
    [[ "$7" == ios/AvibeRealGateUITests/SendProbeUITests.swift ]]
    [[ "$8" == ios/AvibeSheetFixture/SheetFixtureApp.swift ]]
    printf 'matching driver and fixture\\n' >> "$GIT_CHECKS" ;;
  *) exit 2 ;;
esac
""",
        "xcodebuild": "#!/bin/bash\nprintf 'Xcode 27.2\\n'\n",
        "xcrun": "#!/bin/bash\nprintf '27.2\\n'\n",
    }.items():
        tool = tools / name
        tool.write_text(script, encoding="utf-8")
        tool.chmod(0o700)
    # macOS's /usr/bin/python3 is an Xcode shim; do not invoke real Xcode.
    script = step["run"].replace("/usr/bin/python3", shlex.quote(sys.executable))
    git_checks = tmp_path / "git-checks"
    run = subprocess.run(
        ["/bin/bash", "-c", script], cwd=checkout, capture_output=True, timeout=8,
        env={"PATH": f"{tools}:/usr/bin:/bin", "DEVELOPER_DIR": str(xcode), "PRIVATE_DIR": str(private),
             "TRUSTED_TREE": str(trusted), "SOURCE_SHA": "1" * 40, "GITHUB_SHA": "2" * 40,
             "SERVE_SOURCE_HELPER": str(int(wrong_revision)), "GIT_CHECKS": str(git_checks)},
    )
    assert (run.returncode, run.stdout, run.stderr) == (0, b"", b"")
    assert git_checks.read_text().splitlines() == ["approved checkout", "matching driver and fixture"]
    staged = {name: (private / dest).read_bytes() for name, dest in staged_names.items()}
    expected = {name: (trusted / "ios/scripts" / name).read_bytes() for name in staged_names}
    def assert_trusted_bytes():
        assert staged == expected, "staged tools must match the workflow revision"

    if wrong_revision:
        helper = "review_voice_probe.py"
        assert staged[helper] == (checkout / "ios/scripts" / helper).read_bytes()
        with pytest.raises(AssertionError, match="staged tools must match the workflow revision"):
            assert_trusted_bytes()
        assert {name for name in staged if staged[name] != expected[name]} == {helper}
    else:
        assert_trusted_bytes()


@pytest.fixture
def credential_step(tmp_path):
    # Use the real shell step and redirect only platform tool calls. No test
    # hooks in the workflow, no simulator, and no inherited credentials.
    private = tmp_path / "evidence"
    private.mkdir()
    (private / "report.py").write_bytes(SCRIPT.read_bytes())
    (private / "voice.log").write_bytes(VOICE_PASS)
    ui_rows = tmp_path / "ui-rows"
    ui_rows.write_bytes(b"".join(CANDIDATES))
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in {
        "xcodebuild": """#!/bin/bash
set -eu
[[ -z "${GITHUB_OUTPUT+x}${GITHUB_ENV+x}${GITHUB_STEP_SUMMARY+x}${GITHUB_PATH+x}${GITHUB_STATE+x}" ]] || exit 2
/bin/mkdir "$PRIVATE_DIR/Rehearsal.xcresult"
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD" >&2
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD" > "$PRIVATE_DIR/Rehearsal.xcresult/private"
if [[ "$TEST_RUNNER_REHEARSAL_PASSWORD" != *$'\\n'* ]]; then
  printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD"
fi
/bin/cat "$UI_ROWS"
if [[ "$PAUSE_AT" == xcodebuild ]]; then
  on_term() {
    if [[ "$REWRITE_ON_TERM" == 1 ]]; then
      /bin/sleep 2
      /bin/mkdir -p "$PRIVATE_DIR/Rehearsal.xcresult"
      printf 'synthetic late evidence\\n' > "$PRIVATE_DIR/Rehearsal.xcresult/late"
    fi
    printf 'terminated\\n' > "$STOPPED"
    exit 143
  }
  trap on_term TERM
  : > "$READY"
  while :; do /bin/sleep 0.05; done
fi
if [[ "$XCODE_STATUS" == signal ]]; then kill -TERM "$$"; fi
exit "$XCODE_STATUS"
""",
        "scan": """#!/bin/bash
set -eu
if [[ "$1" == -I && "$3" == simulator-booted ]]; then
  [[ -z "${TEST_RUNNER_REHEARSAL_PASSWORD+x}" && "$4" == synthetic-simulator ]] || exit 2
  printf 'list\n' >> "$SIM_CALLS"
  printf 'true\n'
  exit 0
fi
if [[ "$1" == -I && "$3" == stage-failure-screens ]]; then
  exec "$TEST_PYTHON" "$@"
fi
[[ -z "${GITHUB_OUTPUT+x}${GITHUB_ENV+x}${GITHUB_STEP_SUMMARY+x}${GITHUB_PATH+x}${GITHUB_STATE+x}" ]] || exit 2
if [[ "$5" != voice_gate ]]; then
  "$TEST_PYTHON" -c 'import os, stat, sys; sys.exit(stat.S_IMODE(os.stat(sys.argv[1]).st_mode) != 0o600)' "$PRIVATE_DIR/raw-rehearsal.log"
fi
if [[ "$PAUSE_AT" == scan ]]; then
  printf 'partial private verdict\\n'
  trap 'printf "terminated\\n" > "$STOPPED"; exit 143' TERM
  : > "$READY"
  while :; do /bin/sleep 0.05; done
fi
if [[ -n "$SCAN_VERDICT" ]]; then
  printf '%s\\n' "$SCAN_VERDICT"
  exit 1
fi
if [[ "$RAW_UNREADABLE" == 1 ]]; then
  /bin/rm "$PRIVATE_DIR/raw-rehearsal.log"
  /usr/bin/mkfifo "$PRIVATE_DIR/raw-rehearsal.log"
fi
if "$TEST_PYTHON" "$@"; then
  /bin/cp "$PRIVATE_DIR/public-report.log" "$SCANNED"
  exit "$AFTER_SCAN_STATUS"
else
  exit $?
fi
""",
        "xcrun": """#!/bin/bash
set -eu
[[ "$1" == simctl && "$3" == synthetic-simulator ]] || exit 2
[[ -z "${TEST_RUNNER_REHEARSAL_PASSWORD+x}" ]] || { printf 'secret environment\\n' >> "$SIM_CALLS"; exit 2; }
if [[ "$2" == erase && "$WRITE_AT_ERASE" == 1 ]]; then
  /bin/mkdir -p "$PRIVATE_DIR/Rehearsal.xcresult"
  printf 'synthetic simulator tail\\n' > "$PRIVATE_DIR/Rehearsal.xcresult/late"
fi
printf '%s\\n' "$2" >> "$SIM_CALLS"
case "$2:$SIM_ALREADY_DONE" in
  terminate:terminate)
    printf '%s\\n' 'An error was encountered processing the command (domain=NSPOSIXErrorDomain, code=3):' \\
      'The operation couldn’t be completed. found nothing to terminate' 'found nothing to terminate' >&2
    exit 3 ;;
  terminate:other_esrch)
    printf '%s\\n' 'An error was encountered processing the command (domain=NSPOSIXErrorDomain, code=3):' 'private diagnostic' >&2
    exit 3 ;;
  shutdown:shutdown)
    printf '%s\\n' 'An error was encountered processing the command (domain=com.apple.CoreSimulator.SimError, code=405):' \\
      'Unable to shutdown device in current state: Shutdown' >&2
    exit 149 ;;
  shutdown:other_state)
    printf '%s\\n' 'An error was encountered processing the command (domain=com.apple.CoreSimulator.SimError, code=405):' \\
      'Unable to shutdown device in current state: Shutting Down' >&2
    exit 149 ;;
esac
if [[ "$2" == erase ]]; then
  case "$STAGED_AT_ERASE" in
    change) printf '%s\\n' 'unexpected private row' >> "$PRIVATE_DIR/public-report.log" ;;
    nul) printf '\\000private tail\\n' >> "$PRIVATE_DIR/public-report.log" ;;
    missing) /bin/rm "$PRIVATE_DIR/public-report.log" ;;
  esac
  if [[ "$PAUSE_AT" == cleanup ]]; then
    : > "$READY"
    /bin/sleep 0.5
  fi
  if [[ "$ERASE_TIMEOUT" == 1 ]]; then exec /bin/sleep 30; fi
fi
[[ "$2" != "$FAIL_SIM" ]]
""",
        "rm": """#!/bin/bash
set -eu
if [[ "$REMOVE_FAIL" == 1 ]]; then exit 1; fi
/bin/rm "$@"
if [[ "$REWRITE_ON_FIRST_SWEEP" == 1 && "$*" == *Rehearsal.xcresult* && ! -e "$REWROTE" ]]; then
  : > "$REWROTE"
  /bin/mkdir "$PRIVATE_DIR/Rehearsal.xcresult"
  printf 'synthetic late evidence\\n' > "$PRIVATE_DIR/Rehearsal.xcresult/late"
fi
""",
    }.items():
        tool = tools / name
        tool.write_text(script)
        tool.chmod(0o700)
    env = {
        "PATH": f"{tools}:/usr/bin:/bin", "PRIVATE_DIR": str(private), "SIMULATOR_ID": "synthetic-simulator",
        "RUNNER_TEMP": str(tmp_path),
        "TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "TEST_PYTHON": sys.executable,
        **{key: str(tmp_path / key) for key in COMMAND_FILES},
        "SIM_CALLS": str(tmp_path / "sim-calls"), "READY": str(tmp_path / "ready"), "STOPPED": str(tmp_path / "stopped"),
        "PAUSE_AT": "", "REWRITE_ON_TERM": "0", "WRITE_AT_ERASE": "0", "REWRITE_ON_FIRST_SWEEP": "0",
        "REWROTE": str(tmp_path / "rewrote"),
        "XCODE_STATUS": "0", "SCAN_VERDICT": "", "AFTER_SCAN_STATUS": "0", "RAW_UNREADABLE": "0",
        "FAIL_SIM": "", "SIM_ALREADY_DONE": "", "STAGED_AT_ERASE": "", "ERASE_TIMEOUT": "0", "REMOVE_FAIL": "0",
        "REHEARSAL_DEVICE": "iphone-18-pro-max", "VOICE_STATUS": "success", "PREFLIGHT": "success", "UI_ROWS": str(ui_rows), "SCANNED": str(tmp_path / "scanned"),
    }
    steps = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    sign_in, = (step["run"] for step in steps if step.get("id") == "signin")
    for name in ("xcodebuild", "xcrun"):
        sign_in = sign_in.replace(f"/usr/bin/{name}", shlex.quote(str(tools / name)))
    sign_in = sign_in.replace("/usr/bin/python3", shlex.quote(str(tools / "scan")))
    sweep = next(step["run"] for step in steps if step.get("id") == "final-cleanup")
    return env, sign_in, sweep.replace("/usr/bin/xcrun", shlex.quote(str(tools / "xcrun")))


@pytest.mark.parametrize(("credential_run", "fault", "diagnostic", "exit_code", "inherited"), [
    ("false", "", b"", None, {}), ("true", "", b"", None, {}),
    ("false", "stderr-only", b"incomplete case=passed reason=receipt", None, {}),
    ("false", "no-first-pass", b"incomplete case=passed reason=status", 65, {}),
    ("true", "no-first-pass", b"incomplete case=passed reason=status", 65, {}),
    ("false", "no-first-pass", b"incomplete case=passed reason=status", 65, {"APP_REVIEW_DEMO_PASSWORD": ""}),
    ("false", "no-first-pass", b"incomplete case=passed reason=status", 65, {"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER}),
    ("false", "no-first-pass", b"incomplete case=passed reason=status", 65, {"REHEARSAL_VOICE_PASSWORD": MARKER}),
    ("false", "no-second-failure", b"incomplete case=failed reason=status", 0, {}),
    ("false", "no-second-receipt", b"incomplete case=failed reason=receipt", None, {}),
    ("false", "poison-public", b"marker_found", None, {}),
    ("false", "poison-reporter", b"incomplete case=passed reason=io", None, {}),
])
def test_preflight_shell_publishes_only_checked_text(tmp_path, credential_run, fault, diagnostic, exit_code, inherited):
    private = tmp_path / "private"
    private.mkdir()
    (private / "report.py").write_bytes(SCRIPT.read_bytes())
    xcode = tmp_path / "xcodebuild"
    xcode.write_text('''#!/bin/bash
set -eu
[[ -z "${GITHUB_OUTPUT+x}${GITHUB_ENV+x}${GITHUB_STEP_SUMMARY+x}${GITHUB_PATH+x}${GITHUB_STATE+x}" ]] || exit 2
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PREFLIGHT_MARKER" > "$PRIVATE_DIR/stub-private"
printf 'Type %s into SecureTextField\\n' "$TEST_RUNNER_REHEARSAL_PREFLIGHT_MARKER"
printf 'Diagnostic %s\\n' "$TEST_RUNNER_REHEARSAL_PREFLIGHT_MARKER" >&2
/bin/mkdir "$PRIVATE_DIR/Preflight.xcresult"
if [ "$FAULT" = stderr-only ]; then
  printf '[rehearsal] synthetic_input=received\\n' >&2
  exit 0
fi
printf '[rehearsal] synthetic_input=received\\n'
if [ "$TEST_RUNNER_REHEARSAL_PREFLIGHT_EXPECT_FAILURE" = 1 ]; then
  if [ "$FAULT" = no-second-failure ]; then exit 0; fi
  if [ "$FAULT" != no-second-receipt ]; then
    printf '[rehearsal] synthetic_case=expected_failure\\n'
  fi
  exit 1
fi
if [ "$FAULT" = no-first-pass ]; then exit 65; fi
''')
    xcode.chmod(0o700)
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    block = next(step["run"] for step in steps if step.get("id") == "password-preflight")
    block = block.replace("/usr/bin/python3", shlex.quote(sys.executable)).replace("/usr/bin/xcodebuild", shlex.quote(str(xcode)))
    if fault == "poison-public":
        # Deliberately mutate only the would-be public output at the scan boundary.
        assert '"$public" |' in block
        block = block.replace('"$public" |', '"$marker" |')
    elif fault == "poison-reporter":
        # Simulate unexpected bytes on the reporter control channel. They must
        # not escape into a workflow command or an extra public row.
        (private / "report.py").write_text(
            "import sys\nif sys.argv[1] == 'preflight':\n"
            "    print('receipt\\n::warning::private')\n    raise SystemExit(1)\n"
            "if sys.argv[1] == 'synthetic-password':\n"
            f"    print({MARKER!r})\n"
        )
    result = subprocess.run(["/bin/bash", "-c", block], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "SIMULATOR_ID": "synthetic-simulator",
        "CREDENTIAL_RUN": credential_run, "FAULT": fault, **inherited,
        **{key: str(tmp_path / key) for key in COMMAND_FILES},
    })
    marker = (private / "stub-private").read_bytes().strip()
    assert marker not in result.stdout and result.stderr == b""
    assert not any((tmp_path / key).exists() for key in COMMAND_FILES)
    assert not (private / "Preflight.xcresult").exists() and not (private / "preflight.log").exists()
    if diagnostic:
        assert result.returncode == 1
        *tail, verdict = result.stdout.splitlines()
        expected = b"[rehearsal] password_preflight=" + diagnostic
        if exit_code is None:
            assert verdict == expected
        else:
            assert re.fullmatch(re.escape(expected + f" xcode_exit={exit_code} elapsed_s=".encode()) + rb"[0-9]+", verdict)
        if exit_code is not None and credential_run == "false" and not inherited:
            assert tail == [b"[rehearsal-xcode] Type <synthetic> into SecureTextField",
                            b"[rehearsal-xcode] [rehearsal] synthetic_input=received"]
        else:
            assert tail == []
    else:
        prefix = b"[rehearsal] synthetic_positive_control=detected\n" if credential_run == "false" else b""
        assert (result.returncode, result.stdout) == (0, prefix + b"[rehearsal] password_preflight=clean\n")


def test_synthetic_tail_limits_and_neutralizes_every_marker_spelling(tmp_path):
    marker = 'Aa9!/"\\?>' + 'a' * 31
    spellings = rehearsal.transformed_passwords(marker)
    rows = [b"drop-this-row", *([b"fill"] * (147 - len(spellings))), b" ".join(spellings[:2]),
            *[b"x" * 279 + value for value in spellings],
            b"diagnostic \t\r\x1b\xff::::stop-commands::x pre###[warning]y", b"last"]
    (tmp_path / "preflight.log").write_bytes(b"\n".join(rows) + b"\n")
    public = rehearsal.synthetic_status_tail(tmp_path, marker)
    lines = public.splitlines()
    assert len(lines) == 150
    assert b"drop-this-row" not in public and lines[-1] == b"[rehearsal-xcode] last"
    assert all(line.startswith(b"[rehearsal-xcode] ") and re.fullmatch(rb"[ -~]{1,300}", line) for line in lines)
    assert all(value not in public for value in spellings)
    assert all(b"<sy" in line and len(line) == 300 for line in lines[-2-len(spellings):-2])
    assert b"[rehearsal-xcode] <synthetic> <synthetic>" in lines
    assert b"::" not in public and b"##[" not in public
    assert rehearsal.output_scan(public, marker) == "false"


@pytest.mark.parametrize("mode", ("true", "", "unexpected"))
def test_synthetic_tail_cli_refuses_other_modes_without_opening_log(tmp_path, mode):
    # A FIFO will block if even opened for reading.
    os.mkfifo(tmp_path / "preflight.log")
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "synthetic-status-tail", str(tmp_path)],
                            env={"CREDENTIAL_RUN": mode, "REHEARSAL_SYNTHETIC_PASSWORD": MARKER},
                            capture_output=True, check=False, timeout=4)
    assert (result.returncode, result.stdout, result.stderr) == (1, b"", b"")


@pytest.mark.parametrize(("faults", "cleanup", "reason"), [
    ({}, "ok", ""),
    ({"XCODE_STATUS": "9"}, "ok", ""),
    ({"FAIL_SIM": "terminate"}, "simulator_terminate", ""),
    ({"FAIL_SIM": "uninstall"}, "simulator_uninstall", ""),
    ({"FAIL_SIM": "shutdown"}, "simulator_shutdown", ""),
    ({"SIM_ALREADY_DONE": "terminate"}, "ok", ""),
    ({"SIM_ALREADY_DONE": "other_esrch"}, "simulator_terminate", ""),
    ({"SIM_ALREADY_DONE": "shutdown"}, "ok", ""),
    ({"SIM_ALREADY_DONE": "other_state"}, "simulator_shutdown", ""),
    ({"FAIL_SIM": "erase"}, "simulator_erase", ""),
    ({"ERASE_TIMEOUT": "1"}, "simulator_erase", ""),
    ({"BAD_ENV": "1"}, "github_env", ""),
    ({"REWRITE_ON_FIRST_SWEEP": "1"}, "evidence_remains", ""),
    ({"REMOVE_FAIL": "1", "FAIL_SIM": "erase"}, "simulator_erase,evidence_remove,evidence_remains", ""),
    ({"WRITE_AT_ERASE": "1"}, "ok", ""),
    ({"TEST_RUNNER_REHEARSAL_PASSWORD": "42", "FAIL_SIM": "erase"}, "simulator_erase", "password_found"),
    ({"TEST_RUNNER_REHEARSAL_PASSWORD": ""}, "ok", "other"),
    ({"RAW_UNREADABLE": "1"}, "ok", "raw_log_unreadable"),
    ({"SCAN_VERDICT": "unknown raw_log_missing"}, "ok", "raw_log_missing"),
    ({"SCAN_VERDICT": "unknown raw_log_missing\n::warning::private"}, "ok", "scanner_crashed"),
    ({"AFTER_SCAN_STATUS": "9"}, "ok", "scanner_crashed"),
    ({"PAUSE_AT": "scan"}, "ok", "scanner_timeout"),
    ({"PAUSE_AT": "xcodebuild", "STOP_UNCONFIRMED": "1"}, "child_not_stopped", "child_not_stopped"),
    ({"STAGED_AT_ERASE": "change"}, "ok", "report_unverified"),
    ({"STAGED_AT_ERASE": "nul"}, "ok", "report_unverified"),
    ({"STAGED_AT_ERASE": "missing"}, "ok", "report_unverified"),
])
def test_credential_step_only_publishes_verified_bytes_after_cleanup(credential_step, faults, cleanup, reason):
    env, sign_in, _ = credential_step
    env.update(faults)
    if faults.get("BAD_ENV"):
        Path(env["GITHUB_ENV"]).mkdir()  # A file write fails without relying on uid or chmod.
    if faults.get("ERASE_TIMEOUT"):
        # Shorten only the injected hung erase, not the healthy cleanup calls.
        assert 'if ! wait_for_exit "$pid" 30;' in sign_in
        sign_in = sign_in.replace(
            'if ! wait_for_exit "$pid" 30;',
            'local budget=30; if [[ "$1" == erase ]]; then budget=2; fi\n    if ! wait_for_exit "$pid" "$budget";',
        )
    if faults.get("PAUSE_AT") == "scan":
        sign_in = sign_in.replace('wait_for_exit "$child" 30', 'wait_for_exit "$child" 1')
    if faults.get("STOP_UNCONFIRMED"):
        sign_in = sign_in.replace('wait_for_exit "$child" 720', 'wait_for_exit "$child" 1')
        # Reap the isolated stub, but simulate failure to confirm its exit.
        sign_in = sign_in.replace('wait "$pid" || true  # Reap', 'wait "$pid" || true\n  return 1  # Reap')
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert run.stderr == b""
    _assert_screens_handoff(env, None if reason else "none unknown")
    calls = Path(env["SIM_CALLS"]).read_text().splitlines()
    assert calls[-4:] == ["terminate", "uninstall", "shutdown", "erase"]
    assert run.returncode == int(bool(reason or cleanup != "ok" or env["XCODE_STATUS"] != "0"))
    if reason:
        scan = "true" if reason == "password_found" else "false" if reason == "report_unverified" else "unknown"
        assert run.stdout == f"[rehearsal] password_in_public_output={scan} reason={reason}\n[rehearsal] cleanup={cleanup}\n".encode() + UNVERIFIED_VERDICT
    else:
        frame = Path(env["SCANNED"]).read_bytes()
        expected = _staged_report(frame, cleanup)[1]
        assert run.stdout == _published_report(frame, cleanup)
        assert VOICE_PASS in expected and all(row in expected for row in CANDIDATES)
    assert MARKER.encode() not in run.stdout and b"private tail" not in run.stdout
    private = Path(env["PRIVATE_DIR"])
    if env["REMOVE_FAIL"] == "1":
        assert (private / "Rehearsal.xcresult/private").read_text() == MARKER + "\n"
    else:
        expected_files = {"report.py", "xctest-state"} if calls[0] == "list" else {"report.py"}
        assert {p.name for p in private.iterdir()} == expected_files


def test_credential_step_publishes_nonzero_main_ax_count_verbatim(credential_step):
    env, sign_in, _ = credential_step
    rows = CANDIDATES.copy()
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(b"ax_issues=0", b"ax_issues=99").replace(
        b"landing=workbench", b"landing=workbench_member"
    )
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows))
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert (run.returncode, run.stderr) == (0, b"")
    assert run.stdout == _published_report(frame)
    assert report.splitlines(keepends=True)[1:-1] == [VOICE_PASS, DEFAULT_DEVICE_ROW, *rows]
    assert MARKER.encode() not in run.stdout
    _assert_screens_handoff(env, "none unknown")


def _continued_rows():
    row = ("[rehearsal] step=open_instance result=passed_with_issue ms=42 detail=test_issue"
           + INSTANCE_ISSUE.replace(TAP_RETURNED, TAP_LEFT_LIST) + " landing=workbench_member observation=valid\n").encode()
    return [*CANDIDATES[:OPEN_INSTANCE], row, *(tail[:-1] + b" issues_before=1\n" for tail in CANDIDATES[OPEN_INSTANCE + 1:])]


@pytest.mark.parametrize(("old", "new"), [
    (b"phase=landing_probe", b"phase=tap"), (b"page_classify", b"wrapper"),
    (b"page_classify", b"consent_recheck"), (b"not_shown", b"not_passed"),
    (b"workbench_member", b"unread"), (b"workbench_member", b"consent_page"),
    (b"workbench_member", b"sign_in_page"), (b"workbench_member", b"other"),
    (b"observation=valid", b"observation=ax_issue"), (b" landing=", b" landing_reads=3 landing="),
    (b"issue_line=1500", b"issue_line=0"), (b"issue_line=1500", b"issue_line=100000"),
    (b"issue_line=1500", b"issue_line=01500"), (b"issue_raw_type=7", b"issue_raw_type=16"),
    (b"issue_raw_type=7", b"issue_raw_type=-1"), (b"issue_raw_type=7", b"issue_raw_type=07"),
    (b" issue_raw_value=7", b""), (b"issue_raw_value=7", b"issue_raw_value=07"),
    (b"issue_raw_value=7", b"issue_raw_value=-1"), (b"issue_raw_value=7", b"issue_raw_value=10000"),
    (b"issue_raw_value=7", b"issue_raw_value=8"), (b"issue_raw_value=7", b"issue_raw_value=none"),
    (b" issue_severity=unknown", b""), (b" issue_is_failure=unknown", b""),
    (b"issue_severity=unknown", b"issue_severity=10"), (b"issue_is_failure=unknown", b"issue_is_failure=1"),
    (b"issue_in_test_file=true", b"issue_in_test_file=ReviewRehearsalUITests.swift"),
])
def test_invalid_continuation_cannot_publish(tmp_path, old, new):
    rows = _continued_rows()
    assert old in rows[OPEN_INSTANCE]
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(old, new)
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1 and lines[OPEN_INSTANCE].endswith("detail=missing_evidence")
    assert not any("issues_before=" in line for line in lines)


@pytest.mark.parametrize("value", (b"", b" issues_before=0", b" issues_before=01", b" issues_before=2", b" issues_before=100"))
def test_continued_action_requires_first_issue_count(tmp_path, value):
    rows = _continued_rows()
    index = OPEN_INSTANCE + 1
    assert b" issues_before=1" in rows[index]
    rows[index] = rows[index].replace(b" issues_before=1", value)
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1 and lines[index].endswith("detail=missing_evidence")
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_instance"


def test_new_strict_issue_before_next_step_prevents_action(tmp_path):
    rows = _continued_rows()
    index = OPEN_INSTANCE + 1
    failure = (b"[rehearsal] step=open_conversation result=failed ms=0 detail=test_issue"
               b" issue_type=unknown_type issue_class=unrecognized issue_raw_type=other issue_raw_value=16 issue_severity=unknown issue_is_failure=unknown"
               + FIRST_OPEN_ISSUE.encode() + b" issues_before=2\n")
    next_step = STEPS[index + 1]
    skip = _step_row(next_step, "skipped", "after_failure", " issues_before=2", ms=0)
    rows[index:index + 2] = [failure, skip]
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1 and lines[index:index + 2] == [failure.decode().rstrip(), skip.decode().rstrip()]
    assert lines[index + 2].endswith("detail=missing_evidence")
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_instance"


def _raw_102_continued_rows():
    rows = _continued_rows()
    rows[OPEN_INSTANCE] = (rows[OPEN_INSTANCE]
                           .replace(b"issue_raw_type=7 issue_raw_value=7", b"issue_raw_type=other issue_raw_value=102")
                           .replace(b"landing=workbench_member", b"landing=workbench")
                           .replace(b"ax_issues=2", b"ax_issues=0"))
    return rows


@pytest.mark.parametrize(("erase_fails", "password", "verdict"), [
    (False, MARKER, b"counts limit=issue_102_landing_probe"),
    (True, MARKER, b"fails reason=cleanup"),
    (False, "verdict=counts limit=issue_102_landing_probe", b"fails reason=publication_unverified"),
    (False, "verdict=fails reason=cleanup", b"fails reason=publication_unverified"),
    (False, "cleanup=ok\n[rehearsal] verdict=counts", b"fails reason=publication_unverified"),
    (False, "cleanup=simulator_erase\n[rehearsal] verdict=fails reason=cleanup", b"fails reason=publication_unverified"),
])
def test_submission_verdict_is_scanned_and_selected_without_changing_overall(credential_step, erase_fails, password, verdict):
    env, sign_in, _ = credential_step
    Path(env["UI_ROWS"]).write_bytes(b"".join(_raw_102_continued_rows()) + b"[rehearsal-completion] strict_issues=1\n")
    env.update(XCODE_STATUS="65", TEST_RUNNER_REHEARSAL_PASSWORD=password)
    if erase_fails:
        env["FAIL_SIM"] = "erase"
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    assert [line for line in run.stdout.splitlines() if line.startswith(b"[rehearsal] verdict=")] == [b"[rehearsal] verdict=" + verdict]
    if password == MARKER:
        frame = Path(env["SCANNED"]).read_bytes()
        assert run.stdout == _published_report(frame, "simulator_erase" if erase_fails else "ok")
        assert run.stdout.endswith(b"[rehearsal] overall=failed failed_step=open_instance\n")
    else:
        assert not Path(env["SCANNED"]).exists()
        assert b"password_in_public_output=true reason=password_found\n" in run.stdout
        assert b"overall=" not in run.stdout


@pytest.mark.parametrize(("landing", "consent", "source"), [
    (b"workbench_member", b"false consent_outcome=not_shown", ISSUE_SOURCE.encode()),
    (b"workbench", b"true consent_outcome=passed",
     b" issue_line=absent issue_in_test_file=false issue_raw_type=15 issue_raw_value=15 issue_severity=unknown issue_is_failure=unknown issue_callsite=nav_query" + FIRST_OPEN_ISSUE.encode()),
])
@pytest.mark.parametrize("xcode_status", ("0", "65"))
def test_credential_continuation_publishes_scanned_rows_but_stays_red(credential_step, xcode_status, landing, consent, source):
    env, sign_in, _ = credential_step
    env["XCODE_STATUS"] = xcode_status
    rows = _continued_rows()
    rows[OPEN_INSTANCE] = (rows[OPEN_INSTANCE].replace(b"workbench_member", landing)
                           .replace(b"false consent_outcome=not_shown", consent).replace(ISSUE_SOURCE.encode(), source))
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows))
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert (run.returncode, run.stderr) == (1, b"")
    assert run.stdout == _published_report(frame)
    assert report.splitlines(keepends=True)[1:] == [VOICE_PASS, DEFAULT_DEVICE_ROW, *rows, b"[rehearsal] overall=failed failed_step=open_instance\n"]


@pytest.mark.parametrize("continued", (False, True))
def test_credential_publishes_closed_conversation_failure_and_keeps_run_red(credential_step, continued):
    env, sign_in, _ = credential_step
    rows = (_continued_rows() if continued else CANDIDATES.copy())[:OPEN_CONVERSATION]
    diagnostics = CONVERSATION_DIAGNOSTICS.replace(b"landing_by=composer", b"landing_by=tabbar") if continued else CONVERSATION_DIAGNOSTICS
    count = b" issues_before=1" if continued else b""
    rows += [CONVERSATION_ROW + diagnostics + count + b"\n"]
    rows += [_step_row(step, "skipped", "after_failure", count.decode(), ms=0)
             for step in STEPS[OPEN_CONVERSATION + 1:]]
    Path(env["UI_ROWS"]).write_bytes(b"".join(rows))
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert (run.returncode, run.stderr) == (1, b"")
    assert run.stdout == _published_report(frame)
    failed_step = b"open_instance" if continued else b"open_conversation"
    assert report.splitlines(keepends=True)[1:] == [VOICE_PASS, DEFAULT_DEVICE_ROW, *rows, b"[rehearsal] overall=failed failed_step=" + failed_step + b"\n"]


@pytest.mark.parametrize(("old", "new"), [
    (b" entry=plus_sheet", b""), (b"entry=plus_sheet", b"entry=unknown"), (b"entry=plus_sheet", b"entry=home_composer"),
    (b" nav_containers=0", b""), (b"nav_containers=0", b"nav_containers=10"),
    (b"inbox_items=1", b"inbox_items=01"), (b"workbench_links=1", b"workbench_links=-1"),
    (b"new_in_bar=2", b"new_in_bar=100"), (b"new_total=2", b"new_total=private@example.invalid"),
    (b"lookup_path=none", b"lookup_path=band"), (b"lookup_path=none", b"lookup_path=geometry"),
    (b"center_tapped=false", b"center_tapped=true"),
    (b"sheet_title_seen=false", b"sheet_title_seen=New session"), (b"sheet_error_seen=false", b"sheet_error_seen=unknown"),
    (b"no_project_seen=false", b"no_project_seen=0"), (b"last_unmet=ambiguous", b"last_unmet=private"),
    (b"plus_tap_returned=unknown", b"plus_tap_returned=true"), (b"sheet_ready=unknown", b"sheet_ready=false"),
    (b"back_tapped_first=false", b"back_tapped_first=unknown"), (b"landing_by=composer", b"landing_by=workbench"),
    (b"landing_by=composer", b"landing_by=tabbar"), (b"lookup_path=none", b"lookup_path=row_geometry"),
    (b"last_unmet=ambiguous", b"last_unmet=sheet_title"), (b"sheet_title_seen=false", b"sheet_title_seen=true"),
    (b"last_unmet=ambiguous", b"last_unmet=no_project"),
    (b" window_w=unknown", b""), (b"window_h=unknown", b"window_h=1000"),
    (b"window_w=unknown", b"window_w=440"), (b"web_h=868", b"web_h=unknown"),
    (b"window_count=unknown", b"window_count=0"), (b"window_valid_count=unknown", b"window_valid_count=10"),
    (b"inbox_frame=10,89,79,48", b"inbox_frame=10,89,79"),
    (b"new1_frame=48,89,48,48", b"new1_frame=048,89,48,48"),
    (b"new2_frame=52,89,48,48", b"new2_frame=52,89,48,1000"),
    (b"new2_frame=52,89,48,48", b"new2_frame=private@example.invalid"),
    (b"last_unmet=ambiguous", b"last_unmet=invalid_window"),
    (b"result=failed", b"result=passed"), (b"detail=new_conversation_unavailable", b"detail=test_issue"),
    (b"step=open_conversation", b"step=send_message"), (CONVERSATION_DIAGNOSTICS, b""),
])
def test_conversation_diagnostics_are_atomic_scoped_and_closed(tmp_path, old, new):
    row = CONVERSATION_ROW + CONVERSATION_DIAGNOSTICS + b"\n"
    assert old in row
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_CONVERSATION]) + row.replace(old, new))
    assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")
    assert not any("nav_containers=" in line for line in lines)


@pytest.mark.parametrize("password", ("web_w=440 web_h=868", "48,89,48,48", "window_valid_count=unknown"))
def test_password_scan_covers_conversation_geometry(tmp_path, password):
    row = CONVERSATION_ROW + CONVERSATION_DIAGNOSTICS + b"\n"
    assert password.encode() in row
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES[:OPEN_CONVERSATION]) + row)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    scan = _scan_report(tmp_path, sys.executable, status="failed", password=password)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"true\n", b"")
    assert not (tmp_path / "public-report.log").exists()


@pytest.mark.parametrize("windows,valid", [(0, 0), (3, 0), (3, 2)])
def test_conversation_invalid_window_retains_sampled_counts(tmp_path, windows, valid):
    diagnostics = (
        b" entry=plus_sheet nav_containers=0 inbox_items=1 workbench_links=0 new_in_bar=unknown new_total=2 lookup_path=none"
        b" center_tapped=false sheet_title_seen=false sheet_error_seen=false no_project_seen=false"
        b" last_unmet=invalid_window plus_tap_returned=unknown sheet_ready=unknown back_tapped_first=false landing_by=composer"
        + f" window_count={windows} window_valid_count={valid}".encode()
        + b" window_w=unknown window_h=unknown web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown"
        b" new1_frame=unknown new2_frame=unknown"
    )
    row = CONVERSATION_ROW + diagnostics
    prefix = b"".join(CANDIDATES[:OPEN_CONVERSATION])
    rc, lines = _run_report(tmp_path, prefix + row + b"\n")
    assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row
    for old, replacement in (
        (f"window_valid_count={valid}".encode(), f"window_valid_count={windows + 1}".encode()),
        (b"inbox_frame=unknown", b"inbox_frame=10,90,48,48"),
        (b"web_w=unknown web_h=unknown", b"web_w=440 web_h=956"),
    ):
        bad = row.replace(old, replacement)
        assert bad != row
        rc, lines = _run_report(tmp_path, prefix + bad + b"\n")
        assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")


def test_conversation_window_reference_can_use_one_valid_window(tmp_path):
    diagnostics = (
        CONVERSATION_DIAGNOSTICS.replace(b"window_count=unknown window_valid_count=unknown", b"window_count=3 window_valid_count=1")
        .replace(b"window_w=unknown window_h=unknown web_w=440 web_h=868", b"window_w=440 window_h=956 web_w=unknown web_h=unknown")
        .replace(b"last_unmet=ambiguous", b"last_unmet=web_frame_invalid")
    )
    row = CONVERSATION_ROW + diagnostics
    prefix = b"".join(CANDIDATES[:OPEN_CONVERSATION])
    rc, lines = _run_report(tmp_path, prefix + row + b"\n")
    assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row


def test_conversation_name_lookup_reports_only_sampled_fields(tmp_path):
    diagnostics = (
        b" entry=plus_sheet nav_containers=unknown inbox_items=unknown workbench_links=unknown new_in_bar=1 new_total=unknown lookup_path=name"
        b" center_tapped=true sheet_title_seen=false sheet_error_seen=false no_project_seen=false"
        b" last_unmet=sheet_title plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=composer"
        b" window_count=unknown window_valid_count=unknown window_w=unknown window_h=unknown"
        b" web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown"
        b" new1_frame=unknown new2_frame=unknown"
    )
    row = CONVERSATION_ROW + diagnostics
    prefix = b"".join(CANDIDATES[:OPEN_CONVERSATION])
    rc, lines = _run_report(tmp_path, prefix + row + b"\n")
    assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row
    for old, replacement in (
        (b"name center_tapped=true", b"name center_tapped=false"),
        (b"new_in_bar=1", b"new_in_bar=2"),
        (b"new_total=unknown", b"new_total=1"),
        (b"window_w=unknown window_h=unknown", b"window_w=440 window_h=956"),
        (b"web_w=unknown web_h=unknown", b"web_w=440 web_h=956"),
    ):
        bad = row.replace(old, replacement)
        assert bad != row
        rc, lines = _run_report(tmp_path, prefix + bad + b"\n")
        assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")


@pytest.mark.parametrize("in_bar", [b"unknown", b"0", b"2"])
def test_conversation_coordinate_tap_reports_failure_without_claiming_a_button(tmp_path, in_bar):
    diagnostics = (
        CONVERSATION_DIAGNOSTICS.replace(b"lookup_path=none", b"lookup_path=coordinate")
        .replace(b"center_tapped=false", b"center_tapped=true")
        .replace(b"last_unmet=ambiguous", b"last_unmet=sheet_not_opened")
        .replace(b"plus_tap_returned=unknown", b"plus_tap_returned=true")
        .replace(b"sheet_ready=unknown", b"sheet_ready=false")
        .replace(b"new_in_bar=2", b"new_in_bar=" + in_bar)
    )
    row = CONVERSATION_ROW + diagnostics
    prefix = b"".join(CANDIDATES[:OPEN_CONVERSATION])
    rc, lines = _run_report(tmp_path, prefix + row + b"\n")
    assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_conversation"
    for old, replacement in (
        (b"center_tapped=true", b"center_tapped=false"),
        (b"lookup_path=coordinate", b"lookup_path=row_geometry"),
        (b"sheet_title_seen=false", b"sheet_title_seen=true"),
        (b"plus_tap_returned=true", b"plus_tap_returned=false"),
    ):
        bad = row.replace(old, replacement)
        assert bad != row
        rc, lines = _run_report(tmp_path, prefix + bad + b"\n")
        assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")


def test_conversation_diagnostics_capture_selection_and_sheet_failures(tmp_path):
    prefix = b"".join(CANDIDATES[:OPEN_CONVERSATION])
    # A missing/ambiguous control is distinct from a real tap followed by an unready sheet.
    for path, stage, center, returned, ready in (
        (b"none", b"not_hittable", b"false", b"unknown", b"unknown"),
        (b"row_geometry", b"sheet_title", b"true", b"true", b"false"),
        (b"semantic_nav", b"composer_not_ready", b"true", b"true", b"false"),
    ):
        values = CONVERSATION_DIAGNOSTICS.replace(b"lookup_path=none", b"lookup_path=" + path)
        values = values.replace(b"last_unmet=ambiguous", b"last_unmet=" + stage)
        values = values.replace(b"new_in_bar=2", b"new_in_bar=" + (b"1" if center == b"true" else b"0"))
        values = values.replace(b"center_tapped=false", b"center_tapped=" + center)
        values = values.replace(b"plus_tap_returned=unknown", b"plus_tap_returned=" + returned)
        values = values.replace(b"sheet_ready=unknown", b"sheet_ready=" + ready)
        if stage == b"composer_not_ready":
            values = values.replace(b"sheet_title_seen=false", b"sheet_title_seen=true")
        row = CONVERSATION_ROW + values
        rc, lines = _run_report(tmp_path, prefix + row + b"\n")
        assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row
        assert lines[-1] == "[rehearsal] overall=failed failed_step=open_conversation"


@pytest.mark.parametrize("entry", ("home_composer", "plus_sheet"))
@pytest.mark.parametrize("raw_102", (False, True))
def test_open_conversation_entry_counts_both_home_composer_and_fallback(tmp_path, entry, raw_102):
    rows = (_raw_102_continued_rows() if raw_102 else CANDIDATES.copy())
    rows[OPEN_CONVERSATION] = rows[OPEN_CONVERSATION].replace(b"entry=home_composer", f"entry={entry}".encode())
    receipt = b"[rehearsal-completion] strict_issues=1\n" if raw_102 else b"[rehearsal-completion] strict_issues=0\n"
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows) + receipt)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    verdict, body = _staged_report(rehearsal.render_report(
        tmp_path, "success", "failed" if raw_102 else "passed", "exited", submission=True,
    ))
    expected_limit = b"issue_102_landing_probe" if raw_102 else b"none"
    assert verdict == b"[rehearsal] verdict=counts limit=" + expected_limit + b"\n"
    assert f"step=open_conversation result=passed ms=42 detail=ok entry={entry}".encode() in body


@pytest.mark.parametrize("replacement", (b"", b" entry=unknown", b" entry=bot_home", b" entry=private@example.invalid"))
def test_open_conversation_passed_requires_closed_entry(tmp_path, replacement):
    rows = CANDIDATES.copy()
    rows[OPEN_CONVERSATION] = rows[OPEN_CONVERSATION].replace(b" entry=home_composer", replacement)
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[OPEN_CONVERSATION] == "[rehearsal] step=open_conversation result=failed ms=0 detail=missing_evidence"
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_conversation"


def test_open_conversation_entry_rejected_on_non_domain_outcomes_and_other_steps(tmp_path):
    # Skipped or strict-issue open_conversation must never emit entry=
    skipped = CANDIDATES[:OPEN_INSTANCE] + [
        _step_row("open_instance", "failed", "not_hittable", NO_ISSUE.replace(TAP_RETURNED, " row_tap_returned=false post_tap_nav=unknown")),
        b"[rehearsal] step=open_conversation result=skipped ms=0 detail=after_failure entry=home_composer\n",
    ]
    rc, lines = _run_report(tmp_path, b"".join(skipped), "failed")
    assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")

    test_issue = CANDIDATES[:OPEN_CONVERSATION] + [
        b"[rehearsal] step=open_conversation result=failed ms=42 detail=test_issue"
        b" issue_type=system issue_class=snapshot_timeout issue_raw_type=2 issue_raw_value=2"
        b" issue_severity=unknown issue_is_failure=unknown issue_first_step=open_conversation"
        b" issue_first_phase=step_body entry=home_composer\n",
    ]
    rc, lines = _run_report(tmp_path, b"".join(test_issue), "failed")
    assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")

    # Other steps must never emit entry=
    other = CANDIDATES.copy()
    other[0] = other[0].rstrip(b"\n") + b" entry=home_composer\n"
    rc, lines = _run_report(tmp_path, b"".join(other))
    assert rc == 1 and lines[0].endswith("detail=missing_evidence")


@pytest.mark.parametrize(("gate", "no_project", "sheet_error"), [
    (b"no_project", b"true", b"false"),
    (b"sheet_error", b"false", b"true"),
    (b"ambiguous", b"false", b"false"),
    (b"composer_not_ready", b"false", b"false"),
    (b"send_not_disabled", b"false", b"false"),
    (b"none", b"false", b"false"),
])
def test_home_composer_failure_diagnostics_accept_closed_unmet_gates(tmp_path, gate, no_project, sheet_error):
    diag = (
        HOME_CONVERSATION_DIAGNOSTICS
        .replace(b"last_unmet=composer_not_ready", b"last_unmet=" + gate)
        .replace(b"no_project_seen=false", b"no_project_seen=" + no_project)
        .replace(b"sheet_error_seen=false", b"sheet_error_seen=" + sheet_error)
    )
    row = CONVERSATION_ROW + diag
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_CONVERSATION]) + row + b"\n", "failed")
    assert rc == 1 and lines[OPEN_CONVERSATION].encode() == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_conversation"


@pytest.mark.parametrize(("old", "new"), [
    (b"lookup_path=none", b"lookup_path=name"),
    (b"center_tapped=false", b"center_tapped=true"),
    (b"sheet_title_seen=false", b"sheet_title_seen=true"),
    (b"plus_tap_returned=unknown", b"plus_tap_returned=true"),
    (b"sheet_ready=unknown", b"sheet_ready=false"),
    (b"nav_containers=unknown", b"nav_containers=0"),
    (b"inbox_items=unknown", b"inbox_items=1"),
    (b"web_w=unknown web_h=unknown", b"web_w=440 web_h=956"),
    (b"last_unmet=composer_not_ready", b"last_unmet=sheet_title"),
    (b"last_unmet=composer_not_ready", b"last_unmet=invalid_window"),
    (b"last_unmet=composer_not_ready", b"last_unmet=no_project"),
    (b"last_unmet=composer_not_ready", b"last_unmet=sheet_error"),
    (b"no_project_seen=false", b"no_project_seen=true"),
    (b"sheet_error_seen=false", b"sheet_error_seen=true"),
])
def test_home_composer_failure_diagnostics_reject_inconsistent_fields(tmp_path, old, new):
    assert old in HOME_CONVERSATION_DIAGNOSTICS
    row = CONVERSATION_ROW + HOME_CONVERSATION_DIAGNOSTICS.replace(old, new, 1) + b"\n"
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_CONVERSATION]) + row, "failed")
    assert rc == 1 and lines[OPEN_CONVERSATION].endswith("detail=missing_evidence")


@pytest.mark.parametrize("password", ("entry=home_composer", "entry=plus_sheet"))
def test_password_scan_covers_conversation_entry(tmp_path, password):
    rows = CANDIDATES.copy()
    rows[OPEN_CONVERSATION] = rows[OPEN_CONVERSATION].replace(b"entry=home_composer", password.encode())
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows) + b"[rehearsal-completion] strict_issues=0\n")
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    scan = _scan_report(tmp_path, sys.executable, status="passed", password=password)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"true\n", b"")
    assert not (tmp_path / "public-report.log").exists()


@pytest.mark.parametrize(("entry", "status", "expected"), [
    ("home_composer", "passed", b"counts limit=none"),
    ("plus_sheet", "passed", b"counts limit=none"),
    (None, "passed", b"fails reason=reviewer_step_unproven"),
    ("unknown", "passed", b"fails reason=reviewer_step_unproven"),
    ("unknown", None, b"fails reason=reviewer_step_unproven"),
    (None, None, b"counts limit=none"),
])
def test_submission_verdict_enforces_entry_on_live_runs_and_preserves_historical(entry, status, expected):
    steps = {step: ("passed", {}) for step in STEPS}
    if entry is not None:
        steps["open_conversation"] = ("passed", {"entry": entry})
    if status is not None:
        steps["send_message"] = ("passed", {"send_by": "hittable"})
    extra = {"status": status, "xcode_wait": "exited", "final_strict_issues": "0"} if status is not None else {}
    assert _submission_line(steps, **extra) == b"[rehearsal] verdict=" + expected + b"\n"


@pytest.mark.parametrize(("send_by", "status", "expected"), [
    ("hittable", "passed", b"counts limit=none"),
    ("coordinate", "passed", b"counts limit=send_by_coordinate"),
    (None, "passed", b"fails reason=reviewer_step_unproven"),
    ("unknown", "passed", b"fails reason=reviewer_step_unproven"),
    ("unknown", None, b"fails reason=reviewer_step_unproven"),
    (None, None, b"counts limit=none"),
])
def test_submission_verdict_enforces_send_by_on_live_runs_and_preserves_historical(send_by, status, expected):
    steps = {step: ("passed", {}) for step in STEPS}
    if status is not None:
        steps["open_conversation"] = ("passed", {"entry": "home_composer"})
    if send_by is not None:
        steps["send_message"] = ("passed", {"send_by": send_by})
    extra = {"status": status, "xcode_wait": "exited", "final_strict_issues": "0"} if status is not None else {}
    assert _submission_line(steps, **extra) == b"[rehearsal] verdict=" + expected + b"\n"


@pytest.mark.parametrize(("markers", "expected"), [
    (b"", ("unknown", "unknown")),
    (rehearsal.LIFECYCLE_ENTERED + b"\n", ("true", "unknown")),
    (rehearsal.LIFECYCLE_ENTERED + b"\n" + rehearsal.LIFECYCLE_LAUNCH_RETURNED + b"\n", ("true", "true")),
    (rehearsal.LIFECYCLE_LAUNCH_RETURNED + b"\n" + rehearsal.LIFECYCLE_ENTERED + b"\n", ("true", "unknown")),
    ((rehearsal.LIFECYCLE_ENTERED + b"\n") * 2, ("unknown", "unknown")),
    (rehearsal.LIFECYCLE_ENTERED + b" private@example.invalid\n::warning::private\n", ("unknown", "unknown")),
    (rehearsal.LIFECYCLE_ENTERED + b"\n" + rehearsal.LIFECYCLE_LAUNCH_RETURNED, ("true", "unknown")),
])
@pytest.mark.parametrize(("bundle_result", "readable"), [(None, "unknown"), (0, "true"), (65, "unknown"), (-1, "unknown")])
def test_missing_ui_lifecycle_matrix(tmp_path, monkeypatch, markers, expected, bundle_result, readable):
    (tmp_path / "raw-rehearsal.log").write_bytes(markers)
    bundle = tmp_path / "Rehearsal.xcresult"
    if bundle_result is not None:
        bundle.mkdir()

    def query(args, *, stdin, stdout, stderr, timeout, env, check):
        assert bundle_result is not None
        assert args == ["/usr/bin/xcrun", "xcresulttool", "get", "test-results", "tests", "--path", str(bundle)]
        assert (stdin, stdout, stderr) == (subprocess.DEVNULL,) * 3 and timeout == 5 and not check
        assert set(env) <= {"PATH", "DEVELOPER_DIR"}
        if bundle_result == -1:
            raise subprocess.TimeoutExpired(args, timeout)
        return subprocess.CompletedProcess(args, bundle_result)

    monkeypatch.setattr(rehearsal.subprocess, "run", query)
    report = rehearsal.render_report(tmp_path, "success", "failed", "exited")
    entered, launched = expected
    row = (f"[rehearsal] xctest_lifecycle detail=missing_evidence test_entered={entered} "
           f"app_launch_returned={launched} xcresult_readable={readable} xcode_wait=exited\n").encode()
    assert report.count(row) == 1
    assert b"[rehearsal-lifecycle]" not in report and b"private" not in report
    assert b"lines_withheld=" not in report


def test_credential_rejection_counts_are_scanned_and_do_not_echo_private_records(credential_step):
    env, sign_in, _ = credential_step
    secret = MARKER.encode()
    wrong = CANDIDATES[OPEN_INSTANCE].replace(b"not_shown", b"not_passed")
    Path(env["UI_ROWS"]).write_bytes(b"".join([
        b"noise " + secret + b"\n" + b"x" * 4096 + b"[rehearsal] noise\n",
        *CANDIDATES[:OPEN_INSTANCE], wrong,
        b"[rehearsal]\t" + secret + b"\n",
        b"[rehearsal] " + b"x" * rehearsal.STEP_LINE_LIMIT + b"[rehearsal] " + secret + b"\n",
        b"[rehearsal] " + secret + b"\n", b"[rehearsal] truncated " + secret,
    ]))
    (Path(env["PRIVATE_DIR"]) / "voice.log").write_bytes(VOICE_PASS + secret + b"\n")
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert (run.returncode, run.stderr) == (1, b"")
    assert run.stdout == _published_report(frame)
    assert b"[rehearsal] lines_withheld=6\n" in report
    reasons = [row for row in report.splitlines() if b" withheld_reason=" in row]
    assert reasons == [
        *(f"[rehearsal] withheld_reason={reason} source=ui count=1".encode()
          for reason in ("alphabet", "consistency", "length", "prefix", "other")),
        b"[rehearsal] withheld_reason=prefix source=voice count=1",
    ]
    assert secret not in report and b"not_passed" not in report
    _assert_screens_handoff(env, "none unknown")


@pytest.mark.parametrize("wait", ("128", "exited\n::warning::private", "timeout", "exited=signal", "未知"))
def test_scanner_rejects_poison_or_inconsistent_wait(tmp_path, wait):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"")
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed", wait],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER}, capture_output=True, check=False)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"unknown other\n", b"")
    assert not (tmp_path / "public-report.log").exists()


@pytest.mark.parametrize("blocked", (False, True))
def test_credential_step_scans_lifecycle_only_for_missing_ui_records(credential_step, blocked):
    env, sign_in, _ = credential_step
    if blocked:
        env["TEST_RUNNER_REHEARSAL_PASSWORD"] = "app_launch_returned=true"
    rows = Path(env["UI_ROWS"])
    rows.write_bytes(rehearsal.LIFECYCLE_ENTERED + b"\n" + rehearsal.LIFECYCLE_LAUNCH_RETURNED + b"\n"
                     b"::warning::private-canary\n" + b"".join(CANDIDATES[1:]))
    env["XCODE_STATUS"] = "65"
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    if blocked:
        assert run.stdout == (b"[rehearsal] password_in_public_output=true reason=password_found\n"
                              b"[rehearsal] cleanup=ok\n" + UNVERIFIED_VERDICT)
        assert not Path(env["SCANNED"]).exists()
        return
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert run.stdout == _published_report(frame)
    assert (b"[rehearsal] xctest_lifecycle detail=missing_evidence test_entered=true "
            b"app_launch_returned=true xcresult_readable=unknown xcode_wait=exited\n") in report
    assert MARKER.encode() not in run.stdout and b"private-canary" not in run.stdout
    _assert_screens_handoff(env, "none unknown")


@pytest.mark.parametrize(("xcode_status", "expected_wait"), [("0", "exited"), ("65", "exited"),
                                                           ("143", "unknown"), ("signal", "unknown")])
def test_credential_wait_does_not_guess_signal_or_echo_shell_notice(credential_step, xcode_status, expected_wait):
    env, sign_in, _ = credential_step
    Path(env["UI_ROWS"]).write_bytes(b"")
    env["XCODE_STATUS"] = xcode_status
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert run.stdout == _published_report(frame)
    expected = ("[rehearsal] xctest_lifecycle detail=missing_evidence test_entered=unknown "
                f"app_launch_returned=unknown xcresult_readable=unknown xcode_wait={expected_wait}\n").encode()
    assert expected in report
    assert MARKER.encode() not in run.stdout
    assert Path(env["SIM_CALLS"]).read_text().splitlines()[:2] == ["list", "terminate"]
    status = "143" if xcode_status == "signal" else xcode_status
    assert (Path(env["PRIVATE_DIR"]) / "xctest-state").read_text() == f"true {status}\n"


@pytest.mark.parametrize(("status", "wait"), [("passed", "exited"), ("failed", "exited"), ("voice_gate", "unknown")])
def test_lifecycle_omitted_when_ui_complete_or_not_run(tmp_path, monkeypatch, status, wait):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES))
    (tmp_path / "Rehearsal.xcresult").mkdir()
    monkeypatch.setattr(rehearsal.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected bundle probe"))
    assert b"xctest_lifecycle" not in rehearsal.render_report(tmp_path, "success", status, wait)


@pytest.mark.parametrize("voice_fault", ("missing", "unreadable", "command_file"))
def test_credential_step_handles_voice_evidence_independently(credential_step, voice_fault):
    env, sign_in, _ = credential_step
    voice = Path(env["PRIVATE_DIR"]) / "voice.log"
    voice.unlink()
    if voice_fault == "unreadable":
        os.mkfifo(voice)
    if voice_fault == "command_file":
        voice.write_bytes(VOICE_PASS + b"[rehearsal] voice_delivery=github_output\n")
        env["VOICE_STATUS"] = "failure"
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (run.returncode, run.stderr) == (1, b"")
    frame = Path(env["SCANNED"]).read_bytes()
    report = _staged_report(frame)[1]
    assert run.stdout == _published_report(frame)
    if voice_fault == "command_file":
        assert VOICE_PASS in report and b"voice_delivery=github_output\n" in report
        assert b"ui_not_run=voice_gate\n" in report
        assert all(row not in report for row in CANDIDATES)
    else:
        detail = b"missing_evidence" if voice_fault == "missing" else b"unreadable_evidence"
        assert b"ms=0 detail=" + detail + b"\n" in report
        assert all(row in report for row in CANDIDATES)


@pytest.mark.parametrize(("signum", "phase", "rewrite"), [
    (sig, stage, False) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) for stage in ("xcodebuild", "scan")
] + [(signal.SIGTERM, "xcodebuild", True), (signal.SIGTERM, "cleanup", False)])
def test_credential_step_cleans_up_when_interrupted(credential_step, signum, phase, rewrite):
    env, sign_in, _ = credential_step
    env["PAUSE_AT"] = phase
    env["REWRITE_ON_TERM"] = str(int(rewrite))
    with subprocess.Popen(["/bin/bash", "-c", sign_in], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as shell:
        try:
            deadline = time.monotonic() + 4
            while not Path(env["READY"]).exists() and shell.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert Path(env["READY"]).exists()
            shell.send_signal(signum)
            stdout, stderr = shell.communicate(timeout=8)
            if phase != "cleanup":
                assert Path(env["STOPPED"]).read_text() == "terminated\n"
            else:
                assert Path(env["SCANNED"]).is_file()
        except BaseException:
            # On failure, stop only the isolated test process group.
            try:
                os.killpg(shell.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    assert (shell.returncode, stdout, stderr) == (1, "", "")
    expected_files = {"report.py", "xctest-state"} if phase != "xcodebuild" else {"report.py"}
    assert {p.name for p in Path(env["PRIVATE_DIR"]).iterdir()} == expected_files


def test_final_cleanup_sweeps_interrupted_run_even_when_simulator_erase_fails(credential_step):
    env, _, final = credential_step
    env.pop("TEST_RUNNER_REHEARSAL_PASSWORD")
    env["FAIL_SIM"] = "erase"
    private = Path(env["PRIVATE_DIR"])
    (private / "Rehearsal.xcresult").mkdir()
    (private / "raw-rehearsal.log").write_text(MARKER)
    (private / "password-verdict").write_text(MARKER)
    run = subprocess.run(["/bin/bash", "-c", final], env=env, text=True, capture_output=True, timeout=8)
    assert (run.returncode, run.stdout, run.stderr) == (1, "", "")
    assert not private.exists()
    assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["terminate", "uninstall", "shutdown", "erase"]


@pytest.mark.parametrize(("device_input", "device"), [
    ({}, "iphone-18-pro-max"), ({"device": "iphone-18-pro-max"}, "iphone-18-pro-max"),
    ({"device": "iphone-17e"}, "iphone-17e"), ({"device": "ipad-a16"}, "ipad-a16"),
    ({"device": "ipad-a16\n::warning::private"}, None), ({"device": None}, None), ({"device": []}, None),
])
@pytest.mark.parametrize(("sha", "valid"), [
    ("a" * 40, True), ("a" * 39, False), ("A" * 40, False),
    ("a" * 40 + "\n::warning::private", False), ("owner@example.invalid", False), (None, False),
])
def test_dispatch_gate_executes_before_checkout_and_never_echoes_rejected_input(tmp_path, sha, valid, device_input, device):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"source_sha": sha, **device_input}}))
    output, workflow_env = (tmp_path / name for name in ("output", "env"))
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    run = subprocess.run(
        ["/bin/bash"], input=workflow["jobs"]["rehearsal"]["steps"][0]["run"], text=True, capture_output=True,
        env={**os.environ, "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/heads/master", "RUNNER_DEBUG": "0",
             "GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(workflow_env), "RUNNER_TEMP": str(tmp_path)}, check=False,
    )
    assert run.stdout == ""
    if valid and device is not None:
        assert run.returncode == 0 and run.stderr == ""
        assert output.read_text() == f"source_sha={sha}\n"
        device_env, evidence_env, private_env = workflow_env.read_text().splitlines()
        assert device_env == f"REHEARSAL_DEVICE={device}"
        assert re.fullmatch(r"REHEARSAL_EVIDENCE_START=[0-9]{10}", evidence_env)
        assert private_env == f"PRIVATE_DIR={tmp_path}/review-rehearsal"
    else:
        error = "Invalid rehearsal device\n" if valid else "Invalid dispatch SHA\n"
        assert run.returncode != 0 and run.stderr == error
        assert not output.exists() and not workflow_env.exists()


@pytest.mark.parametrize(("size", "expected"), [
    (b"screen_w=375 screen_h=667\n", (375, 667)),
    (b"screen_w=4095 screen_h=4096\n", (4095, 4096)),
    (b"screen_w=375 screen_h=667", (0, 0)),
    (b"screen_w=667 screen_h=375\n", (0, 0)),
    (b"screen_w=375 screen_h=375\n", (0, 0)),
    (b"screen_w=375 screen_h=4097\n", (0, 0)),
    (b"screen_w=0375 screen_h=667\n", (0, 0)),
    (b"screen_w=0 screen_h=667\n", (0, 0)),
    (b"screen_w=375 screen_h=667\r\n", (0, 0)),
    (b"screen_w=375 screen_h=667 ::warning::private\n", (0, 0)),
    (b"screen_w=" + b"9" * 1000 + b" screen_h=667\n", (0, 0)),
    (b"screen_w=375 screen_h=667\n[rehearsal-window] screen_w=375 screen_h=667\n", (0, 0)),
])
def test_compatibility_window_accepts_only_one_bounded_portrait_record(tmp_path, size, expected):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES) + b"[rehearsal-window] " + size)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    report = rehearsal.render_report(tmp_path, "success", "passed", "exited", "ipad-a16")
    w, h = expected
    assert f"[rehearsal] device=ipad-a16 screen_w={w} screen_h={h}\n".encode() in report
    assert b"::warning::private" not in report and b"[rehearsal-window]" not in report
    assert report.splitlines()[-1] == (b"[rehearsal] overall=passed failed_step=none" if w else
                                       b"[rehearsal] overall=failed failed_step=compatibility_window")


@pytest.mark.parametrize(("device", "window", "password", "exit_code"), [
    ("iphone-18-pro-max", b"", MARKER, 0),
    ("iphone-17e", b"[rehearsal-window] screen_w=390 screen_h=844\n", MARKER, 0),
    ("ipad-a16", b"[rehearsal-window] screen_w=375 screen_h=667\n", MARKER, 0),
    ("ipad-a16", b"", MARKER, 1),
    ("ipad-a16", b"[rehearsal-window] screen_w=375 screen_h=667\n", "screen_w=375 screen_h=667", 1),
    ("ipad-a16\n::warning::private", b"", MARKER, 1),
])
def test_workflow_reports_only_scanned_device_and_window(credential_step, device, window, password, exit_code):
    env, sign_in, _ = credential_step
    env.update(REHEARSAL_DEVICE=device, TEST_RUNNER_REHEARSAL_PASSWORD=password)
    Path(env["UI_ROWS"]).write_bytes(window + b"".join(CANDIDATES))
    result = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (result.returncode, result.stderr) == (exit_code, b"")
    assert b"::warning::private" not in result.stdout and b"[rehearsal-window]" not in result.stdout
    if device not in rehearsal.DEVICES or password != MARKER:
        reason = b"unknown reason=other" if password == MARKER else b"true reason=password_found"
        assert result.stdout == b"[rehearsal] password_in_public_output=" + reason + b"\n[rehearsal] cleanup=ok\n" + UNVERIFIED_VERDICT
        assert not Path(env["SCANNED"]).exists()
    else:
        frame = Path(env["SCANNED"]).read_bytes()
        report = _staged_report(frame)[1]
        geometry = window.removeprefix(b"[rehearsal-window] ") or b"screen_w=0 screen_h=0\n"
        assert report.count(b"[rehearsal] device=" + device.encode() + b" " + geometry) == 1
        assert result.stdout == _published_report(frame)
        assert report.endswith(b"failed_step=" + (b"compatibility_window\n" if exit_code else b"none\n"))


def test_compatibility_window_does_not_hide_a_prior_failure(tmp_path):
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES))
    for status, wait, failure in (("voice_gate", "unknown", "voice_gate"), ("timeout", "timeout", "test_error")):
        report = rehearsal.render_report(tmp_path, "success", status, wait, "ipad-a16")
        assert b"[rehearsal] device=ipad-a16 screen_w=0 screen_h=0\n" in report
        assert report.endswith(f"overall=failed failed_step={failure}\n".encode())


@pytest.mark.parametrize(("token", "name"), [
    ("iphone-18-pro-max", "iPhone 18 Pro Max"), ("iphone-17e", "iPhone 17e"), ("ipad-a16", "iPad (A16)"),
])
@pytest.mark.parametrize("mode", ["selected", "missing", "malformed"])
def test_workflow_prepares_only_the_exact_inventory_device(tmp_path, token, name, mode):
    private = tmp_path / "private"
    private.mkdir()
    (private / "select-simulator.py").write_bytes((SCRIPT.parent / "select_simulator.py").read_bytes())
    device_id = "00000002-0000-0000-0000-000000000000"
    other = device_id.replace("00000002", "00000001")
    good = {"name": name, "isAvailable": True, "deviceTypeIdentifier": "exact-type", "udid": device_id}
    pinned = [None, "private malformed row", dict(good, udid=other, name="iPhone 18 Pro"),
              dict(good, udid=other, isAvailable=False), dict(good, udid=other, deviceTypeIdentifier="wrong-type")]
    if mode == "selected":
        pinned.extend((dict(good, udid="ffffffff" + device_id[8:]), good))  # Inventory order is not a tiebreaker.
    if mode == "malformed":
        pinned.extend((dict(good, udid="\n::warning::private"), good))
    runtime = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
    types = json.dumps({"devicetypes": [None, {}, {"name": name, "identifier": "exact-type"}]})
    inventory = json.dumps({"devices": {runtime: pinned, runtime.replace("27-2", "27-1"): [dict(good, udid=other)]}})
    simctl = tmp_path / "xcrun"
    simctl.write_text(f'''#!/bin/bash
set -eu
[[ "$1" == simctl ]] || exit 2
case "$2:$3" in
  list:devicetypes) printf '%s' {shlex.quote(types)} ;;
  list:devices) printf '%s' {shlex.quote(inventory)} ;;
  *)
    [[ "$3" == "{device_id}" && "$(/bin/cat "$GITHUB_ENV")" == "SIMULATOR_ID=$3" ]] || exit 2
    printf '%s\\n' "$2" >> "$CALLS"
    if [[ "$2" == erase && ! -e "$RETRIED" ]]; then : > "$RETRIED"; exit 1; fi
    ;;
esac
''')
    simctl.chmod(0o700)
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    setup, = [step["run"] for step in steps if step.get("name", "").startswith("Select and prepare")]
    setup = setup.replace("/usr/bin/xcrun", str(simctl)).replace("\nsleep 5\n", "\n:\n")
    setup = setup.replace("\n  sleep 5\n", "\n  :\n")  # Keep the retry branch; skip only its delay.
    calls, envfile = tmp_path / "calls", tmp_path / "env"
    run = subprocess.run(["/bin/bash", "-c", setup], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "GITHUB_ENV": str(envfile),
        "REHEARSAL_DEVICE": token, "CREDENTIAL_RUN": "false", "CALLS": str(calls), "RETRIED": str(tmp_path / "retry"),
    })
    prefix = f"[rehearsal] device={token} screen_w=0 screen_h=0\n".encode()
    if mode == "selected":
        assert (run.returncode, run.stdout, run.stderr) == (0, prefix, b"")
        assert envfile.read_text() == f"SIMULATOR_ID={device_id}\n"
        assert calls.read_text().splitlines() == ["shutdown", "erase", "shutdown", "erase", "boot", "spawn"]
    else:
        assert (run.returncode, run.stdout, run.stderr) == (1, prefix + b"[rehearsal] simulator=unavailable\n", b"")
        assert not calls.exists() and not envfile.exists()


def test_simulator_selection_suppresses_unexpected_tool_diagnostics(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "select-simulator.py").write_text("raise RuntimeError('private inventory diagnostic')\n")
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    setup, = [step["run"] for step in steps if step.get("name", "").startswith("Select and prepare")]
    setup = setup.replace("/usr/bin/xcrun", "/usr/bin/true")
    run = subprocess.run(["/bin/bash", "-c", setup], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "GITHUB_ENV": str(tmp_path / "env"),
        "REHEARSAL_DEVICE": "ipad-a16", "CREDENTIAL_RUN": "true",
    })
    assert (run.returncode, run.stdout, run.stderr) == (1, b"[rehearsal] simulator=unavailable\n", b"")
    assert not (tmp_path / "env").exists()


@pytest.mark.parametrize("kind", ["account", "send"])
@pytest.mark.parametrize(("mode", "expected"), [
    ("pair", "ready 2m-8m"), ("pair_256k", "ready 256k-1m"), ("pair_1m", "ready 1m-2m"),
    ("missing", rehearsal.SCREEN_UNVERIFIED), ("extra", rehearsal.SCREEN_UNVERIFIED),
    ("wrong_pair", rehearsal.SCREEN_UNVERIFIED),
    ("oversize", rehearsal.SCREEN_UNVERIFIED), ("symlink", rehearsal.SCREEN_UNVERIFIED),
    ("not_png", rehearsal.SCREEN_UNVERIFIED), ("wrong_bucket", rehearsal.SCREEN_UNVERIFIED),
    ("non_ascii", rehearsal.SCREEN_UNVERIFIED), ("two_lines", rehearsal.SCREEN_UNVERIFIED),
    ("capture_nil unknown", "capture_nil unknown"), ("png_signature 1m-2m", "png_signature 1m-2m"),
    ("png_empty lt256k", "png_empty lt256k"), ("png_too_large gt8m", "png_too_large gt8m"),
    ("secure_field_present unknown", "secure_field_present unknown"),
    ("secure_field_unreadable unknown", "secure_field_unreadable unknown"),
    ("png_too_large lt256k", rehearsal.SCREEN_UNVERIFIED),
])
def test_failure_screens_stage_only_the_fixed_bounded_pair(tmp_path, kind, mode, expected):
    source, destination = tmp_path / "private", tmp_path / "upload"
    source.mkdir()
    receipt = source / "screens.status"
    pair_names = rehearsal.SCREEN_PAIRS[kind]
    other_names = rehearsal.SCREEN_PAIRS["send" if kind == "account" else "account"]
    if " " in mode:
        receipt.write_text(mode + "\n", encoding="ascii")
    else:
        status = expected if mode.startswith("pair") else "ready 2m-8m"
        if mode == "wrong_bucket":
            status = "ready lt256k"
        receipt.write_bytes({"non_ascii": b"\xff\n", "two_lines": b"ready 2m-8m\nready lt256k\n"}
                            .get(mode, status.encode("ascii") + b"\n"))
        write_names = other_names if mode == "wrong_pair" else pair_names
        previous, failed = (source / name for name in write_names)
        size = {"pair_256k": 256 * 1024, "pair_1m": 1024 * 1024}.get(mode, 8 * 1024 * 1024)
        png = rehearsal.PNG_SIGNATURE + b"\0" * (size - len(rehearsal.PNG_SIGNATURE))
        previous.write_bytes(png)
        if mode == "symlink":
            failed.symlink_to(previous)
        elif mode != "missing":
            failed.write_bytes(b"not_png" if mode == "not_png" else png + (b"\0" if mode == "oversize" else b""))
        if mode == "extra":
            (source / "extra.png").touch()
    assert rehearsal.stage_failure_screens(source, destination, kind) == expected
    if expected.startswith("ready "):
        assert {entry.name for entry in destination.iterdir()} == set(pair_names)
        assert all((destination / name).read_bytes() == png for name in pair_names)
    else:
        assert not destination.exists()


def _assert_screens_handoff(env, expected):
    output = Path(env["GITHUB_OUTPUT"])
    if expected is None:
        assert not output.exists()
    else:
        assert output.read_text() == f"screens={expected}\n"
    assert not any(Path(env[key]).exists() for key in COMMAND_FILES if key not in {"GITHUB_ENV", "GITHUB_OUTPUT"})


@pytest.mark.parametrize(("failed_kind", "file_kind", "fault", "expected"), [
    ("account", "account", "", "ready lt256k"),
    ("send", "send", "", "ready lt256k"),
    ("send", "account", "", rehearsal.SCREEN_UNVERIFIED),
    ("account", "send", "", rehearsal.SCREEN_UNVERIFIED),
    ("account", "account", "scan", None),
    ("send", "send", "scan", None),
    ("account", "account", "bucket_scan", None),
    ("account", "account", "cleanup", rehearsal.SCREEN_UNVERIFIED),
    ("send", "send", "cleanup", rehearsal.SCREEN_UNVERIFIED),
    ("none", "account", "", rehearsal.SCREEN_UNVERIFIED),
    ("none", "send", "", rehearsal.SCREEN_UNVERIFIED),
])
def test_workflow_only_stages_screens_for_verified_account_or_send_failure(
    credential_step, failed_kind, file_kind, fault, expected
):
    env, sign_in, sweep = credential_step
    source = Path(env["PRIVATE_DIR"]) / "failure-screens"
    source.mkdir()
    (source / "screens.status").write_bytes(b"ready lt256k\n")
    png = rehearsal.PNG_SIGNATURE + b"synthetic PNG bytes"
    file_names = rehearsal.SCREEN_PAIRS[file_kind]
    for name in file_names:
        (source / name).write_bytes(png)
    failure = b""
    if failed_kind == "account":
        index = STEPS.index("account_and_data")
        failure = _step_row("account_and_data", "failed", "not_hittable", ACCOUNT_SNAPSHOT + ACCOUNT_ORIGINS)
        Path(env["UI_ROWS"]).write_bytes(b"".join(CANDIDATES[:index]) + failure)
        env["XCODE_STATUS"] = "65"
    elif failed_kind == "send":
        index = SEND_MESSAGE
        failure = _step_row("send_message", "failed", "no_bubble", SEND_PROBE, send_by="coordinate")
        Path(env["UI_ROWS"]).write_bytes(b"".join(CANDIDATES[:index]) + failure)
        env["XCODE_STATUS"] = "65"
    if fault == "scan":
        env["TEST_RUNNER_REHEARSAL_PASSWORD"] = "send_tap_x=396" if failed_kind == "send" else "budget_exhausted"
    elif fault == "bucket_scan":
        env["TEST_RUNNER_REHEARSAL_PASSWORD"] = "shot_bytes_class=lt256k"
    elif fault == "cleanup":
        env["FAIL_SIM"] = "erase"
    result = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (result.returncode, result.stderr) == (int(failed_kind != "none"), b"")
    _assert_screens_handoff(env, expected)
    destination = Path(env["RUNNER_TEMP"]) / "review-rehearsal-screens"
    assert destination.exists() is (expected == "ready lt256k")
    if expected == "ready lt256k":
        assert failure in result.stdout
        assert {entry.name for entry in destination.iterdir()} == set(file_names)
        assert all((destination / name).read_bytes() == png for name in file_names)
        env["SIMULATOR_ID"] = ""
        assert subprocess.run(["/bin/bash", "-c", sweep], env=env, capture_output=True, timeout=8).returncode == 0
        assert not source.exists() and destination.is_dir()


@pytest.mark.parametrize(("old", "new"), [
    (SEND_TAP_GEOMETRY, ""),
    ("send_tap_x=396", "send_tap_x=2001"),
    ("send_tap_x=396", "send_tap_x=-1"),
    ("send_tap_x=396", "send_tap_x=0396"),
    ("send_tap_x=396", "send_tap_x=unknown"),
    ("window_w=440", "window_w=unknown"),
    ("send_frame_settled=true", "send_frame_settled=yes"),
    ("send_before_tap_shot=ok", "send_before_tap_shot=ready"),
])
def test_send_tap_geometry_rejects_out_of_range_or_inconsistent_fields(tmp_path, old, new):
    mutated = SEND_TAP_GEOMETRY.replace(old, new, 1) if old != SEND_TAP_GEOMETRY else ""
    row = _step_row("send_message", "failed", "no_bubble", SEND_PROBE, send_by="coordinate", send_geom=mutated)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:SEND_MESSAGE]) + row, "failed")
    assert rc == 1 and lines[SEND_MESSAGE].endswith("detail=missing_evidence composer_empty_by=unknown")


@pytest.mark.parametrize("password", [
    "screens=none", "screens=uploaded count=2", "screens=withheld reason=secure_field_present",
    "screens=withheld reason=secure_field_unreadable", "screens=withheld reason=capture_nil",
    "screens=withheld reason=publication_unverified", "screens=ready 2m-8m", "screens=publication_unverified unknown",
    "screens=png_too_large gt8m", "reason=png_signature shot_bytes_class=1m-2m", "reason=png_empty shot_bytes_class=lt256k",
    "overall=passed failed_step=none\n[rehearsal] screens=none shot_bytes_class=unknown",
])
def test_failure_screens_disposition_and_handoff_are_covered_by_credential_scan(credential_step, password):
    env, sign_in, _ = credential_step
    env["TEST_RUNNER_REHEARSAL_PASSWORD"] = password
    credential = subprocess.run(["/bin/bash", "-c", sign_in], env=env, capture_output=True, timeout=8)
    assert (credential.returncode, credential.stderr) == (1, b"")
    assert b"password_in_public_output=true reason=password_found\n" in credential.stdout
    _assert_screens_handoff(env, None)
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    report, = [step["run"] for step in steps if step.get("name", "").startswith("Report the screenshot disposition")]
    disposition = subprocess.run(["/bin/bash", "-c", report], env=dict(env, SCREENS="", UPLOAD="skipped"),
                                 capture_output=True, timeout=8)
    assert (disposition.returncode, disposition.stdout, disposition.stderr) == (0, b"", b"")


@pytest.mark.parametrize(("status", "upload", "line"), [
    ("ready 2m-8m", "success", "screens=uploaded count=2 shot_bytes_class=2m-8m"),
    ("ready lt256k", "failure", "screens=withheld reason=publication_unverified shot_bytes_class=unknown"),
    ("png_too_large gt8m", "skipped", "screens=withheld reason=png_too_large shot_bytes_class=gt8m"),
    ("capture_nil unknown", "skipped", "screens=withheld reason=capture_nil shot_bytes_class=unknown"),
    ("png_empty lt256k", "skipped", "screens=withheld reason=png_empty shot_bytes_class=lt256k"),
    ("png_signature 1m-2m", "skipped", "screens=withheld reason=png_signature shot_bytes_class=1m-2m"),
    ("ready 8388608", "success", ""), ("png_too_large private", "skipped", ""),
    ("ready lt256k\nsecret", "success", ""),
])
def test_failure_screens_disposition_only_prints_closed_pairs(tmp_path, status, upload, line):
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    report, = [step["run"] for step in steps if step.get("name", "").startswith("Report the screenshot disposition")]
    result = subprocess.run(["/bin/bash", "-c", report], capture_output=True, timeout=8,
                            env={"RUNNER_TEMP": str(tmp_path), "SCREENS": status, "UPLOAD": upload})
    expected = f"[rehearsal] {line}\n".encode("ascii") if line else b""
    assert (result.returncode, result.stdout, result.stderr) == (0, expected, b"")
    assert not expected or expected in rehearsal.SCREEN_DISPOSITIONS


@pytest.mark.parametrize(("marker", "receipt", "expected"), [
    (b"", b"[rehearsal-completion] strict_issues=1\n", b"counts limit=issue_102_landing_probe"),
    (b"[rehearsal-screenshot-issue] strict=true\n", b"[rehearsal-completion] strict_issues=1\n", b"fails reason=unallowed_issue"),
    (b"[rehearsal-screenshot-issue] strict=", b"", b"fails reason=xctest_unproven"),
])
def test_failure_screens_strict_issue_prevents_raw_102_exception(tmp_path, marker, receipt, expected):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(_raw_102_continued_rows()) + receipt + marker)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    verdict, body = _staged_report(rehearsal.render_report(tmp_path, "success", "failed", "exited", submission=True))
    assert verdict == b"[rehearsal] verdict=" + expected + b"\n"
    assert b"[rehearsal] overall=failed failed_step=open_instance\n" in body
    assert b"rehearsal-screenshot-issue" not in body


@pytest.mark.parametrize(("raw_102", "receipts", "place_before_last_step", "wait", "expected"), [
    (False, b"0\n", False, "exited", b"counts limit=none"),
    (False, b"1\n", False, "exited", b"fails reason=unallowed_issue"),
    (True, b"1\n", False, "exited", b"counts limit=issue_102_landing_probe"),
    (True, b"multiple\n", False, "exited", b"fails reason=unallowed_issue"),
    (True, b"0\n", False, "exited", b"fails reason=xctest_unproven"),
    (True, b"1\n", False, "signal", b"fails reason=xctest_unproven"),
    (True, b"", False, "exited", b"fails reason=xctest_unproven"),
    (True, b"1", False, "exited", b"fails reason=xctest_unproven"),
    (True, b"2\n", False, "exited", b"fails reason=xctest_unproven"),
    (True, b"1\n1\n", False, "exited", b"fails reason=xctest_unproven"),
    (True, b"1\n", True, "exited", b"fails reason=xctest_unproven"),
])
def test_submission_verdict_requires_consistent_private_completion(tmp_path, raw_102, receipts, place_before_last_step, wait, expected):
    rows = _raw_102_continued_rows() if raw_102 else CANDIDATES
    completion = b"".join(b"[rehearsal-completion] strict_issues=" + value for value in receipts.splitlines(keepends=True))
    contents = b"".join(rows[:-1]) + completion + rows[-1] if place_before_last_step else b"".join(rows) + completion
    (tmp_path / "raw-rehearsal.log").write_bytes(contents)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    verdict, body = _staged_report(rehearsal.render_report(tmp_path, "success", "failed" if raw_102 else "passed", wait,
                                                          submission=True))
    assert verdict == b"[rehearsal] verdict=" + expected + b"\n"
    assert b"rehearsal-completion" not in body
    assert body.endswith(b"overall=failed failed_step=open_instance\n" if raw_102 else b"overall=passed failed_step=none\n")


def test_workflow_shell_blocks_parse_and_executable_inputs_are_guarded():
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["rehearsal"]["steps"]
    assert "refs/heads/master" in steps[0]["run"] and "[0-9a-f]{40}" in steps[0]["run"]
    assert "env" not in steps[0]
    assert steps[1]["with"]["ref"] == "${{ steps.dispatch.outputs.source_sha }}"
    assert "inputs.source_sha" not in WORKFLOW.read_text(encoding="utf-8")
    assert steps[1]["with"]["persist-credentials"] == "false"
    builds = [step["run"] for step in steps if "generic/platform=iOS Simulator" in step.get("run", "")]
    assert len(builds) == 3
    assert any('["UIDeviceFamily"] != [1]' in step for step in builds)
    tests = [step["run"] for step in steps if "test-without-building" in step.get("run", "")]
    assert len(tests) == 2 and all('platform=iOS Simulator,id=$SIMULATOR_ID' in step for step in tests)
    for step in steps:
        if "run" in step:
            subprocess.run(["/bin/bash", "-n"], input=step["run"], text=True, check=True)
