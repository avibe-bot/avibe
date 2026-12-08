"""Public log grammar, synthetic evidence, and the workflow's credential boundary."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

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
    "signin_password", "list_instance", "open_instance", "inbox_all", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
LINE = re.compile(
    r"\[rehearsal\] step=(?:" + "|".join(STEPS) + r") result=(?:passed|failed|skipped) ms=[0-9]{1,6} "
    r"detail=(?:ok|unavailable|after_failure|config|not_hittable|not_signed_in|not_found|wrong_landing|"
    r"consent_state_unproven|no_bubble|no_reply|test_issue|test_error|missing_evidence|preflight_blocked)"
)
SUMMARY = re.compile(r"\[rehearsal\] overall=(?:passed|failed) failed_step=(?:none|" + "|".join(STEPS) + ")")
CANDIDATES = [f"[rehearsal] step={step} result=passed ms=42 detail=ok\n".encode() for step in STEPS]
POISONS = (
    b"canary@example.invalid", b"https://secret.invalid/path", b"private-message-title", b"ses_ABC123",
    b"pass-word!", b"\x1b[31m\r\x00", "１２３".encode(), b"9" * 4096,
)
MARKER = b"1234567890abcdef1234567890abcdef"


def _run_report(tmp_path, contents, status="passed"):
    log = tmp_path / "private.log"
    if contents is not None:
        log.write_bytes(contents)
    ran = subprocess.run([sys.executable, str(SCRIPT), "report", str(log), status], capture_output=True, check=False)
    assert ran.stderr == b""
    lines = ran.stdout.decode("ascii").splitlines()
    assert len(lines) == len(STEPS) + 1
    for step, line in zip(STEPS, lines[:-1], strict=True):
        assert LINE.fullmatch(line)
        assert f" step={step} " in line
    assert SUMMARY.fullmatch(lines[-1])
    return ran.returncode, lines


@pytest.mark.parametrize("detail", ("unavailable", "consent_state_unproven"))
def test_pass_and_optional_voice_skip(tmp_path, detail):
    rows = CANDIDATES.copy()
    rows[7] = rows[7].replace(b"passed ms=42 detail=ok", f"skipped ms=42 detail={detail}".encode())
    rc, lines = _run_report(tmp_path, b"unrelated private lines\n" + b"\n".join(POISONS) + b"\n" + b"".join(rows))
    assert rc == 0
    assert lines[-1] == "[rehearsal] overall=passed failed_step=none"
    assert lines[7] == f"[rehearsal] step=voice_consent result=skipped ms=42 detail={detail}"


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
    assert all(line.endswith("result=skipped ms=0 detail=after_failure") for line in lines[1:-1])


def test_records_preserve_first_failure_and_do_not_allow_progress_after_it(tmp_path):
    rows = CANDIDATES.copy()
    rows[6] = rows[6].replace(b"passed ms=42 detail=ok", b"failed ms=90000 detail=no_reply")
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[6] == "[rehearsal] step=agent_reply result=failed ms=90000 detail=no_reply"
    assert all(line.endswith("result=skipped ms=0 detail=after_failure") for line in lines[7:-1])
    assert lines[-1] == "[rehearsal] overall=failed failed_step=agent_reply"


@pytest.mark.parametrize(("contents", "status", "step", "detail"), [
    (None, "blocked", "signin_password", "preflight_blocked"),
    (None, "failed", "signin_password", "test_error"),
    (b"".join(CANDIDATES), "failed", "delete_account_entry", "test_error"),
    (b"".join(CANDIDATES + CANDIDATES[:1]), "passed", "delete_account_entry", "missing_evidence"),
    (b"".join(CANDIDATES)[:-1], "passed", "delete_account_entry", "missing_evidence"),
    (b"\x00\r" + b"".join(CANDIDATES), "passed", "signin_password", "missing_evidence"),
    (b"\x00" * 4096 + b"".join(CANDIDATES), "passed", "signin_password", "missing_evidence"),
    (CANDIDATES[0].replace(b"detail=ok", b"detail=no_reply"), "passed", "signin_password", "missing_evidence"),
])
def test_fail_closed_on_incomplete_or_inconsistent_evidence(tmp_path, contents, status, step, detail):
    rc, lines = _run_report(tmp_path, contents, status)
    assert rc == 1
    assert f"[rehearsal] step={step} result=failed ms=0 detail={detail}" in lines
    assert lines[-1].endswith(f"overall=failed failed_step={step}")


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


@pytest.fixture
def preflight_files(tmp_path):
    bundle = tmp_path / "Preflight.xcresult"
    data = bundle / "Data" / "blob"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"\x00binary data")
    (bundle / "Info.plist").write_bytes(plistlib.dumps({"version": {"major": 3}}))
    (tmp_path / "preflight.log").write_bytes(b"[rehearsal] synthetic_input=received\n")
    export = {
        "testIdentifier": "ReviewRehearsalUITests/testPasswordPreflight()",
        "testRuns": [{"activities": [{"title": "Run test", "childActivities": [
            {"title": "Type '[redacted]' into \"Password\" SecureTextField"},
        ]}]}],
    }
    (tmp_path / "preflight-activities.json").write_text(json.dumps(export))
    return tmp_path


def test_preflight_requires_complete_synthetic_run(preflight_files):
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "clean"
    assert rehearsal.preflight(preflight_files, MARKER, "failed") == "incomplete"
    (preflight_files / "preflight.log").write_bytes(b"irrelevant\n")
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "incomplete"


@pytest.mark.parametrize(("file", "encoding"), [
    ("preflight.log", "ascii"), ("preflight-activities.json", "ascii"),
    ("Preflight.xcresult/Data/blob", "ascii"), ("Preflight.xcresult/Data/blob", "utf-16-le"),
    ("Preflight.xcresult/Info.plist", "utf-16-be"),
])
def test_preflight_blocks_marker_in_raw_export_or_binary_bundle(preflight_files, file, encoding):
    with (preflight_files / file).open("wb") as stream:
        stream.write(b"\0" * ((1024 * 1024) - 12) + MARKER.decode().encode(encoding))
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "marker_found"


@pytest.mark.parametrize("file", ["preflight.log", "preflight-activities.json", "Preflight.xcresult/Data/blob"])
def test_preflight_blocks_missing_evidence_and_unreadable_files(preflight_files, file):
    path = preflight_files / file
    path.unlink()
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "incomplete"
    path.mkdir()
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "incomplete"


@pytest.mark.parametrize("bad", [
    {}, {"testActivities": [], "metadata": {"unexpected": True}},
    {"testIdentifier": "AnotherTest/testPasswordPreflight()", "testRuns": [
        {"activities": [{"title": "Type 'redacted' into SecureTextField"}]},
    ]},
    {"testIdentifier": "ReviewRehearsalUITests/testPasswordPreflight()", "testRuns": [
        {"activities": [{"title": "Tap SecureTextField"}]},
    ]},
])
def test_preflight_requires_selected_test_and_secure_typing_activity(preflight_files, bad):
    (preflight_files / "preflight-activities.json").write_text(json.dumps(bad))
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "incomplete"


def test_preflight_scans_decoded_json_strings(preflight_files):
    export = preflight_files / "preflight-activities.json"
    escaped = MARKER.decode()[:10] + r"\u0061" + MARKER.decode()[11:]
    export.write_text(export.read_text().replace("[redacted]", escaped))
    assert MARKER not in export.read_bytes()
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "marker_found"


@pytest.mark.parametrize("file", ["Preflight.xcresult/Info.plist", "Preflight.xcresult/Data/blob"])
def test_preflight_rejects_empty_bundle_evidence(preflight_files, file):
    (preflight_files / file).write_bytes(b"")
    assert rehearsal.preflight(preflight_files, MARKER, "passed") == "incomplete"


def test_workflow_secret_environment_and_no_media_or_upload():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert not re.search(r"upload-artifact|screenshot|attach|recordVideo", text, re.I)
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert list(workflow["on"]) == ["workflow_dispatch"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "env" not in workflow["jobs"]["rehearsal"]
    job = workflow["jobs"]["rehearsal"]
    assert job["environment"] == "ios-review-rehearsal"
    steps = job["steps"]
    release, = (i for i, step in enumerate(steps) if "prove it excludes" in step.get("name", ""))
    preflight, = (i for i, step in enumerate(steps) if step.get("id") == "password-preflight")
    sign_in, = (i for i, step in enumerate(steps) if step.get("id") == "signin")
    assert release < preflight < sign_in
    assert steps[sign_in]["env"] == {
        "TEST_RUNNER_REHEARSAL_PASSWORD": "${{ secrets.APP_REVIEW_DEMO_PASSWORD }}",
        "TEST_RUNNER_REHEARSAL_VOICE_CONSENT_PROBE": "${{ inputs.voice_consent_probe }}",
    }
    voice = workflow["on"]["workflow_dispatch"]["inputs"]["voice_consent_probe"]
    assert voice["type"] == "boolean" and voice["default"] == "false"
    assert len(re.findall(r"\$\{\{\s*secrets\b", text)) == 1
    assert text.count("APP_REVIEW_DEMO_PASSWORD") == 1
    assert all("TEST_RUNNER_REHEARSAL_PASSWORD" not in str(step) for i, step in enumerate(steps) if i != sign_in)
    assert "steps.password-preflight.outcome == 'success'" in steps[sign_in]["if"]
    assert "report.py" not in steps[sign_in]["run"]
    assert "raw-rehearsal.log\" 2>&1" in steps[sign_in]["run"]
    assert steps[-1]["if"] == "${{ always() }}"
    assert 'rm -rf -- "$PRIVATE_DIR"' in steps[-1]["run"]
    assert 'simctl delete "$SIMULATOR_ID"' in steps[-1]["run"]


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
    assert "merge-base --is-ancestor" in steps[2]["run"]
    for step in steps:
        if "run" in step:
            subprocess.run(["/bin/bash", "-n"], input=step["run"], text=True, check=True)
