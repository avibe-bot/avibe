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
import zlib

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
POISONS = (
    b"canary@example.invalid", b"https://secret.invalid/path", b"private-message-title", b"ses_ABC123",
    b"pass-word!", b"\x1b[31m\r\x00", "１２３".encode(), b"9" * 4096,
)
MARKER = "Aa9!_-a1234567890abcdef1234567890abcdef-xy"


def _run_report(tmp_path, contents, status="passed", *, preflight="success", voice_status="success", voice=VOICE_PASS,
                password_scan="false"):
    if contents is not None:
        (tmp_path / "safe-rehearsal.log").write_bytes(contents)
    if voice is not None:
        (tmp_path / "voice.log").write_bytes(voice)
    ran = subprocess.run(
        [sys.executable, str(SCRIPT), "report", str(tmp_path), preflight, voice_status, status, password_scan],
        capture_output=True, check=False,
    )
    assert ran.stderr == b""
    lines = ran.stdout.decode("ascii").splitlines()
    assert len(lines) == len(STEPS) + 2
    assert VOICE_LINE.fullmatch(lines[0])
    for step, line in zip(STEPS, lines[1:-1], strict=True):
        assert LINE.fullmatch(line)
        assert f" step={step} " in line
    assert SUMMARY.fullmatch(lines[-1])
    return ran.returncode, lines[1:]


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
def test_voice_report_reconstructs_without_echoing_poison(tmp_path, field, poison, capsys):
    bad = (VOICE_PASS.rstrip(b"\n") + b" " + poison + b"\n" if field == b"suffix" else
           re.sub(rb"(?<= " + field + rb"=)[a-z0-9_]+", lambda _: poison, VOICE_PASS))
    (tmp_path / "voice.log").write_bytes(bad)
    assert rehearsal.report(tmp_path, "success", "success", "passed", "false") == 1
    out = capsys.readouterr()
    assert out.err == ""
    assert out.out.splitlines()[0] == (
        "[rehearsal] step=voice_transcribe result=failed http=0 chars=0 words_match=false ms=0 detail=missing_evidence"
    )
    assert out.out.splitlines()[-1] == "[rehearsal] overall=failed failed_step=voice_transcribe"


@pytest.mark.parametrize("bad", [
    None, VOICE_PASS * 2, VOICE_PASS[:-1], VOICE_PASS.replace(b"chars=16", b"chars=1000"),
    VOICE_PASS.replace(b"chars=16", b"chars=0"), VOICE_PASS.replace(b"http=200", b"http=403"),
    VOICE_PASS.replace(b"result=passed", b"result=skipped"), VOICE_PASS.replace(b"words_match=true", b"words_match=false"),
])
def test_voice_evidence_is_complete_unique_and_consistent(tmp_path, bad):
    log = tmp_path / "voice.log"
    if bad is not None:
        log.write_bytes(bad)
    assert rehearsal.read_voice(log, "success", "success") == ("failed", 0, 0, "false", 0, "missing_evidence")


def test_preflight_and_auth_failure_block_ui_even_if_ui_log_present(tmp_path):
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES), preflight="failure", voice_status="skipped")
    assert rc == 1 and all(line.endswith("detail=after_failure") for line in lines[:-1])
    assert rehearsal.read_voice(tmp_path / "voice.log", "failure", "skipped")[-1] == "preflight_blocked"
    failure = b"[rehearsal] step=voice_transcribe result=failed http=403 chars=0 words_match=false ms=2 detail=interaction_required\n"
    rc, lines = _run_report(tmp_path, b"".join(CANDIDATES), voice_status="failure", voice=failure)
    assert rc == 1 and all(line.endswith("detail=after_failure") for line in lines[:-1])
    assert rehearsal.read_voice(tmp_path / "voice.log", "success", "failure")[-1] == "interaction_required"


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


def result_bundle(directory, name="Preflight.xcresult"):
    bundle = directory / name
    data = bundle / "Data" / "data.0~root"
    data.parent.mkdir(parents=True)
    data.write_bytes(b'{"testObject":[] }')
    data.with_name("refs.0~root").write_bytes(b"\0")
    (bundle / "Info.plist").write_bytes(plistlib.dumps({
        "version": {"major": 3}, "rootId": {"hash": "0~root"}, "externalLocations": [],
        "storage": {"backend": "fileBacked2", "compression": "standard"},
    }))
    return bundle


@pytest.fixture
def preflight_files(tmp_path, monkeypatch):
    # Most fixtures are uncompressed. Python 3.12 CI can exercise everything
    # except real Zstandard decoding, which has a separate runtime-gated test.
    if rehearsal.zstd is None:
        monkeypatch.setattr(rehearsal, "zstd", object())
    result_bundle(tmp_path)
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
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "clean"
    assert rehearsal.preflight(preflight_files, MARKER, "failed", "passed") == "incomplete"
    (preflight_files / "preflight.log").write_bytes(b"irrelevant\n")
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"


@pytest.mark.parametrize(("file", "encoding"), [
    ("preflight.log", "ascii"), ("preflight-activities.json", "ascii"),
    ("Preflight.xcresult/Data/data.0~root", "ascii"), ("Preflight.xcresult/Data/data.0~root", "utf-16-le"),
    ("Preflight.xcresult/Info.plist", "utf-16-be"),
])
def test_preflight_blocks_marker_in_raw_export_or_binary_bundle(preflight_files, file, encoding):
    with (preflight_files / file).open("wb") as stream:
        stream.write(b"\0" * ((1024 * 1024) - 12) + MARKER.encode(encoding))
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "marker_found"


@pytest.mark.parametrize("file", ["preflight.log", "preflight-activities.json", "Preflight.xcresult/Data/data.0~root"])
def test_preflight_blocks_missing_evidence_and_unreadable_files(preflight_files, file):
    path = preflight_files / file
    path.unlink()
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"
    path.mkdir()
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"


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
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"


def test_preflight_scans_decoded_json_strings(preflight_files):
    export = preflight_files / "preflight-activities.json"
    escaped = MARKER[:2] + r"\u0039" + MARKER[3:]
    export.write_text(export.read_text().replace("[redacted]", escaped))
    assert MARKER.encode() not in export.read_bytes()
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "marker_found"


@pytest.mark.parametrize("file", ["Preflight.xcresult/Info.plist", "Preflight.xcresult/Data/data.0~root"])
def test_preflight_rejects_empty_bundle_evidence(preflight_files, file):
    (preflight_files / file).write_bytes(b"")
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"


def test_expected_failure_preflight_needs_both_exact_receipts(preflight_files):
    assert rehearsal.preflight(preflight_files, MARKER, "failed", "failed") == "incomplete"
    with (preflight_files / "preflight.log").open("ab") as raw:
        raw.write(b"[rehearsal] synthetic_case=expected_failure\n")
    assert rehearsal.preflight(preflight_files, MARKER, "failed", "failed") == "clean"
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "failed") == "incomplete"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("wbits", [15, 31])
def test_scan_decodes_nested_compressed_binary_results(preflight_files, encoding, wbits):
    bundle = preflight_files / "Preflight.xcresult"
    target = bundle / "Data" / "data.0~root"
    compressed = zlib.compress(b"\0" + MARKER.encode(encoding), wbits=wbits)
    original = zlib.compress(compressed, wbits=31)
    assert MARKER.encode(encoding) not in original
    target.write_bytes(original)
    assert rehearsal.scan_results(bundle, MARKER) == "true"


def test_scan_decodes_zstd_and_checks_nested_gzip(tmp_path):
    if rehearsal.zstd is None:
        pytest.skip("Python interpreter has no standard-library Zstandard")
    bundle = result_bundle(tmp_path)
    path = bundle / "Data" / "data.0~root"
    path.write_bytes(rehearsal.zstd.compress(zlib.compress(MARKER.encode("utf-16-le"), wbits=31)))
    assert rehearsal.scan_results(bundle, MARKER) == "true"
    path.write_bytes(path.read_bytes()[:-2])
    assert rehearsal.scan_results(bundle, MARKER) == "unknown"


@pytest.mark.skipif(rehearsal.zstd is None, reason="requires the standard-library Zstandard decoder")
def test_positive_control_requires_decompression_and_leaves_no_files(tmp_path, monkeypatch, capsys):
    bundle = result_bundle(tmp_path)
    monkeypatch.setenv("REHEARSAL_SYNTHETIC_PASSWORD", MARKER)
    assert rehearsal.main(["positive-control", str(bundle)]) == 0
    assert not (bundle / "synthetic-control").exists()
    assert rehearsal.scan_results(bundle, MARKER) == "false"
    assert capsys.readouterr() == ("", "")

    monkeypatch.setenv("REHEARSAL_SYNTHETIC_PASSWORD", MARKER)
    monkeypatch.setattr(rehearsal, "decompressed", lambda *_: b"decoder dropped the contents")
    assert rehearsal.main(["positive-control", str(bundle)]) == 1
    assert not (bundle / "synthetic-control").exists()


@pytest.mark.parametrize("kind", ["missing_refs", "bad_refs", "symbolic_link", "wrong_layout", "unsupported", "truncated"])
def test_scan_incomplete_result_is_unknown(preflight_files, kind):
    bundle = preflight_files / "Preflight.xcresult"
    path = bundle / "Data" / "data.0~root"
    if kind == "missing_refs":
        path.with_name("refs.0~root").unlink()
    elif kind == "bad_refs":
        path.with_name("refs.0~root").write_bytes(b"")
    elif kind == "symbolic_link":
        path.unlink()
        path.symlink_to(bundle / "Info.plist")
    elif kind == "wrong_layout":
        path.rename(path.with_name("unrecognized"))
    elif kind == "unsupported":
        path.write_bytes(b"PK\x03\x04not-a-supported-result")
    else:
        path.write_bytes(zlib.compress(b"A" * 100, wbits=31)[:-2])
    assert rehearsal.scan_results(bundle, MARKER) == "unknown"


def test_missing_decoder_is_not_clean(preflight_files, monkeypatch):
    monkeypatch.setattr(rehearsal, "zstd", None)
    assert rehearsal.scan_results(preflight_files / "Preflight.xcresult", MARKER) == "unknown"
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "incomplete"


@pytest.mark.parametrize("example", ["false", "true", "unknown"])
def test_private_post_scan_never_releases_raw_log(tmp_path, monkeypatch, capsys, example):
    if rehearsal.zstd is None:
        monkeypatch.setattr(rehearsal, "zstd", object())
    bundle = result_bundle(tmp_path, "Rehearsal.xcresult")
    if example == "unknown":
        (bundle / "Info.plist").unlink()
    raw = tmp_path / "raw-rehearsal.log"
    raw.write_bytes(b"private noise\n" + b"".join(CANDIDATES) + (MARKER.encode() if example == "true" else b""))
    monkeypatch.setenv("TEST_RUNNER_REHEARSAL_PASSWORD", MARKER)
    assert rehearsal.main(["scan-password", str(tmp_path)]) == (example != "false")
    assert capsys.readouterr() == (example + "\n", "")
    out = tmp_path / "safe-rehearsal.log"
    if example == "false":
        assert out.read_bytes() == b"".join(CANDIDATES)
    else:
        assert not out.exists()
    assert "TEST_RUNNER_REHEARSAL_PASSWORD" not in os.environ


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
    assert "destination" not in inputs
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
    assert '"$GITHUB_SHA:ios/scripts/review_voice_probe.py"' in steps[2]["run"]
    assert 'git diff --quiet "$GITHUB_SHA" HEAD -- ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift' in steps[2]["run"]
    assert '"$PRIVATE_DIR/voice.log" 2>/dev/null' in steps[transcribe]["run"]
    assert 'scan-password "$PRIVATE_DIR"' in steps[sign_in]["run"]
    assert "trap cleanup EXIT" in steps[sign_in]["run"]
    assert "INT TERM HUP" in steps[sign_in]["run"]
    assert '"$PRIVATE_DIR/Rehearsal.xcresult" "$PRIVATE_DIR/raw-rehearsal.log"' in steps[sign_in]["run"]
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
