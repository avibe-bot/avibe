"""Public log grammar, synthetic evidence, and the workflow's credential boundary."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import time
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
    r"consent_state_unproven|consent_granted|no_bubble|no_reply|test_issue|test_error|missing_evidence|password_scan_blocked|"
    r"password_field_not_focused|new_conversation_unavailable)"
)
SUMMARY = re.compile(r"\[rehearsal\] overall=(?:passed|failed) failed_step=(?:none|voice_transcribe|" + "|".join(STEPS) + ")")
VOICE_PASS = b"[rehearsal] step=voice_transcribe result=passed http=200 chars=16 words_match=true ms=42 detail=ok\n"
VOICE_LINE = re.compile(
    r"\[rehearsal\] step=voice_transcribe result=(?:passed|failed|skipped) http=(?:0|[1-5][0-9]{2}) "
    r"chars=[0-9]{1,3} words_match=(?:true|false) ms=[0-9]{1,6} detail=[a-z_]+"
)
CANDIDATES = [f"[rehearsal] step={step} result=passed ms=42 detail=ok\n".encode() for step in STEPS]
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
    assert len(lines) == len(STEPS) + 2
    assert VOICE_LINE.fullmatch(lines[0])
    for step, line in zip(STEPS, lines[1:-1], strict=True):
        assert LINE.fullmatch(line)
        assert f" step={step} " in line
    assert SUMMARY.fullmatch(lines[-1])
    return rc, lines[1:]


@pytest.mark.parametrize("detail", ("unavailable", "consent_state_unproven", "consent_granted"))
def test_pass_and_optional_voice_skip(tmp_path, detail):
    rows = CANDIDATES.copy()
    index = STEPS.index("voice_consent")
    rows[index] = rows[index].replace(b"passed ms=42 detail=ok", f"skipped ms=42 detail={detail}".encode())
    rc, lines = _run_report(tmp_path, b"unrelated private lines\n" + b"\n".join(POISONS) + b"\n" + b"".join(rows))
    assert rc == 0
    assert lines[-1] == "[rehearsal] overall=passed failed_step=none"
    assert lines[index] == f"[rehearsal] step=voice_consent result=skipped ms=42 detail={detail}"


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
    index = STEPS.index("agent_reply")
    rows[index] = rows[index].replace(b"passed ms=42 detail=ok", b"failed ms=90000 detail=no_reply")
    rc, lines = _run_report(tmp_path, b"".join(rows))
    assert rc == 1
    assert lines[index] == "[rehearsal] step=agent_reply result=failed ms=90000 detail=no_reply"
    assert all(line.endswith("result=skipped ms=0 detail=after_failure") for line in lines[index + 1:-1])
    assert lines[-1] == "[rehearsal] overall=failed failed_step=agent_reply"


@pytest.mark.parametrize(("contents", "status", "step", "detail"), [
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


@pytest.mark.parametrize("field", (b"step", b"result", b"http", b"chars", b"words_match", b"ms", b"detail", b"suffix"))
@pytest.mark.parametrize("poison", POISONS)
def test_voice_report_reconstructs_without_echoing_poison(tmp_path, field, poison):
    bad = (VOICE_PASS.rstrip(b"\n") + b" " + poison + b"\n" if field == b"suffix" else
           re.sub(rb"(?<= " + field + rb"=)[a-z0-9_]+", lambda _: poison, VOICE_PASS))
    (tmp_path / "voice.log").write_bytes(bad)
    candidate, rc = rehearsal.render_report(tmp_path, "success", "success", "passed", "false")
    assert rc == 1
    assert candidate.splitlines()[0] == (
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
    assert rehearsal.read_voice(log) == ("failed", 0, 0, "false", 0, "missing_evidence")


@pytest.mark.parametrize(("preflight", "voice_status", "detail"), [
    ("failure", "skipped", b"preflight_blocked"), ("success", "failure", b"missing_evidence"),
])
def test_preflight_and_auth_failure_publish_only_fixed_rows(tmp_path, preflight, voice_status, detail):
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(
        b"[rehearsal] step=voice_transcribe result=failed http=403 chars=0 words_match=false ms=2 detail=interaction_required\n"
    )
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), preflight, voice_status, ""],
                            capture_output=True, check=False)
    assert (report.returncode, report.stderr) == (1, b"")
    voice, *ui, summary = report.stdout.splitlines()
    assert voice == b"[rehearsal] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=0 detail=" + detail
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
    assert lines[0].endswith("detail=password_scan_blocked")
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


def test_preflight_requires_success_and_expected_failure_receipts(tmp_path):
    log = tmp_path / "preflight.log"
    public = b"[rehearsal] password_preflight=clean\n"
    assert rehearsal.preflight(tmp_path, MARKER, "passed", "passed", public) == "incomplete"
    log.write_bytes(rehearsal.RECEIPT + b"\n")
    assert rehearsal.preflight(tmp_path, MARKER, "passed", "passed", b"") == "incomplete"
    assert rehearsal.preflight(tmp_path, MARKER, "failed", "passed", public) == "incomplete"
    assert rehearsal.preflight(tmp_path, MARKER, "failed", "failed", public) == "incomplete"
    with log.open("ab") as out:
        out.write(rehearsal.EXPECTED_FAILURE + b"\n")
    assert rehearsal.preflight(tmp_path, MARKER, "failed", "failed", public) == "clean"
    assert rehearsal.preflight(tmp_path, "a" * 36, "failed", "failed", public) == "incomplete"


@pytest.mark.parametrize(("password", "scan"), [(MARKER, b"false"), ("42", b"true"), ("", b"unknown")])
def test_credential_report_publishes_only_the_scanned_candidate(tmp_path, password, scan):
    (tmp_path / "raw-rehearsal.log").write_bytes(MARKER.encode() + b"\n" + b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "scan-password", str(tmp_path), "passed"],
                            env={"TEST_RUNNER_REHEARSAL_PASSWORD": password}, capture_output=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (int(scan != b"false"), scan + b"\n", b"")
    candidate = tmp_path / "public-report.log"
    report = subprocess.run([sys.executable, "-I", str(SCRIPT), "report", str(tmp_path), "success", "success", scan.decode()],
                            capture_output=True, check=False)
    assert report.stderr == b""
    if scan == b"false":
        assert report.returncode == 0 and candidate.read_bytes() == report.stdout
        assert all(line in report.stdout for line in CANDIDATES)
    else:
        assert report.returncode == 1 and not candidate.exists()
        assert b"detail=password_scan_blocked" in report.stdout
        assert b"42" not in report.stdout
    assert MARKER.encode() not in report.stdout


@pytest.mark.parametrize(("device", "geometry", "password", "scan", "published"), [
    ("ipad-a16", b"[rehearsal] screen_w=390 screen_h=844\n", MARKER, b"false", b"390 screen_h=844"),
    ("ipad-a16", b"", MARKER, b"false", b"0 screen_h=0"),
    ("ipad-a16", b"[rehearsal] screen_w=390 screen_h=844 PRIVATE\n", MARKER, b"false", b"0 screen_h=0"),
    ("ipad-a16", b"[rehearsal] screen_w=390 screen_h=4097\n", MARKER, b"false", b"0 screen_h=0"),
    ("ipad-a16", b"[rehearsal] screen_w=390 screen_h=844\n", "844", b"true", b"0 screen_h=0"),
    ("iphone-17e", b"", MARKER, b"false", None),
])
def test_ipad_geometry_is_closed_and_part_of_scanned_report(tmp_path, device, geometry, password, scan, published):
    (tmp_path / "raw-rehearsal.log").write_bytes(geometry + b"".join(CANDIDATES))
    (tmp_path / "voice.log").write_bytes(VOICE_PASS)
    env = {"REHEARSAL_DEVICE": device}
    args = [sys.executable, "-I", str(SCRIPT)]
    result = subprocess.run([*args, "scan-password", str(tmp_path), "passed"],
                            env={**env, "TEST_RUNNER_REHEARSAL_PASSWORD": password}, capture_output=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (int(scan != b"false"), scan + b"\n", b"")
    report = subprocess.run([*args, "report", str(tmp_path), "success", "success", scan.decode()],
                            env=env, capture_output=True, check=False)
    assert report.stderr == b"" and b"PRIVATE" not in report.stdout
    geometry_lines = [line for line in report.stdout.splitlines() if b"screen_w=" in line]
    assert geometry_lines == ([b"[rehearsal] screen_w=" + published] if published else [])
    if not geometry and device == "ipad-a16":
        assert b"overall=failed failed_step=screen_geometry" in report.stdout
        assert all(line in report.stdout for line in CANDIDATES)
    assert report.returncode == int(published == b"0 screen_h=0")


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
    assert steps[transcribe]["env"] == {"REHEARSAL_VOICE_PASSWORD": "${{ secrets.APP_REVIEW_DEMO_PASSWORD }}"}
    assert steps[sign_in]["env"] == {
        "TEST_RUNNER_REHEARSAL_PASSWORD": "${{ secrets.APP_REVIEW_DEMO_PASSWORD }}",
        "TEST_RUNNER_REHEARSAL_VOICE_CONSENT_PROBE": "${{ inputs.voice_consent_probe }}",
        "TEST_RUNNER_REHEARSAL_VOICE_CONSENT_STATE": "${{ steps.voice-transcribe.outputs.consent_state }}",
    }
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["credential_run"]["type"] == "boolean" and inputs["credential_run"]["default"] == "false"
    assert "destination" not in inputs and inputs["device"] == {
        "description": "Pinned rehearsal destination", "type": "choice", "required": "true",
        "default": "iphone-17e", "options": ["iphone-17e", "ipad-a16"],
    }
    voice = inputs["voice_consent_probe"]
    assert voice["type"] == "boolean" and voice["default"] == "false"
    assert len(re.findall(r"\$\{\{\s*secrets\b", text)) == 2
    assert text.count("APP_REVIEW_DEMO_PASSWORD") == 2
    for i, name in ((transcribe, "REHEARSAL_VOICE_PASSWORD"), (sign_in, "TEST_RUNNER_REHEARSAL_PASSWORD")):
        assert all(name not in str(step) for j, step in enumerate(steps) if j != i)
        assert "inputs.credential_run && success()" in steps[i]["if"]
        assert "steps.password-preflight.outcome == 'success'" in steps[i]["if"]
        assert "runner.debug != '1'" in steps[i]["if"]
    assert "steps.voice-transcribe.outcome == 'success'" in steps[sign_in]["if"]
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
        "select_simulator.py": private.with_suffix(".simulator.py"),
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
    [[ "$7" == ios/AvibeSheetFixture/SheetFixtureApp.swift ]]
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


SIMULATOR_UUID = "12345678-aaaa-0000-bbbb-123456789abc"
SIMULATOR_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"


def stage_selector(private, xcrun):
    helper = SCRIPT.with_name("select_simulator.py").read_text()
    private.with_suffix(".simulator.py").write_text(helper.replace('"/usr/bin/xcrun"', repr(str(xcrun))))


@pytest.mark.parametrize(("token", "model", "fault", "calls"), [
    ("iphone-17e", "iPhone 17e", "", ["shutdown", "erase", "bootstatus"]),
    ("ipad-a16", "iPad (A16)", "", ["shutdown", "erase", "bootstatus"]),
    ("ipad-a16", "iPad (A16)", "unavailable", []),
    ("ipad-a16", "iPad (A16)", "erase", ["shutdown", "erase", "shutdown", "erase"]),
    ("ipad-a16", "iPad (A16)", "transient-erase", ["shutdown", "erase", "shutdown", "erase", "bootstatus"]),
    ("ipad-a16", "iPad (A16)", "bootstatus", ["shutdown", "erase", "bootstatus"]),
])
def test_simulator_step_uses_only_pinned_inventory_and_registers_before_erase(tmp_path, token, model, fault, calls):
    private = tmp_path / "private"
    private.mkdir()
    xcrun = tmp_path / "xcrun"
    xcrun.write_text('''#!/bin/bash
set -eu
[[ "$1" == simctl ]] || exit 2
if [[ "$2" == list ]]; then
  /bin/cat "$INVENTORY/$3.json"
  exit
fi
[[ "$3" == "$EXPECTED_UUID" && "$(< "$GITHUB_ENV")" == "SIMULATOR_ID=$EXPECTED_UUID" ]] || exit 2
[[ "$2" != bootstatus || "$4" == -b ]] || exit 2
printf '%s\\n' "$2" >> "$SIM_CALLS"
if [[ "$FAULT:$2" == transient-erase:erase ]]; then
  if [[ ! -e "$FIRST_ERASE" ]]; then
    /bin/date +%s > "$FIRST_ERASE"
    exit 1
  fi
  [[ $(/bin/date +%s) -ge $(($(< "$FIRST_ERASE") + 4)) ]] || exit 1
fi
[[ "$2" != "$FAULT" ]]
''')
    xcrun.chmod(0o700)
    stage_selector(private, xcrun)
    (tmp_path / "devicetypes.json").write_text(json.dumps({"devicetypes": [{"name": model, "identifier": "approved"}]}))
    same_name = {"name": model, "isAvailable": True, "deviceTypeIdentifier": "approved", "udid": SIMULATOR_UUID}
    fallback = {**same_name, "udid": "00000000-0000-0000-0000-000000000001"}
    (tmp_path / "devices.json").write_text(json.dumps({"devices": {
        "other-runtime": [fallback],
        SIMULATOR_RUNTIME: [{**fallback, "name": "lookalike"}, {**fallback, "deviceTypeIdentifier": "wrong"},
                            {**fallback, "isAvailable": False},
                            {**same_name, "isAvailable": fault != "unavailable"}],
    }}))
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    block = next(step["run"] for step in steps if step.get("id") == "simulator")
    block = block.replace("/usr/bin/python3", shlex.quote(sys.executable)).replace("/usr/bin/xcrun", shlex.quote(str(xcrun)))
    log, github_env = tmp_path / "calls", tmp_path / "env"
    result = subprocess.run(["/bin/bash", "-c", block], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "INVENTORY": str(tmp_path), "FAULT": fault,
        "REHEARSAL_DEVICE": token, "GITHUB_ENV": str(github_env), "SIM_CALLS": str(log), "EXPECTED_UUID": SIMULATOR_UUID,
        "FIRST_ERASE": str(tmp_path / "first-erase"),
    })
    expected = {"unavailable": "unavailable", "erase": "erase_failed", "bootstatus": "boot_failed"}
    failure = expected.get(fault)
    output = f"[rehearsal] device={token}\n" + (f"[rehearsal] simulator={failure}\n" if failure else "")
    assert (result.returncode, result.stdout.decode(), result.stderr) == (bool(failure), output, b"")
    assert (log.read_text().splitlines() if log.exists() else []) == calls
    assert github_env.exists() == bool(calls)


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
[[ "$TEST_RUNNER_REHEARSAL_DEVICE" == "$REHEARSAL_DEVICE" ]] || exit 2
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
[[ "$1" == simctl && "$3" == "$SIMULATOR_ID" ]] || exit 2
[[ -z "${TEST_RUNNER_REHEARSAL_PASSWORD+x}" ]] || { printf 'secret environment\\n' >> "$SIM_CALLS"; exit 2; }
if [[ "$2" == erase && "$WRITE_AT_CLEANUP" == 1 ]]; then
  /bin/mkdir -p "$PRIVATE_DIR/Rehearsal.xcresult"
  printf 'synthetic simulator tail\\n' > "$PRIVATE_DIR/Rehearsal.xcresult/late"
fi
printf '%s\\n' "$2" >> "$SIM_CALLS"
if [[ "$PAUSE_AT" == simctl ]]; then
  printf '%s\\n' "$$" > "$READY"
  exec /bin/sleep 60
fi
[[ "$2" != erase || "$ERASE_STATUS" == 0 ]]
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
        "PATH": f"{tools}:/usr/bin:/bin", "PRIVATE_DIR": str(private), "SIMULATOR_ID": SIMULATOR_UUID,
        "REHEARSAL_DEVICE": "iphone-17e",
        "TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "TEST_PYTHON": sys.executable,
        **{key: str(tmp_path / key) for key in COMMAND_FILES},
        "SIM_CALLS": str(tmp_path / "sim-calls"), "READY": str(tmp_path / "ready"), "STOPPED": str(tmp_path / "stopped"),
        "PAUSE_AT": "", "REWRITE_ON_TERM": "0", "WRITE_AT_CLEANUP": "0", "REWRITE_ON_FIRST_SWEEP": "0",
        "REWROTE": str(tmp_path / "rewrote"),
        "XCODE_STATUS": "0", "SCAN_VERDICT": "false", "ERASE_STATUS": "0",
    }
    steps = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    sign_in, = (step["run"] for step in steps if step.get("id") == "signin")
    stage_selector(private, tools / "xcrun")
    sign_in = sign_in.replace("/usr/bin/xcodebuild", shlex.quote(str(tools / "xcodebuild")))
    sign_in = sign_in.replace('/usr/bin/python3 -I "$PRIVATE_DIR/report.py"', shlex.quote(str(tools / "scan")))
    python = shlex.quote(sys.executable)
    return env, sign_in.replace("/usr/bin/python3", python), steps[-1]["run"].replace("/usr/bin/python3", python)


@pytest.mark.parametrize(("credential_run", "missing_receipt", "poison_public"), [
    ("false", False, False), ("true", False, False), ("false", True, False), ("false", False, True),
])
def test_preflight_shell_publishes_only_checked_text(tmp_path, credential_run, missing_receipt, poison_public):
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
if [ "$MISSING_RECEIPT" = 1 ]; then
  printf '[rehearsal] synthetic_input=received\\n' >&2
  exit 0
fi
printf '[rehearsal] synthetic_input=received\\n'
if [ "$TEST_RUNNER_REHEARSAL_PREFLIGHT_EXPECT_FAILURE" = 1 ]; then
  printf '[rehearsal] synthetic_case=expected_failure\\n'
  exit 1
fi
''')
    xcode.chmod(0o700)
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    block = next(step["run"] for step in steps if step.get("id") == "password-preflight")
    block = block.replace("/usr/bin/python3", shlex.quote(sys.executable)).replace("/usr/bin/xcodebuild", shlex.quote(str(xcode)))
    if poison_public:
        # Deliberately mutate only the would-be public output at the scan boundary.
        assert '"$public" |' in block
        block = block.replace('"$public" |', '"$marker" |')
    result = subprocess.run(["/bin/bash", "-c", block], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "PRIVATE_DIR": str(private), "SIMULATOR_ID": "synthetic-simulator",
        "CREDENTIAL_RUN": credential_run, "MISSING_RECEIPT": str(int(missing_receipt)),
        **{key: str(tmp_path / key) for key in COMMAND_FILES},
    })
    marker = (private / "stub-private").read_bytes().strip()
    assert marker not in result.stdout and result.stderr == b""
    assert not any((tmp_path / key).exists() for key in COMMAND_FILES)
    assert not (private / "Preflight.xcresult").exists() and not (private / "preflight.log").exists()
    if poison_public or missing_receipt:
        verdict = b"marker_found" if poison_public else b"incomplete"
        assert (result.returncode, result.stdout) == (1, b"[rehearsal] password_preflight=" + verdict + b"\n")
    else:
        prefix = b"[rehearsal] synthetic_positive_control=detected\n" if credential_run == "false" else b""
        assert (result.returncode, result.stdout) == (0, prefix + b"[rehearsal] password_preflight=clean\n")


def assert_credential_cleanup(env, rc, stdout, stderr, *, scan, status, erased=True, simulator_calls=None):
    assert rc == int((scan, status) != ("false", "passed"))
    assert stdout == f"[rehearsal] password_in_public_output={scan}\n"
    assert stderr == ""
    assert Path(env["GITHUB_OUTPUT"]).read_text() == f"password_scan={scan}\n"
    assert not any(Path(env[key]).exists() for key in COMMAND_FILES if key not in {"GITHUB_OUTPUT", "GITHUB_ENV"})
    calls = Path(env["SIM_CALLS"])
    if simulator_calls is None:
        simulator_calls = ["shutdown", "erase"] * (1 if erased else 2)
    assert (calls.read_text().splitlines() if calls.exists() else []) == simulator_calls
    assert not list(Path(env["PRIVATE_DIR"]).iterdir())
    if erased:
        assert Path(env["GITHUB_ENV"]).read_text() == "SIMULATOR_ID=\n"
    else:
        assert not Path(env["GITHUB_ENV"]).exists()


@pytest.mark.parametrize(("tool_result", "scan", "status"), [
    ({}, "false", "passed"),
    ({"XCODE_STATUS": "9"}, "false", "failed"),
    ({"SCAN_VERDICT": "true"}, "true", "passed"),
    ({"SCAN_VERDICT": "synthetic private line"}, "unknown", "passed"),
    ({"ERASE_STATUS": "1"}, "unknown", "failed"),
    ({"WRITE_AT_CLEANUP": "1"}, "false", "passed"),
    ({"REWRITE_ON_FIRST_SWEEP": "1"}, "unknown", "passed"),
])
def test_credential_step_removes_private_evidence_and_preserves_closed_status(credential_step, tool_result, scan, status):
    env, sign_in, _ = credential_step
    env.update(tool_result)
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, text=True, capture_output=True, timeout=8)
    assert_credential_cleanup(env, run.returncode, run.stdout, run.stderr,
                              scan=scan, status=status, erased=env["ERASE_STATUS"] == "0")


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
    assert_credential_cleanup(env, shell.returncode, stdout, stderr, scan="unknown", status="failed",
                              erased=False, simulator_calls=[])


def test_final_cleanup_sweeps_interrupted_run_even_when_simulator_erase_fails(credential_step):
    env, _, final = credential_step
    env.pop("TEST_RUNNER_REHEARSAL_PASSWORD")
    env["ERASE_STATUS"] = "1"
    private = Path(env["PRIVATE_DIR"])
    (private / "Rehearsal.xcresult").mkdir()
    (private / "raw-rehearsal.log").write_text(MARKER)
    (private / "password-verdict").write_text(MARKER)
    run = subprocess.run(["/bin/bash", "-c", final], env=env, text=True, capture_output=True, timeout=8)
    assert (run.returncode, run.stdout, run.stderr) == (1, "[rehearsal] simulator=erase_failed\n", "")
    assert not private.exists()
    assert not private.with_suffix(".simulator.py").exists()
    assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["shutdown", "erase"] * 2


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("phase", ["signin", "final"])
def test_erase_cancellation_reaps_simctl_after_early_evidence_sweep(credential_step, signum, phase):
    env, sign_in, final = credential_step
    env["PAUSE_AT"] = "simctl"
    private = Path(env["PRIVATE_DIR"])
    selector = private.with_suffix(".simulator.py")
    (private / "voice.log").write_text(MARKER)
    if phase == "final":
        env.pop("TEST_RUNNER_REHEARSAL_PASSWORD")
        (private / "raw-rehearsal.log").write_text(MARKER)
        (private / "Rehearsal.xcresult").mkdir()
    with subprocess.Popen(["/bin/bash", "-c", sign_in if phase == "signin" else final], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True) as shell:
        simctl_pid = None
        try:
            deadline = time.monotonic() + 4
            ready = Path(env["READY"])
            while not ready.exists() and shell.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            simctl_pid = int(ready.read_text())
            if phase == "final":
                assert not private.exists()
            else:
                assert not any((private / name).exists() for name in ("raw-rehearsal.log", "Rehearsal.xcresult", "voice.log"))
            # GitHub signals the step entry process first; the detached child never sees this directly.
            shell.send_signal(signum)
            stdout, stderr = shell.communicate(timeout=5)
            with pytest.raises(ProcessLookupError):
                os.kill(simctl_pid, 0)
        finally:
            if shell.poll() is None:
                os.killpg(shell.pid, signal.SIGKILL)
            if simctl_pid is not None:
                try:
                    os.killpg(simctl_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    if phase == "signin":
        assert_credential_cleanup(env, shell.returncode, stdout, stderr, scan="unknown", status="failed",
                                  erased=False, simulator_calls=["shutdown"])
    else:
        assert (shell.returncode, stdout, stderr) == (1, "", "")
        assert not private.exists() and not selector.exists()
        assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["shutdown"]


@pytest.mark.parametrize(("sha", "valid"), [
    ("a" * 40, True), ("a" * 39, False), ("A" * 40, False),
    ("a" * 40 + "\n::warning::private", False), ("owner@example.invalid", False), (None, False),
])
def test_dispatch_sha_gate_executes_before_checkout_and_never_echoes_rejected_input(tmp_path, sha, valid):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"source_sha": sha}}))
    output, workflow_env = (tmp_path / name for name in ("output", "env"))
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    script = workflow["jobs"]["rehearsal"]["steps"][0]["run"].replace("/usr/bin/python3", shlex.quote(sys.executable))
    run = subprocess.run(
        ["/bin/bash"], input=script, text=True, capture_output=True,
        env={**os.environ, "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/heads/master", "RUNNER_DEBUG": "0",
             "GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(workflow_env), "RUNNER_TEMP": str(tmp_path)}, check=False,
    )
    assert run.stdout == ""
    if valid:
        assert run.returncode == 0 and run.stderr == ""
        assert output.read_text() == f"source_sha={sha}\n"
        assert workflow_env.read_text().splitlines()[0] == "REHEARSAL_DEVICE=iphone-17e"
    else:
        assert run.returncode != 0 and run.stderr == "Invalid dispatch SHA\n"
        assert not output.exists()


@pytest.mark.parametrize(("device", "valid"), [("ipad-a16", True), ("iphone-18-pro-max", False),
                                               ("ipad-a16\n::warning::private", False), (None, False)])
def test_dispatch_rejects_non_allowlisted_device_before_checkout(tmp_path, device, valid):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"source_sha": "a" * 40, "device": device}}))
    output, workflow_env = (tmp_path / name for name in ("output", "env"))
    steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    block = steps[0]["run"].replace("/usr/bin/python3", shlex.quote(sys.executable))
    run = subprocess.run(["/bin/bash", "-c", block], capture_output=True, timeout=8, env={
        "PATH": "/usr/bin:/bin", "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/heads/master",
        "GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(workflow_env), "RUNNER_TEMP": str(tmp_path),
    })
    assert (run.returncode, run.stdout, run.stderr) == (not valid, b"", b"" if valid else b"Invalid rehearsal device\n")
    assert output.exists() == workflow_env.exists() == valid
    if valid:
        assert workflow_env.read_text().splitlines()[0] == "REHEARSAL_DEVICE=ipad-a16"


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
