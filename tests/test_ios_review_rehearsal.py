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


CAS_IDS = {name: "0~" + base64.urlsafe_b64encode(bytes([i]) * 64).decode("ascii")
           for i, name in enumerate(("root", "log", "tests", "metadata", "directory", "leaf", "missing"), start=1)}
ROOT_DATA = f"Data/data.{CAS_IDS['root']}"


def cas_text(value):
    raw = value.encode("utf-8")
    return str(len(raw)).encode("ascii") + b":" + raw


def cas_object(kind, *, descriptor=False, **fields):
    header = b"[T[K2:_nV" + cas_text(kind) + b"]" if descriptor else b"[S" + cas_text(kind)
    return header + b"".join(b"K" + cas_text(name) + value for name, value in fields.items()) + b"]"


def cas_string(value):
    return cas_object("String", _v=b"V" + cas_text(value))


def cas_ref(name, target=None):
    fields = {"id": cas_string(CAS_IDS[name])}
    if target:
        fields["targetType"] = cas_object("TypeDefinition", name=cas_string(target))
    return cas_object("Reference", **fields)


def cas_refs(*names):
    count = bytes([len(names)]) if len(names) < 128 else bytes([0x81, len(names)])
    return count + b"".join(b"\x41\0" + base64.urlsafe_b64decode(CAS_IDS[name][2:]) for name in names)


def result_bundle(directory, name="Preflight.xcresult", *, encode=bytes, log="synthetic test activity"):
    """Synthetic content in pinned Xcode's fileBacked2 CAS wire format."""
    bundle = directory / name
    store = bundle / "Data"
    store.mkdir(parents=True)
    result = cas_object("ActionResult", diagnosticsRef=cas_ref("directory"),
                        logRef=cas_ref("log", "ActivityLogSection"),
                        testsRef=cas_ref("tests", "ActionTestPlanRunSummaries"))
    action = cas_object("ActionRecord", actionResult=result)
    root = cas_object("ActionsInvocationRecord", descriptor=True, actions=b"[S5:Array" + action + b"]",
                      metadataRef=cas_ref("metadata", "ActionsInvocationMetadata"))
    nodes = {
        "root": (root, ("directory", "log", "tests", "metadata")),
        "log": (cas_object("ActivityLogSection", descriptor=True, title=cas_string(log)), ()),
        "tests": (cas_object("ActionTestPlanRunSummaries", descriptor=True, summaries=b"[S5:Array]"), ()),
        "metadata": (cas_object("ActionsInvocationMetadata", descriptor=True), ()),
        "directory": (b'[{"type":1,"name":"test.log"}]', ("leaf",)),
        "leaf": (b"synthetic exported log\n", ()),
    }
    for entry, (payload, children) in nodes.items():
        ident = CAS_IDS[entry]
        (store / f"data.{ident}").write_bytes(encode(payload))
        (store / f"refs.{ident}").write_bytes(cas_refs(*children))
    (bundle / "Info.plist").write_bytes(plistlib.dumps({
        "version": {"major": 3, "minor": 60}, "rootId": {"hash": CAS_IDS["root"]}, "externalLocations": [],
        "storage": {"backend": "fileBacked2", "compression": "standard"}, "directoryImportMode": "concurrent",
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
    (f"Preflight.xcresult/{ROOT_DATA}", "ascii"), (f"Preflight.xcresult/{ROOT_DATA}", "utf-16-le"),
    ("Preflight.xcresult/Info.plist", "utf-16-be"),
])
def test_preflight_blocks_marker_in_raw_export_or_binary_bundle(preflight_files, file, encoding):
    with (preflight_files / file).open("wb") as stream:
        stream.write(b"\0" * ((1024 * 1024) - 12) + MARKER.encode(encoding))
    assert rehearsal.preflight(preflight_files, MARKER, "passed", "passed") == "marker_found"


@pytest.mark.parametrize("file", ["preflight.log", "preflight-activities.json", f"Preflight.xcresult/{ROOT_DATA}"])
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


@pytest.mark.parametrize("file", ["Preflight.xcresult/Info.plist", f"Preflight.xcresult/{ROOT_DATA}"])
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
    target = bundle / ROOT_DATA
    compressed = zlib.compress(b"\0" + MARKER.encode(encoding), wbits=wbits)
    original = zlib.compress(compressed, wbits=31)
    assert MARKER.encode(encoding) not in original
    target.write_bytes(original)
    assert rehearsal.scan_results(bundle, MARKER) == "true"


def test_scan_decodes_zstd_and_checks_nested_gzip(tmp_path):
    if rehearsal.zstd is None:
        pytest.skip("Python interpreter has no standard-library Zstandard")
    bundle = result_bundle(tmp_path)
    path = bundle / ROOT_DATA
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
    path = bundle / ROOT_DATA
    if kind == "missing_refs":
        path.with_name(f"refs.{CAS_IDS['root']}").unlink()
    elif kind == "bad_refs":
        path.with_name(f"refs.{CAS_IDS['root']}").write_bytes(b"")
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


@pytest.fixture(params=["bare", "zstd"])
def cas_encoding(request, monkeypatch):
    if request.param == "zstd":
        if rehearsal.zstd is None:
            pytest.skip("Python interpreter has no standard-library Zstandard")
        return rehearsal.zstd.compress, rehearsal.zstd.decompress
    if rehearsal.zstd is None:
        monkeypatch.setattr(rehearsal, "zstd", object())
    return bytes, bytes


def test_closed_cas_graph_and_marker_in_a_reachable_object(tmp_path, cas_encoding):
    encode, _ = cas_encoding
    clean = result_bundle(tmp_path, encode=encode)
    positive = result_bundle(tmp_path, "Positive.xcresult", encode=encode, log=MARKER + " " + MARKER)
    assert rehearsal.scan_results(clean, MARKER) == "false"
    assert rehearsal.scan_results(positive, MARKER) == "true"


@pytest.mark.parametrize("problem", [
    "missing_child", "dangling_inline", "dangling_directory", "sidecar_only", "inline_only",
    "bad_refs_count", "bad_refs_tag", "duplicate_refs", "corrupt_object", "trailing_bytes", "bad_utf8",
    "unknown_type", "unknown_nested_type", "malformed_scalar", "wrong_target_type", "raw_typed_object",
    "malformed_directory",
    "unknown_directory_entry", "directory_to_file", "cycle", "orphan", "missing_test_edges",
])
def test_cas_incomplete_graph_is_unknown(tmp_path, cas_encoding, problem):
    encode, decode = cas_encoding
    bundle = result_bundle(tmp_path, encode=encode)
    store = bundle / "Data"
    root = store / f"data.{CAS_IDS['root']}"
    root_refs = store / f"refs.{CAS_IDS['root']}"
    log = store / f"data.{CAS_IDS['log']}"
    directory = store / f"data.{CAS_IDS['directory']}"
    directory_refs = store / f"refs.{CAS_IDS['directory']}"
    closure = ("directory", "log", "tests", "metadata")
    if problem == "missing_child":
        log.unlink()
        log.with_name(f"refs.{CAS_IDS['log']}").unlink()
    elif problem in {"dangling_inline", "inline_only"}:
        root.write_bytes(encode(decode(root.read_bytes()).replace(CAS_IDS["log"].encode(), CAS_IDS["missing"].encode())))
        if problem == "dangling_inline":
            root_refs.write_bytes(cas_refs("directory", "missing", "tests", "metadata"))
            log.unlink()
            log.with_name(f"refs.{CAS_IDS['log']}").unlink()
    elif problem == "dangling_directory":
        directory_refs.write_bytes(cas_refs("missing"))
        (store / f"data.{CAS_IDS['leaf']}").unlink()
        (store / f"refs.{CAS_IDS['leaf']}").unlink()
    elif problem == "sidecar_only":
        root_refs.write_bytes(cas_refs(*closure, "missing"))
    elif problem == "bad_refs_count":
        root_refs.write_bytes(b"\x03" + cas_refs(*closure)[1:])
    elif problem == "bad_refs_tag":
        root_refs.write_bytes(b"\x04\x41\x01" + cas_refs(*closure)[3:])
    elif problem == "duplicate_refs":
        root_refs.write_bytes(cas_refs(*closure, "log"))
    elif problem == "corrupt_object":
        log.write_bytes(encode(decode(log.read_bytes())[:-1]))
    elif problem == "trailing_bytes":
        log.write_bytes(encode(decode(log.read_bytes()) + b"trailing bytes"))
    elif problem == "bad_utf8":
        log.write_bytes(encode(cas_object("ActivityLogSection", descriptor=True,
                                          title=b"[S6:StringK2:_vV1:\xff]")))
    elif problem == "unknown_type":
        log.write_bytes(encode(cas_object("NotAnXcodeType", descriptor=True)))
    elif problem == "unknown_nested_type":
        log.write_bytes(encode(cas_object("ActivityLogSection", descriptor=True,
                                          title=cas_object("NotAnXcodeType"))))
    elif problem == "malformed_scalar":
        log.write_bytes(encode(cas_object("ActivityLogSection", descriptor=True,
                                          duration=cas_object("Double", _v=b"V8:not-fp64"))))
    elif problem == "wrong_target_type":
        log.write_bytes(encode(cas_object("ActionsInvocationMetadata", descriptor=True)))
    elif problem == "raw_typed_object":
        log.write_bytes(encode(b'{"stand_in_for_activity_log": []}'))
    elif problem == "malformed_directory":
        directory.write_bytes(encode(b'[{"type":1,"name":"test.log"}'))
    elif problem == "unknown_directory_entry":
        directory.write_bytes(encode(b'[{"type":3,"name":"test.log"}]'))
    elif problem == "directory_to_file":
        directory.write_bytes(encode(b'[{"type":2,"name":"test.log"}]'))
    elif problem == "cycle":
        directory.write_bytes(encode(b'[{"type":1,"name":"test.log"},{"type":2,"name":"cycle"}]'))
        directory_refs.write_bytes(cas_refs("leaf", "directory"))
    elif problem == "orphan":
        (store / f"data.{CAS_IDS['missing']}").write_bytes(encode(b"unused export"))
        (store / f"refs.{CAS_IDS['missing']}").write_bytes(cas_refs())
    elif problem == "missing_test_edges":
        root.write_bytes(encode(cas_object("ActionsInvocationRecord", descriptor=True, actions=b"[S5:Array]")))
        root_refs.write_bytes(cas_refs())
        for child in (*closure, "leaf"):
            for prefix in ("data", "refs"):
                (store / f"{prefix}.{CAS_IDS[child]}").unlink()
    assert rehearsal.scan_results(bundle, MARKER) == "unknown"


def test_cas_directory_can_repeat_one_leaf_across_multiple_names(tmp_path, cas_encoding):
    encode, _ = cas_encoding
    bundle = result_bundle(tmp_path, encode=encode)
    store = bundle / "Data"
    names = [f"log-{i}.txt" for i in range(216)]
    (store / f"data.{CAS_IDS['directory']}").write_bytes(
        encode(json.dumps([{"type": 1, "name": name} for name in names]).encode("ascii"))
    )
    (store / f"refs.{CAS_IDS['directory']}").write_bytes(cas_refs(*(["leaf"] * len(names))))
    assert rehearsal.scan_results(bundle, MARKER) == "false"


def test_cas_scan_can_find_a_marker_even_if_another_object_is_missing(tmp_path, cas_encoding):
    encode, _ = cas_encoding
    bundle = result_bundle(tmp_path, encode=encode, log=MARKER)
    (bundle / "Data" / f"data.{CAS_IDS['tests']}").unlink()
    assert rehearsal.scan_results(bundle, MARKER) == "true"


def test_cas_scan_fails_closed_when_decoded_data_exceeds_budget(tmp_path, cas_encoding, monkeypatch):
    encode, _ = cas_encoding
    bundle = result_bundle(tmp_path, encode=encode, log="x" * 2048)
    monkeypatch.setattr(rehearsal, "FILE_LIMIT", 1024)
    assert rehearsal.scan_results(bundle, MARKER) == "unknown"


@pytest.mark.parametrize("closed_graph", [True, False])
def test_workflow_revision_cas_helper_loads_in_isolated_mode(tmp_path, closed_graph):
    bundle = result_bundle(tmp_path, name="Rehearsal.xcresult")
    if not closed_graph:
        store = bundle / "Data"
        (store / f"refs.{CAS_IDS['directory']}").write_bytes(cas_refs("missing"))
        for prefix in ("data", "refs"):
            (store / f"{prefix}.{CAS_IDS['leaf']}").unlink()
    (tmp_path / "raw-rehearsal.log").write_bytes(b"".join(CANDIDATES))
    helper = SCRIPT.with_name("xctest_stall_retry.py")
    (tmp_path / "report.py").write_bytes(SCRIPT.read_bytes())
    (tmp_path / helper.name).write_bytes(helper.read_bytes())
    run = subprocess.run(
        [sys.executable, "-I", str(tmp_path / "report.py"), "scan-password", str(tmp_path)],
        env={"TEST_RUNNER_REHEARSAL_PASSWORD": MARKER}, capture_output=True, check=False,
    )
    clean = closed_graph and rehearsal.zstd is not None
    expected = (0, b"false\n", b"") if clean else (1, b"unknown\n", b"")
    assert (run.returncode, run.stdout, run.stderr) == expected
    assert (tmp_path / "safe-rehearsal.log").exists() == clean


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
    assert '"$PRIVATE_DIR/voice.log" 2>/dev/null' in steps[transcribe]["run"]
    assert steps[-1]["if"] == "${{ always() }}"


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
        "xctest_stall_retry.py": "xctest_stall_retry.py",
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
    if [[ "$SERVE_SOURCE_HELPER" == 1 && "$path" == ios/scripts/xctest_stall_retry.py ]]; then tree=$PWD; fi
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
        helper = "xctest_stall_retry.py"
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
/bin/mkdir "$PRIVATE_DIR/Rehearsal.xcresult"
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
        "TEST_RUNNER_REHEARSAL_PASSWORD": MARKER, "SCAN_PYTHON": str(tools / "scan"),
        "GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_ENV": str(tmp_path / "env"),
        "SIM_CALLS": str(tmp_path / "sim-calls"), "READY": str(tmp_path / "ready"), "STOPPED": str(tmp_path / "stopped"),
        "PAUSE_AT": "", "REWRITE_ON_TERM": "0", "WRITE_AT_DELETE": "0", "REWRITE_ON_FIRST_SWEEP": "0",
        "REWROTE": str(tmp_path / "rewrote"),
        "XCODE_STATUS": "0", "SCAN_VERDICT": "false", "DELETE_STATUS": "0",
    }
    steps = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["rehearsal"]["steps"]
    sign_in, = (step["run"] for step in steps if step.get("id") == "signin")
    for name in ("xcodebuild", "xcrun"):
        sign_in = sign_in.replace(f"/usr/bin/{name}", shlex.quote(str(tools / name)))
    return env, sign_in, steps[-1]["run"]


def assert_credential_cleanup(env, rc, stdout, stderr, *, scan, status, delete=True):
    assert rc == int((scan, status) != ("false", "passed"))
    assert stdout == f"[rehearsal] password_in_results={scan}\n"
    assert stderr == ""
    assert Path(env["GITHUB_OUTPUT"]).read_text() == f"password_scan={scan}\ntest_status={status}\n"
    assert Path(env["SIM_CALLS"]).read_text().splitlines() == ["terminate", "uninstall", "shutdown", "delete"]
    assert list(Path(env["PRIVATE_DIR"]).iterdir()) == []
    if delete:
        assert Path(env["GITHUB_ENV"]).read_text() == "SIMULATOR_ID=\n"
    else:
        assert not Path(env["GITHUB_ENV"]).exists()


@pytest.mark.parametrize(("tool_result", "scan", "status"), [
    ({}, "false", "passed"),
    ({"XCODE_STATUS": "9"}, "false", "failed"),
    ({"SCAN_VERDICT": "true"}, "true", "passed"),
    ({"SCAN_VERDICT": "synthetic private line"}, "unknown", "passed"),
    ({"DELETE_STATUS": "1"}, "false", "failed"),
    ({"WRITE_AT_DELETE": "1"}, "false", "passed"),
    ({"REWRITE_ON_FIRST_SWEEP": "1"}, "unknown", "passed"),
])
def test_credential_step_removes_private_evidence_and_preserves_closed_status(credential_step, tool_result, scan, status):
    env, sign_in, _ = credential_step
    env.update(tool_result)
    run = subprocess.run(["/bin/bash", "-c", sign_in], env=env, text=True, capture_output=True, timeout=8)
    assert_credential_cleanup(env, run.returncode, run.stdout, run.stderr,
                              scan=scan, status=status, delete=env["DELETE_STATUS"] == "0")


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
    assert_credential_cleanup(env, shell.returncode, stdout, stderr, scan="unknown", status="failed")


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
