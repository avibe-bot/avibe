"""Public log grammar, synthetic evidence, and the workflow's credential boundary."""

from __future__ import annotations

import ast
import base64
import importlib.util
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
    r"\[rehearsal\] step=(?:" + "|".join(STEPS) + r") result=(?:passed|failed|skipped) ms=[0-9]{1,6} "
    r"detail=(?:ok|unavailable|after_failure|config|not_hittable|not_signed_in|not_found|wrong_landing|"
    r"consent_state_unproven|consent_granted|no_bubble|no_reply|test_issue|missing_evidence|"
    r"password_field_not_focused|new_conversation_unavailable)"
    r"(?: issue_phase=(?:none|row_lookup|tap|landing_probe) issue_type=(?:assertion|thrown|system|timeout|other|none)"
    r" consent_tapped=(?:true|false) consent_outcome=(?:passed|not_passed|not_shown)(?: landing_reads=[1-3])?)?"
    r"(?: landing=(?:workbench|workbench_member|sign_in_page|welcome_or_list|consent_page|other|unread)"
    r"(?: account_signed_in=(?:true|false|unknown))?(?: observation=(?:valid|ax_issue)"
    r"(?: bar_kinds=[a-z,-]+ nav_kinds=[a-z,]+ composer_exists=(?:true|false) keyboard_up=(?:true|false)"
    r" listener_failure=(?:true|false) open_timeout=(?:true|false) web_error=(?:true|false))?)?)?"
)
REASON = re.compile(r"\[rehearsal\] step=signin_password result=failed ms=0 detail=password_scan_blocked"
                    r" reason=(?:raw_log_missing|raw_log_unreadable|password_found|scanner_crashed|cleanup_overwrote|other)")
SUMMARY = re.compile(
    r"\[rehearsal\] overall=(?:passed|failed) failed_step=(?:none|voice_transcribe|preflight_not_clean|test_error|lines_withheld|"
    + "|".join(STEPS) + ")"
)
VOICE_PASS = b"[rehearsal] step=voice_transcribe result=passed http=200 chars=16 words_match=true ms=42 detail=ok\n"
VOICE_LINE = re.compile(
    r"\[rehearsal\] step=voice_transcribe result=(?:passed|failed|skipped) http=(?:0|[1-5][0-9]{2}) "
    r"chars=[0-9]{1,3} words_match=(?:true|false) ms=[0-9]{1,6} detail=[a-z_]+"
)
NO_ISSUE = " issue_phase=none issue_type=none consent_tapped=false consent_outcome=not_shown"
CANDIDATES = [
    f"[rehearsal] step={step} result=passed ms=42 detail=ok"
    f"{NO_ISSUE + ' landing=workbench' if step == 'open_instance' else ''}\n".encode()
    for step in STEPS
]
OPEN_INSTANCE = STEPS.index("open_instance")
COMMAND_FILES = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY", "GITHUB_PATH", "GITHUB_STATE")
POISONS = (
    b"canary@example.invalid", b"https://secret.invalid/path", b"private-message-title", b"ses_ABC123",
    b"pass-word!", b"\x1b[31m\r\x00", "１２３".encode(), b"9" * 4096,
)
MARKER = 'Aa9!/"\\?>1234567890abcdef1234567890abcdefx'


def _run_report(tmp_path, contents, status="passed", *, preflight="success", voice_status="success", voice=VOICE_PASS,
                password_scan="false"):
    if contents is not None:
        (tmp_path / "raw-rehearsal.log").write_bytes(contents)
    if voice is not None:
        (tmp_path / "voice.log").write_bytes(voice)
    candidate, rc = rehearsal.render_report(tmp_path, preflight, voice_status, status, password_scan)
    lines = candidate.decode("ascii").splitlines()
    assert len(lines) in (len(STEPS) + 3, len(STEPS) + 4)
    if len(lines) == len(STEPS) + 4:
        assert re.fullmatch(r"\[rehearsal\] lines_withheld=[1-9][0-9]?", lines.pop(-2))
    assert lines[0] == "[rehearsal] password_preflight_result=" + ("clean" if preflight == "success" else "not_clean")
    assert VOICE_LINE.fullmatch(lines[1])
    for step, line in zip(STEPS, lines[2:-1], strict=True):
        assert LINE.fullmatch(line) or REASON.fullmatch(line)
        assert f" step={step} " in line
    assert SUMMARY.fullmatch(lines[-1])
    return rc, lines[2:]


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
        " issue_phase=landing_probe issue_type=system consent_tapped=false consent_outcome=not_shown landing_reads=3"
    )
    row = (f"[rehearsal] step=open_instance result=failed ms=42 detail={detail}{suffix}"
           f" landing={landing} account_signed_in={account} observation=valid\n").encode()
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "PREFLIGHT": preflight},
                          capture_output=True, check=False)
    assert (scan.returncode, scan.stdout, scan.stderr) == (0, b"false\n", b"")
    (tmp_path / "raw-rehearsal.log").unlink()
    (tmp_path / "voice.log").unlink()
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), preflight, "success", "false", "other"],
                            capture_output=True, check=False)
    assert (report.returncode, report.stderr) == (1, b"")
    assert report.stdout == (tmp_path / "public-report.log").read_bytes()
    lines = report.stdout.splitlines(keepends=True)
    assert lines[0] == b"[rehearsal] password_preflight_result=" + (b"clean\n" if preflight == "success" else b"not_clean\n")
    assert [line for line in lines if line.startswith(b"[rehearsal] step=open_instance ")] == [row]
    assert report.stdout.endswith(b"overall=failed failed_step=open_instance\n")


@pytest.mark.parametrize("needle", (
    "issue_phase=landing_probe", "issue_type=system", "consent_tapped=true", "consent_outcome=not_passed",
    "landing_reads=3", "consent_page account_signed_in=unknown", "observation=ax_issue",
))
def test_password_scan_covers_instance_observation_suffix(tmp_path, needle):
    row = (b"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue"
           b" issue_phase=landing_probe issue_type=system consent_tapped=true consent_outcome=not_passed"
           b" landing_reads=3 landing=consent_page account_signed_in=unknown observation=ax_issue\n")
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    # This synthetic password occurs only in the new observation fields.
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": needle},
                          capture_output=True, check=False)
    assert (scan.returncode, scan.stdout, scan.stderr) == (1, b"true\n", b"")
    assert not (tmp_path / "public-report.log").exists()
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), "success", "success", "true", "other"],
                            capture_output=True, check=False)
    assert (report.returncode, report.stderr) == (1, b"")
    assert b"detail=password_scan_blocked reason=password_found\n" in report.stdout
    assert needle.encode() not in report.stdout


@pytest.mark.parametrize("field", (
    b"issue_phase", b"issue_type", b"consent_tapped", b"consent_outcome", b"landing_reads", b"landing",
    b"account_signed_in", b"observation",
))
@pytest.mark.parametrize("poison", POISONS + (b"tap\n::warning::private",))
def test_instance_observation_rejects_poison(tmp_path, field, poison):
    row = (b"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue"
           b" issue_phase=landing_probe issue_type=system consent_tapped=true consent_outcome=not_passed"
           b" landing_reads=3 landing=consent_page account_signed_in=unknown observation=ax_issue\n")
    bad = re.sub(rb"(?<= " + field + rb"=)[a-z0-9_]+", lambda _: poison, row)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_INSTANCE]) + bad)
    assert rc == 1
    assert lines[OPEN_INSTANCE] == "[rehearsal] step=open_instance result=failed ms=0 detail=missing_evidence"


INSTANCE_ISSUE = " issue_phase=landing_probe issue_type=system consent_tapped=false consent_outcome=not_shown"


PAGE_IDENTITY = (
    " bar_kinds=back,switch-bot,actions,attach,voice,send,main-bot,new,inbox,workbench,projects,capabilities,apps,settings,account"
    " nav_kinds=inbox,workbench,capabilities,apps composer_exists=true keyboard_up=false"
    " listener_failure=true open_timeout=false web_error=true"
)
MAX_OPEN_FAILURE = (
    "[rehearsal] step=open_instance result=failed ms=999999 detail=test_issue"
    " issue_phase=landing_probe issue_type=assertion consent_tapped=false consent_outcome=not_passed"
    " landing_reads=3 landing=welcome_or_list account_signed_in=unknown observation=ax_issue"
    + PAGE_IDENTITY
)


@pytest.mark.parametrize("approved", (False, True))
def test_member_workbench_passes_with_or_without_previously_granted_oauth(tmp_path, approved):
    rows = CANDIDATES.copy()
    row = rows[OPEN_INSTANCE].replace(b"landing=workbench", b"landing=workbench_member")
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
    ("composer_exists=true", "composer_exists=unknown"), ("keyboard_up=false", "keyboard_up=1"),
    ("listener_failure=true", "listener_failure=host.private"), ("open_timeout=false", "open_timeout=12"),
    ("web_error=true", "web_error=::warning::private"), (" open_timeout=false", ""),
    ("bar_kinds=back", "bar_kinds=private@example.invalid"), ("observation=ax_issue ", ""),
])
def test_failed_open_page_identity_rejects_poison_or_ambiguous_lists(tmp_path, old, new):
    bad = MAX_OPEN_FAILURE.replace(old, new)
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES[:OPEN_INSTANCE]) + bad.encode() + b"\n")
    assert rc == 1 and lines[OPEN_INSTANCE].endswith("detail=missing_evidence")


@pytest.mark.parametrize("password", (MARKER, "nav_kinds=inbox,workbench,capabilities,apps"))
def test_maximal_open_identity_is_scanned_then_published_without_private_logs(tmp_path, password):
    row = MAX_OPEN_FAILURE.encode() + b"\n"
    assert len(row) > 256
    raw = tmp_path / "raw-rehearsal.log"
    voice = tmp_path / "voice.log"
    raw.write_bytes(b"".join(CANDIDATES[:OPEN_INSTANCE]) + row)
    voice.write_bytes(VOICE_PASS)
    env = {"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": "success"}
    scan = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "failed"],
                          env=env, capture_output=True, check=False)
    blocked = password != MARKER
    verdict = "true" if blocked else "false"
    assert (scan.returncode, scan.stdout, scan.stderr) == (int(blocked), verdict.encode() + b"\n", b"")
    raw.unlink()
    voice.unlink()
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), "success", "success", verdict, "other"],
                            capture_output=True, check=False)
    assert (report.returncode, report.stderr) == (1, b"")
    if blocked:
        assert b"bar_kinds=" not in report.stdout and b"password_scan_blocked" in report.stdout
    else:
        assert report.stdout == (tmp_path / "public-report.log").read_bytes()
        assert [line for line in report.stdout.splitlines(keepends=True) if b"step=open_instance " in line] == [row]


@pytest.mark.parametrize(("result", "detail", "suffix"), [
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


@pytest.mark.parametrize("suffix", (NO_ISSUE.encode(), b" landing=workbench",
                                    b" landing=other account_signed_in=unknown observation=valid" + PAGE_IDENTITY.encode()))
def test_instance_observation_rejects_fields_on_other_steps(tmp_path, suffix):
    first = CANDIDATES[0].rstrip(b"\n") + suffix + b"\n"
    rc, lines = _run_report(tmp_path, first + b"".join(CANDIDATES[1:]))
    assert rc == 1 and lines[0].endswith("ms=0 detail=missing_evidence")


@pytest.mark.parametrize(("phase", "kind", "observation"), [
    ("row_lookup", "assertion", ""), ("tap", "thrown", " landing=workbench observation=valid"),
    ("landing_probe", "system", " landing_reads=1 landing=unread account_signed_in=unknown observation=ax_issue"),
    ("landing_probe", "system", " landing_reads=1 landing=unread account_signed_in=true observation=ax_issue"),
    ("landing_probe", "timeout", " landing_reads=2 landing=sign_in_page account_signed_in=unknown observation=valid"),
    ("landing_probe", "other", " landing_reads=2 landing=workbench_member observation=valid" + PAGE_IDENTITY),
    ("landing_probe", "assertion", " landing_reads=3 landing=welcome_or_list account_signed_in=unknown observation=ax_issue"),
    ("landing_probe", "other", " landing_reads=3 landing=unread account_signed_in=unknown observation=valid"),
])
def test_open_instance_preserves_test_issue_and_observation(tmp_path, phase, kind, observation):
    row = (f"[rehearsal] step=open_instance result=failed ms=42 detail=test_issue issue_phase={phase} issue_type={kind}"
           f" consent_tapped=false consent_outcome=not_shown{observation}")
    tail = [f"[rehearsal] step={step} result=skipped ms=0 detail=after_failure\n".encode()
            for step in STEPS[OPEN_INSTANCE + 1:]]
    rc, lines = _run_report(tmp_path, b"".join([*CANDIDATES[:OPEN_INSTANCE], row.encode() + b"\n", *tail]), "failed")
    assert rc == 1 and lines[OPEN_INSTANCE] == row
    assert all(line.endswith("detail=after_failure") for line in lines[OPEN_INSTANCE+1:-1])


def test_unapproved_consent_cannot_pass_on_stable_workbench(tmp_path):
    row = ("[rehearsal] step=open_instance result=failed ms=42 detail=wrong_landing"
           + NO_ISSUE.replace("not_shown", "not_passed") + " landing=workbench observation=valid")
    tail = [f"[rehearsal] step={step} result=skipped ms=0 detail=after_failure\n".encode()
            for step in STEPS[OPEN_INSTANCE + 1:]]
    rc, lines = _run_report(tmp_path, b"".join([*CANDIDATES[:OPEN_INSTANCE], row.encode() + b"\n", *tail]))
    assert rc == 1 and lines[OPEN_INSTANCE] == row
    assert lines[-1] == "[rehearsal] overall=failed failed_step=open_instance"
    assert all(line.endswith("detail=after_failure") for line in lines[OPEN_INSTANCE + 1:-1])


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
    rows[index] = rows[index].replace(b"passed ms=42 detail=ok", b"failed ms=90000 detail=no_reply")
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[index] == "[rehearsal] step=agent_reply result=failed ms=90000 detail=no_reply"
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
    candidate, rc = rehearsal.render_report(tmp_path, "success", "success", "passed", "false")
    assert rc == 1
    assert candidate.splitlines()[1] == (
        b"[rehearsal] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=0 detail=missing_evidence"
    )
    assert candidate.splitlines()[-1] == b"[rehearsal] overall=failed failed_step=voice_transcribe"


@pytest.mark.parametrize("bad", [
    None, VOICE_PASS * 2, VOICE_PASS[:-1], VOICE_PASS.replace(b"chars=16", b"chars=1000"),
    VOICE_PASS.replace(b"chars=16", b"chars=0"), VOICE_PASS.replace(b"http=200", b"http=403"),
    VOICE_PASS.replace(b"result=passed", b"result=skipped"), VOICE_PASS.replace(b"words_match=true", b"words_match=false"),
])
def test_voice_evidence_is_complete_unique_and_consistent(tmp_path, bad):
    log = tmp_path / "voice.log"
    if bad is not None:
        log.write_bytes(bad)
    expected = ("passed", 200, 16, "true", 42, "ok") if bad == VOICE_PASS * 2 else rehearsal.MISSING_VOICE
    assert rehearsal.read_voice(log) == (expected, int(bad is not None))


@pytest.mark.parametrize(("preflight", "voice_status"), [("failure", "skipped"), ("success", "failure")])
def test_unscanned_auth_failure_publishes_only_fixed_rows(tmp_path, preflight, voice_status):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(
        b"[rehearsal] step=voice_transcribe result=failed http=403 chars=0 words_match=false ms=2 detail=interaction_required\n"
    )
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), preflight, voice_status, "", ""],
                            capture_output=True, check=False)
    assert (report.returncode, report.stderr) == (1, b"")
    preflight_row, voice, *ui, summary = report.stdout.splitlines()
    assert preflight_row == b"[rehearsal] password_preflight_result=" + (b"clean" if preflight == "success" else b"not_clean")
    assert voice == b"[rehearsal] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=0 detail=missing_evidence"
    assert len(ui) == len(STEPS) and all(line.endswith(b"detail=after_failure") for line in ui)
    assert summary == b"[rehearsal] overall=failed failed_step=voice_transcribe"


def test_asr_failure_can_leave_ui_evidence_but_never_yields_green(tmp_path):
    failure = b"[rehearsal] step=voice_transcribe result=failed http=200 chars=16 words_match=false ms=2 detail=words_mismatch\n"
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES), voice=failure)
    assert rc == 1 and lines[0] == CANDIDATES[0].decode().strip()
    assert lines[-1] == "[rehearsal] overall=failed failed_step=voice_transcribe"


@pytest.mark.parametrize("scan", ("true", "unknown", "", "::warning::private"))
def test_report_discards_ui_results_if_credential_scan_did_not_pass(tmp_path, scan):
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES), password_scan=scan)
    assert rc == 1
    assert lines[0].endswith("detail=password_scan_blocked reason=" + ("password_found" if scan == "true" else "other"))
    assert all(line.endswith("detail=after_failure") for line in lines[1:-1])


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
    assert set(sources) == {"review_rehearsal.py", "review_voice_probe.py"}
    # The same interpreter executes the inline dispatch check and simulator selection.
    inline = re.findall(r"/usr/bin/python3 -I - <<'PY'\n(.*?)^          PY$", workflow_text, flags=re.M | re.S)
    inline += re.findall(r"/usr/bin/python3 -I -c '([^']+)'", workflow_text)
    assert len(inline) == 2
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
@pytest.mark.parametrize(("password", "scan"), [(MARKER, b"false"), ("42", b"true"), ("", b"unknown")])
def test_credential_report_publishes_only_the_scanned_candidate(tmp_path, password, scan, preflight):
    (tmp_path / "raw-rehearsal.log").write_bytes(MARKER.encode() + b"\n" + b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "passed"],
                            env={"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": preflight},
                            capture_output=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (int(scan != b"false"),
                                                               scan + (b" other\n" if scan == b"unknown" else b"\n"), b"")
    candidate = tmp_path / "public-report.log"
    (tmp_path / "raw-rehearsal.log").unlink()
    (tmp_path / "voice.log").unlink()
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), preflight, "success", scan.decode(), "other"],
                            capture_output=True, check=False)
    assert report.stderr == b""
    assert report.stdout.startswith(b"[rehearsal] password_preflight_result=" + (b"clean\n" if preflight == "success" else b"not_clean\n"))
    if scan == b"false":
        assert report.returncode == (preflight != "success") and candidate.read_bytes() == report.stdout
        assert all(line in report.stdout for line in CANDIDATES)
        if preflight != "success":
            assert report.stdout.endswith(b"[rehearsal] overall=failed failed_step=preflight_not_clean\n")
    else:
        assert report.returncode == 1 and not candidate.exists()
        assert b"detail=password_scan_blocked" in report.stdout
        assert b"42" not in report.stdout
    assert MARKER.encode() not in report.stdout


def _scan_report(tmp_path, python, status="passed", password=MARKER):
    return subprocess.run([python, "-I", str(SCRIPT), "scan-password", str(tmp_path), status],
                          env={"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": "success"},
                          capture_output=True, check=False, timeout=8)


def _publish_report(tmp_path, python, verdict="false", reason="other"):
    return subprocess.run([python, "-I", str(SCRIPT), "report", str(tmp_path), "success", "success", verdict, reason],
                          capture_output=True, check=False, timeout=8)


def _step_row(step, result, detail, suffix=""):
    return f"[rehearsal] step={step} result={result} ms=42 detail={detail}{suffix}\n".encode()


def test_exact_swift_step_outcomes_cross_the_report_boundary(tmp_path):
    # Independent transcription of ReviewRehearsalUITests' step bodies, not the Python allowlist.
    failures = (
        ("config", "not_hittable", "not_signed_in", "password_field_not_focused"), ("not_found",), (),
        ("new_conversation_unavailable",), ("not_hittable", "no_bubble"), ("no_reply",), ("wrong_landing",),
        ("not_hittable", "not_found"), ("not_hittable", "not_found"), ("not_found",),
    )
    scenarios = [[*CANDIDATES]]
    for index, details in enumerate(failures):
        if index == OPEN_INSTANCE:
            continue  # Executed open has a producer-specific suffix; see the cases below.
        for detail in (*details, "test_issue"):
            scenarios.append([*CANDIDATES[:index], _step_row(STEPS[index], "failed", detail), *[
                _step_row(step, "skipped", "after_failure") for step in STEPS[index + 1:]
            ]])
    for detail in ("unavailable", "consent_state_unproven", "consent_granted"):
        rows = CANDIDATES.copy()
        rows[STEPS.index("voice_consent")] = _step_row("voice_consent", "skipped", detail)
        scenarios.append(rows)

    tail = [_step_row(step, "skipped", "after_failure") for step in STEPS[OPEN_INSTANCE + 1:]]
    open_rows = [("failed", "not_hittable", NO_ISSUE)]
    for issue_type in ("assertion", "thrown", "system", "other"):
        open_rows.append(("failed", "test_issue", f" issue_phase=row_lookup issue_type={issue_type}"
                          " consent_tapped=false consent_outcome=not_shown"))
        for landing in ("workbench", "workbench_member"):
            open_rows.append(("failed", "test_issue", f" issue_phase=tap issue_type={issue_type}"
                              f" consent_tapped=false consent_outcome=not_shown landing={landing} observation=valid"))
    approved = NO_ISSUE.replace("tapped=false", "tapped=true").replace("not_shown", "passed")
    tapped_failure = approved.replace("outcome=passed", "outcome=not_passed")
    for landing in ("workbench", "workbench_member"):
        open_rows += [("passed", "ok", consent + f" landing={landing}") for consent in (NO_ISSUE, approved)]
        open_rows.append(("failed", "wrong_landing", NO_ISSUE.replace("not_shown", "not_passed")
                          + f" landing={landing} observation=valid" + PAGE_IDENTITY))
        open_rows.append(("failed", "test_issue", INSTANCE_ISSUE + f" landing_reads=2 landing={landing} observation=valid"))
    for landing in ("sign_in_page", "welcome_or_list", "other", "unread", "consent_page"):
        consent = tapped_failure if landing == "consent_page" else NO_ISSUE
        open_rows.append(("failed", "wrong_landing", consent
                          + f" landing={landing} account_signed_in=unknown observation=valid"))
        for reads in (1, 2, 3):
            issue = INSTANCE_ISSUE.replace("not_shown", "not_passed") if landing == "consent_page" else INSTANCE_ISSUE
            open_rows.append(("failed", "test_issue", issue
                              + f" landing_reads={reads} landing={landing} account_signed_in=unknown observation=ax_issue"))
    for result, detail, suffix in open_rows:
        scenarios.append([*CANDIDATES[:OPEN_INSTANCE], _step_row("open_instance", result, detail, suffix),
                          *(tail if result == "failed" else CANDIDATES[OPEN_INSTANCE + 1:])])

    for rows in scenarios:
        status = "failed" if any(b" result=failed " in row for row in rows) else "passed"
        (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows))
        (tmp_path / "voice.log").write_bytes(VOICE_PASS)
        candidate, rc = rehearsal.render_report(tmp_path, "success", "success", status, "false")
        assert rehearsal.output_scan(candidate, MARKER) == "false"
        assert rc == (status == "failed")
        assert candidate.splitlines(keepends=True)[1:-1] == [VOICE_PASS, *rows]


def test_system_python_scans_and_publishes_member_and_voice(tmp_path):
    python = "/usr/bin/python3" if sys.platform == "darwin" else shutil.which("python3.9")
    if not python:
        pytest.skip("Python 3.9 is not installed; the static compat test still runs")
    rows = CANDIDATES.copy()
    rows[OPEN_INSTANCE] = rows[OPEN_INSTANCE].replace(b"landing=workbench", b"landing=workbench_member")
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(rows))
    voice = b"[rehearsal] step=voice_transcribe result=skipped http=200 chars=0 words_match=false ms=42 detail=consent_not_granted\n"
    (tmp_path / "voice.log").write_bytes(voice)
    scan = _scan_report(tmp_path, python)
    assert (scan.returncode, scan.stdout, scan.stderr) == (0, b"false\n", b"")
    report = _publish_report(tmp_path, python)
    assert (report.returncode, report.stderr) == (0, b"")
    assert report.stdout.splitlines(keepends=True)[1:-1] == [voice, *rows]
    voice_run = subprocess.run([python, "-I", str(SCRIPT.with_name("review_voice_probe.py"))],
                               env={"PRIVATE_DIR": str(tmp_path)}, capture_output=True, check=False, timeout=8)
    assert (voice_run.returncode, voice_run.stderr) == (1, b"")
    assert re.fullmatch(rb"\[rehearsal\] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=\d+ detail=missing_password\n",
                        voice_run.stdout)


@pytest.mark.parametrize(("mode", "expected_count", "failed_step"), [
    ("unknown_seed", 2, "lines_withheld"), ("inconsistent", 1, "open_instance"),
    ("truncated", 1, "delete_account_entry"), ("clamped", 99, "lines_withheld"),
])
def test_scan_withholds_invalid_rows_and_publishes_other_evidence(tmp_path, mode, expected_count, failed_step):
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
    assert (scan.returncode, scan.stdout, scan.stderr) == (0, b"false\n", b"")
    raw.unlink()
    voice.unlink()
    report = _publish_report(tmp_path, sys.executable)
    assert (report.returncode, report.stderr) == (1, b"")
    assert report.stdout == (tmp_path / "public-report.log").read_bytes()
    assert MARKER.encode() not in scan.stdout + report.stdout
    assert b"unknown=" not in report.stdout and b"not_passed" not in report.stdout
    expected = CANDIDATES.copy()
    if failed_step in STEPS:
        expected[STEPS.index(failed_step)] = _step_row(failed_step, "failed", "missing_evidence").replace(b"ms=42", b"ms=0")
    assert report.stdout.splitlines(keepends=True)[1:] == [
        VOICE_PASS, *expected, f"[rehearsal] lines_withheld={expected_count}\n".encode(),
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
    report = _publish_report(tmp_path, sys.executable, "unknown", reason)
    assert (report.returncode, report.stderr) == (1, b"")
    assert f"detail=password_scan_blocked reason={reason}\n".encode() in report.stdout
    assert VOICE_PASS not in report.stdout and b"lines_withheld" not in report.stdout and MARKER.encode() not in report.stdout


def test_workflow_secret_environment_and_no_media_or_upload():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert not re.search(r"upload-artifact|screenshot|attach|recordVideo|\$\{?GITHUB_STEP_SUMMARY", text, re.I)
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
    }
    report, = (step for step in steps if step.get("name") == "Report the rehearsal (closed alphabet)")
    assert report["env"]["PREFLIGHT"] == steps[sign_in]["env"]["PREFLIGHT"]
    assert report["if"] == "${{ inputs.credential_run && always() && !cancelled() && steps.password-preflight.outcome != 'skipped' }}"
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["credential_run"]["type"] == "boolean" and inputs["credential_run"]["default"] == "false"
    assert "destination" not in inputs
    voice = inputs["voice_consent_probe"]
    assert voice["type"] == "boolean" and voice["default"] == "false"
    assert len(re.findall(r"\$\{\{\s*secrets\b", text)) == 2
    assert text.count("secrets.APP_REVIEW_DEMO_PASSWORD") == 2
    assert steps[transcribe]["if"] == "${{ inputs.credential_run && success() && runner.debug != '1' }}"
    assert steps[sign_in]["if"] == "${{ inputs.credential_run && success() && steps.voice-transcribe.outcome == 'success' && runner.debug != '1' }}"
    assert '"$PRIVATE_DIR/voice.log" 2>/dev/null' in steps[transcribe]["run"]
    assert steps[-1]["if"] == "${{ always() }}"
    assert [step["uses"].split("@", 1)[0] for step in steps if "uses" in step] == [
        "actions/checkout", "actions/setup-node",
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
        "review_voice_probe.py": "voice.py",
    }
    for tree, marker in ((checkout, "selected source revision"), (trusted, "trusted workflow revision")):
        scripts = tree / "ios/scripts"
        scripts.mkdir(parents=True)
        for name in staged_names:
            script = f"# {marker}: {name}\n"
            if name == "review_rehearsal.py":
                script += "import sys\nassert sys.argv[1:] == ['allow-dispatch-origin']\n"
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
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in {
        "xcodebuild": """#!/bin/bash
set -eu
[[ -z "${GITHUB_OUTPUT+x}${GITHUB_ENV+x}${GITHUB_STEP_SUMMARY+x}${GITHUB_PATH+x}${GITHUB_STATE+x}" ]] || exit 2
/bin/mkdir "$PRIVATE_DIR/Rehearsal.xcresult"
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD" >&2
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD" > "$PRIVATE_DIR/Rehearsal.xcresult/private"
printf '%s\\n' "$TEST_RUNNER_REHEARSAL_PASSWORD"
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
exit "$XCODE_STATUS"
""",
        "scan": """#!/bin/bash
set -eu
[[ -n "$TEST_RUNNER_REHEARSAL_PASSWORD" && -f "$PRIVATE_DIR/raw-rehearsal.log" ]] || exit 2
[[ -z "${GITHUB_OUTPUT+x}${GITHUB_ENV+x}${GITHUB_STEP_SUMMARY+x}${GITHUB_PATH+x}${GITHUB_STATE+x}" ]] || exit 2
"$TEST_PYTHON" -c 'import os, stat, sys; sys.exit(stat.S_IMODE(os.stat(sys.argv[1]).st_mode) != 0o600)' \
  "$PRIVATE_DIR/raw-rehearsal.log" || exit 2
if [[ "$PAUSE_AT" == scan ]]; then
  printf 'partial private verdict\\n'
  trap 'printf "terminated\\n" > "$STOPPED"; exit 143' TERM
  : > "$READY"
  while :; do /bin/sleep 0.05; done
fi
printf '%s\\n' "$SCAN_VERDICT"
[[ "$SCAN_VERDICT" == false ]]
""",
        "xcrun": """#!/bin/bash
set -eu
[[ "$1" == simctl && "$3" == synthetic-simulator ]] || exit 2
[[ -z "${TEST_RUNNER_REHEARSAL_PASSWORD+x}" ]] || { printf 'secret environment\\n' >> "$SIM_CALLS"; exit 2; }
if [[ "$2" == delete && "$WRITE_AT_DELETE" == 1 ]]; then
  /bin/mkdir -p "$PRIVATE_DIR/Rehearsal.xcresult"
  printf 'synthetic simulator tail\\n' > "$PRIVATE_DIR/Rehearsal.xcresult/late"
fi
printf '%s\\n' "$2" >> "$SIM_CALLS"
[[ "$2" != delete || "$DELETE_STATUS" == 0 ]]
""",
        "rm": """#!/bin/bash
set -eu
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
        "TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "TEST_PYTHON": sys.executable,
        **{key: str(tmp_path / key) for key in COMMAND_FILES},
        "SIM_CALLS": str(tmp_path / "sim-calls"), "READY": str(tmp_path / "ready"), "STOPPED": str(tmp_path / "stopped"),
        "PAUSE_AT": "", "REWRITE_ON_TERM": "0", "WRITE_AT_DELETE": "0", "REWRITE_ON_FIRST_SWEEP": "0",
        "REWROTE": str(tmp_path / "rewrote"),
        "XCODE_STATUS": "0", "SCAN_VERDICT": "false", "DELETE_STATUS": "0",
    }
    steps = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    sign_in, = (step["run"] for step in steps if step.get("id") == "signin")
    for name in ("xcodebuild", "xcrun"):
        sign_in = sign_in.replace(f"/usr/bin/{name}", shlex.quote(str(tools / name)))
    sign_in = sign_in.replace("/usr/bin/python3", shlex.quote(str(tools / "scan")))
    return env, sign_in, steps[-1]["run"]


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


def assert_credential_cleanup(env, rc, stdout, stderr, *, scan, status, reason="", delete=True):
    assert rc == int((scan, status) != ("false", "passed"))
    assert stdout == f"[rehearsal] password_in_public_output={scan}\n"
    assert stderr == ""
    expected_output = f"password_scan={scan}\n" + (f"password_scan_reason={reason}\n" if reason else "")
    assert Path(env["GITHUB_OUTPUT"]).read_text() == expected_output
    assert not any(Path(env[key]).exists() for key in COMMAND_FILES if key not in {"GITHUB_OUTPUT", "GITHUB_ENV"})
    assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["terminate", "uninstall", "shutdown", "delete"]
    assert list(Path(env["PRIVATE_DIR"]).iterdir()) == []
    if delete:
        assert Path(env["GITHUB_ENV"]).read_text() == "SIMULATOR_ID=\n"
    else:
        assert not Path(env["GITHUB_ENV"]).exists()


@pytest.mark.parametrize(("tool_result", "scan", "status", "reason"), [
    ({}, "false", "passed", ""),
    ({"XCODE_STATUS": "9"}, "false", "failed", ""),
    ({"SCAN_VERDICT": "true"}, "true", "passed", "password_found"),
    ({"SCAN_VERDICT": "unknown raw_log_missing"}, "unknown", "passed", "raw_log_missing"),
    ({"SCAN_VERDICT": "unknown raw_log_unreadable"}, "unknown", "passed", "raw_log_unreadable"),
    ({"SCAN_VERDICT": "unknown scanner_crashed"}, "unknown", "passed", "scanner_crashed"),
    ({"SCAN_VERDICT": "synthetic private line"}, "unknown", "passed", "scanner_crashed"),
    ({"SCAN_VERDICT": "unknown raw_log_missing\n::warning::private"}, "unknown", "passed", "scanner_crashed"),
    ({"DELETE_STATUS": "1"}, "unknown", "failed", "cleanup_overwrote"),
    ({"WRITE_AT_DELETE": "1"}, "false", "passed", ""),
    ({"REWRITE_ON_FIRST_SWEEP": "1"}, "unknown", "passed", "cleanup_overwrote"),
])
def test_credential_step_removes_private_evidence_and_preserves_closed_status(credential_step, tool_result, scan, status, reason):
    env, sign_in, _ = credential_step
    env.update(tool_result)
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, text=True, capture_output=True, timeout=8)
    assert_credential_cleanup(env, run.returncode, run.stdout, run.stderr,
                              scan=scan, status=status, reason=reason, delete=env["DELETE_STATUS"] == "0")


@pytest.mark.parametrize(("signum", "phase", "rewrite"), [
    (sig, stage, False) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) for stage in ("xcodebuild", "scan")
] + [(signal.SIGTERM, "xcodebuild", True)])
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
            # Wait for the stub's last write before checking that nothing survives.
            deadline = time.monotonic() + 4
            while not Path(env["STOPPED"]).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert Path(env["STOPPED"]).read_text() == "terminated\n"
        except BaseException:
            # On failure, stop only the isolated test process group.
            try:
                os.killpg(shell.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    assert_credential_cleanup(env, shell.returncode, stdout, stderr, scan="unknown", status="failed", reason="cleanup_overwrote")


def test_final_cleanup_sweeps_interrupted_run_even_when_simulator_delete_fails(credential_step):
    env, _, final = credential_step
    env.pop("TEST_RUNNER_REHEARSAL_PASSWORD")
    env["DELETE_STATUS"] = "1"
    private = Path(env["PRIVATE_DIR"])
    (private / "Rehearsal.xcresult").mkdir()
    (private / "raw-rehearsal.log").write_text(MARKER)
    (private / "password-verdict").write_text(MARKER)
    run = subprocess.run(["/bin/bash", "-c", final], env=env, text=True, capture_output=True, timeout=8)
    assert (run.returncode, run.stdout, run.stderr) == (1, "", "")
    assert not private.exists()
    assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["terminate", "uninstall", "shutdown", "delete"]


@pytest.mark.parametrize(("sha", "valid"), [
    ("a" * 40, True), ("a" * 39, False), ("A" * 40, False),
    ("a" * 40 + "\n::warning::private", False), ("owner@example.invalid", False), (None, False),
])
def test_dispatch_sha_gate_executes_before_checkout_and_never_echoes_rejected_input(tmp_path, sha, valid):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"source_sha": sha}}))
    output, workflow_env = (tmp_path / name for name in ("output", "env"))
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    run = subprocess.run(
        ["/bin/bash"], input=workflow["jobs"]["rehearsal"]["steps"][0]["run"], text=True, capture_output=True,
        env={**os.environ, "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/heads/master", "RUNNER_DEBUG": "0",
             "GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(workflow_env), "RUNNER_TEMP": str(tmp_path)}, check=False,
    )
    assert run.stdout == ""
    if valid:
        assert run.returncode == 0 and run.stderr == ""
        assert output.read_text() == f"source_sha={sha}\n"
    else:
        assert run.returncode != 0 and run.stderr == "Invalid dispatch SHA\n"
        assert not output.exists()


def test_workflow_shell_blocks_parse_and_executable_inputs_are_guarded():
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["rehearsal"]["steps"]
    assert "refs/heads/master" in steps[0]["run"] and "[0-9a-f]{40}" in steps[0]["run"]
    assert "env" not in steps[0]
    assert steps[1]["with"]["ref"] == "${{ steps.dispatch.outputs.source_sha }}"
    assert "inputs.source_sha" not in WORKFLOW.read_text(encoding="utf-8")
    assert steps[1]["with"]["persist-credentials"] == "false"
    for step in steps:
        if "run" in step:
            subprocess.run(["/bin/bash", "-n"], input=step["run"], text=True, check=True)
