"""Security and wiring contract tests for the real-instance iOS CI gate."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ios-real-instance-gate.yml"
PBXPROJ = ROOT / "ios/Avibe.xcodeproj/project.pbxproj"
SCHEME = ROOT / "ios/Avibe.xcodeproj/xcshareddata/xcschemes/AvibeRealGate.xcscheme"
GATE_TEST = ROOT / "ios/AvibeRealGateUITests/RealInstanceGateUITests.swift"
SEED_HELPER = ROOT / "ios/AvibeHealthSeedHelper/HealthSeedHelperApp.swift"

SECRET_NAMES = ("AVIBE_CI_PAIRING_EMAIL", "AVIBE_CI_PAIRING_PASSWORD")


def _load_workflow() -> tuple[str, dict]:
    raw = WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    assert isinstance(data, dict)
    return raw, data


def test_workflow_is_dispatch_only_master_environment_and_sha_pinned():
    _, wf = _load_workflow()
    triggers = wf.get("on", wf.get(True))
    assert isinstance(triggers, dict)
    assert set(triggers) == {"workflow_dispatch"}

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert {"source_sha", "instance_url", "timeout_minutes", "run_label"} <= set(inputs)
    assert inputs["source_sha"]["required"] is True
    assert inputs["instance_url"]["required"] is True

    assert wf.get("permissions") == {"contents": "read"}
    assert wf.get("concurrency") == {
        "group": "ios-real-instance-gate",
        "cancel-in-progress": False,
    }

    jobs = wf["jobs"]
    assert list(jobs) == ["gate"]
    job = jobs["gate"]
    assert job["runs-on"] == "xcode-27"
    assert job["environment"] == "ios-real-pairing"
    assert job["timeout-minutes"] == 60

    sha_pin = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    for step in job["steps"]:
        if "uses" in step:
            assert sha_pin.match(step["uses"]), f"Action not pinned by 40-hex SHA: {step['uses']}"


def test_secrets_are_scoped_only_to_single_test_without_building_step():
    _, wf = _load_workflow()
    job = wf["jobs"]["gate"]

    assert "secrets." not in yaml.safe_dump(wf.get("env", {}))
    assert "secrets." not in yaml.safe_dump(job.get("env", {}))

    secret_steps = []
    for step in job["steps"]:
        serialized = yaml.safe_dump(step)
        if any(name in serialized for name in SECRET_NAMES) or "secrets." in serialized:
            secret_steps.append(step)

    assert len(secret_steps) == 1, f"Expected exactly 1 secret step, found {len(secret_steps)}"
    step = secret_steps[0]
    assert step["name"] == "Run RealInstanceGateUITests"
    assert step.get("timeout-minutes") == 35

    step_env = step.get("env", {})
    assert step_env.get("TEST_RUNNER_GATE_EMAIL") == "${{ secrets.AVIBE_CI_PAIRING_EMAIL }}"
    assert step_env.get("TEST_RUNNER_GATE_PASSWORD") == "${{ secrets.AVIBE_CI_PAIRING_PASSWORD }}"

    run_script = step["run"]
    assert "secrets." not in run_script
    assert "set -x" not in run_script
    assert "set -o xtrace" not in run_script
    assert "/usr/bin/xcodebuild" in run_script
    assert "/usr/bin/xcrun xcresulttool export attachments" in run_script
    assert not re.search(r"(?m)^\s*xcrun\b", run_script)
    assert "test-without-building" in run_script
    assert "build-for-testing" not in run_script
    assert "ios/scripts/" not in run_script
    assert "npm " not in run_script
    assert "trap cleanup EXIT INT TERM" in run_script
    assert "rm -rf" in run_script and "$xcresult" in run_script
    assert "isAssociatedWithFailure" in run_script
    assert '"04-alarm"' not in run_script
    assert '"07-gate"' not in run_script


def test_checkout_verifies_master_ancestor_and_no_shell_input_interpolation():
    _, wf = _load_workflow()
    steps = wf["jobs"]["gate"]["steps"]

    checkout_steps = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    assert len(checkout_steps) == 1
    checkout = checkout_steps[0]
    assert checkout["with"]["ref"] == "${{ inputs.source_sha }}"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False

    verify_idx = next(
        i for i, s in enumerate(steps) if "Verify master dispatch" in s.get("name", "")
    )
    patch_idx = next(
        i for i, s in enumerate(steps) if "Flip DeviceChannelRelease.shipsV1" in s.get("name", "")
    )
    grep_idx = next(
        i for i, s in enumerate(steps) if "Verify DeviceChannelRelease.shipsV1" in s.get("name", "")
    )
    build_idx = next(
        i for i, s in enumerate(steps) if "Build real Avibe" in s.get("name", "")
    )
    secret_idx = next(
        i for i, s in enumerate(steps) if s.get("name") == "Run RealInstanceGateUITests"
    )
    upload_idx = next(
        i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/upload-artifact@")
    )

    assert verify_idx < patch_idx < grep_idx < build_idx < secret_idx < upload_idx

    verify_run = steps[verify_idx]["run"]
    assert '[ "$GITHUB_REF" = "refs/heads/master" ]' in verify_run
    assert '[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]' in verify_run
    assert '[ "$(git rev-parse HEAD)" = "$SOURCE_SHA" ]' in verify_run
    assert 'git merge-base --is-ancestor "$SOURCE_SHA" origin/master' in verify_run

    # No step may interpolate `${{ inputs.* }}` directly into a `run:` shell body.
    for step in steps:
        run_body = step.get("run", "")
        assert "inputs." not in run_body, f"Direct inputs.* interpolation in step {step.get('name')!r}"
        assert "set -x" not in run_body, f"set -x forbidden in step {step.get('name')!r}"
        assert "strings \"$bin\" | grep -q" not in run_body, "grep -q under pipefail triggers SIGPIPE on large binaries"

    upload_paths = steps[upload_idx]["with"]["path"]
    assert ".xcresult" not in upload_paths
    assert "raw-gate" not in upload_paths
    assert steps[upload_idx]["with"]["retention-days"] == 3


def test_no_email_literals_committed():
    email_pattern = re.compile(r"[A-Za-z0-9._%+-]+@avibe\.bot", re.IGNORECASE)
    for path in (WORKFLOW, GATE_TEST, SEED_HELPER, SCHEME):
        text = path.read_text(encoding="utf-8")
        assert not email_pattern.search(text), f"Email literal found in {path}"


def test_gate_swift_test_enforces_secure_password_entry_and_clipboard_isolation():
    text = GATE_TEST.read_text(encoding="utf-8")
    assert "UIPasteboard" not in text
    assert ".secureTextField" in text
    assert "avibe.launchEnvironment" not in text
    assert 'env["GATE_EMAIL"]' in text
    assert 'env["GATE_PASSWORD"]' in text
    assert "system-schedule-confirmation" in text
    assert "system-schedule-confirm" in text
    assert 'buttons["health.allow"]' in text
    assert "All Recorded Data and Future Data" in text

    # Only pre-sign-in helper shots and full-screen native Health sheets may be
    # captured; never sign-in, instance-list, alarm backdrop, or bare runtime pages.
    shot_names = re.findall(r'attachScreenshot\(named:\s*"([^"]+)"\)', text)
    assert shot_names
    allowed_shot_prefixes = (
        "01-health-seed",
        r"\(GateEvidence.",  # the two named screen-evidence shots, pinned below
        "05-health-consent",
        "06-health-sheet",
        r"\(labelPrefix)",
    )
    for name in shot_names:
        assert name.startswith(allowed_shot_prefixes), f"Disallowed screenshot name: {name!r}"
    assert "host-app-fallback" not in text
    assert "guard let (surface, surfaceName) = activeHealthSheetContainer" in text


def test_pbxproj_and_scheme_isolate_seed_helper_and_gate_uitests():
    project = PBXPROJ.read_text(encoding="utf-8")
    sources_section = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "/* End PBXSourcesBuildPhase section */", 1
    )[0]
    avibe_sources = sources_section.split("900000000000000000000001 /* Sources */", 1)[1].split(
        "runOnlyForDeploymentPostprocessing", 1
    )[0]
    assert "HealthSeedHelperApp.swift" not in avibe_sources
    assert "RealInstanceGateUITests.swift" not in avibe_sources
    assert "AvibeRealGateProbe" not in project

    scheme_root = ET.fromstring(SCHEME.read_text(encoding="utf-8"))
    buildables = {
        ref.attrib.get("BlueprintName")
        for ref in scheme_root.findall(".//BuildableReference")
    }
    assert buildables == {"Avibe", "AvibeHealthSeedHelper", "AvibeRealGateUITests"}


def _step_run(name_part: str) -> str:
    _, wf = _load_workflow()
    return next(s["run"] for s in wf["jobs"]["gate"]["steps"] if name_part in s.get("name", ""))


def _flip(tmp_path: Path, declarations: str) -> tuple[subprocess.CompletedProcess, str]:
    source = tmp_path / "ios/Avibe/DeviceLink.swift"
    source.parent.mkdir(parents=True)
    source.write_text(f"enum DeviceChannelRelease {{\n{declarations}}}\n", encoding="utf-8")
    script = re.search(r"<<'PY'\n(.*?)\nPY\n", _step_run("Flip DeviceChannelRelease.shipsV1") + "\n", re.S)
    assert script
    flip = subprocess.run(
        [sys.executable, "-"], input=script.group(1),
        cwd=tmp_path, capture_output=True, text=True,
    )
    verify = subprocess.run(
        ["bash", "-c", _step_run("Verify DeviceChannelRelease.shipsV1")], cwd=tmp_path, capture_output=True, text=True
    )
    return flip, f"{verify.returncode}:{source.read_text(encoding='utf-8')}"


OFF = "    static let shipsV1 = false\n"
ON = "    static let shipsV1 = true\n"


def test_flip_patches_a_committed_false_and_leaves_a_committed_true(tmp_path):
    flip, after = _flip(tmp_path / "off", OFF)
    assert flip.returncode == 0
    assert after.startswith("0:") and ON in after and OFF not in after

    flip, after = _flip(tmp_path / "on", ON)
    assert flip.returncode == 0
    assert "already on" in flip.stdout
    assert after.startswith("0:") and ON in after


def test_flip_and_verify_fail_unless_exactly_one_declaration(tmp_path):
    for name, declarations in {
        "none": "",
        "two false": OFF + OFF,
        "two true": ON + ON,
        "mixed": OFF + ON,
    }.items():
        flip, after = _flip(tmp_path / name.replace(" ", "-"), declarations)
        assert flip.returncode != 0, name
        assert "Expected exactly one shipsV1 declaration" in flip.stderr, name
        assert not after.startswith("0:"), name


def _extract_shape_check_script() -> str:
    run_script = _step_run("Run RealInstanceGateUITests")
    match = re.search(r"<<'SHAPE_PY'\n(.*?)\nSHAPE_PY\n", run_script + "\n", re.S)
    assert match, "Expected SHAPE_PY credential shape check in Run RealInstanceGateUITests"
    return match.group(1)


def _run_shape_check(email: str, password: str) -> subprocess.CompletedProcess:
    script = _extract_shape_check_script()
    return subprocess.run(
        [sys.executable, "-"],
        input=script,
        env={
            "TEST_RUNNER_GATE_EMAIL": email,
            "TEST_RUNNER_GATE_PASSWORD": password,
        },
        capture_output=True,
        text=True,
    )


ALLOWED_SECRET_SHELL_LINE = (
    'if [ -z "${TEST_RUNNER_GATE_EMAIL:-}" ] || [ -z "${TEST_RUNNER_GATE_PASSWORD:-}" ]; then'
)
SECRET_ENV_NAMES = ("TEST_RUNNER_GATE_EMAIL", "TEST_RUNNER_GATE_PASSWORD")


def _strip_quoted_python_heredocs(run_script: str) -> list[str]:
    """Return shell lines outside the two single-quoted python heredocs (`SHAPE_PY`, `PY`)."""
    shell_lines: list[str] = []
    in_heredoc: str | None = None
    for line in run_script.splitlines():
        stripped = line.strip()
        if in_heredoc is not None:
            if stripped == in_heredoc:
                in_heredoc = None
            continue
        shell_lines.append(line)
        match = re.search(r"<<'(SHAPE_PY|PY)'\s*$", line)
        if match:
            in_heredoc = match.group(1)
    assert in_heredoc is None, f"Unclosed heredoc: {in_heredoc}"
    return shell_lines


def _assert_secret_step_shell_lines_safe(run_script: str) -> None:
    assert "${{" not in run_script
    assert "set -x" not in run_script
    assert "set -o xtrace" not in run_script

    shell_lines = _strip_quoted_python_heredocs(run_script)
    for line in shell_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Reject unquoted heredocs (which expand shell variables).
        heredoc = re.search(r"<<-?\s*([^\s]+)", stripped)
        if heredoc:
            delim = heredoc.group(1)
            assert delim.startswith("'") and delim.endswith("'"), (
                f"Unquoted heredoc in secret step: {stripped!r}"
            )
        # Reject environment dump commands.
        assert not re.search(r"(^|[;&|]\s*)(printenv|env)(\s|$)", stripped), (
            f"Environment dump forbidden in secret step: {stripped!r}"
        )
        # Outside the two quoted python heredocs, only the exact -z non-empty check may name secrets.
        if any(name in stripped for name in SECRET_ENV_NAMES):
            assert stripped == ALLOWED_SECRET_SHELL_LINE, (
                f"Unexpected secret reference in shell line: {stripped!r}"
            )


def test_credential_shape_check_stays_secret_safe_and_diagnoses_inputs():
    _, wf = _load_workflow()
    steps = wf["jobs"]["gate"]["steps"]
    secret_steps = [
        step
        for step in steps
        if any(name in yaml.safe_dump(step) for name in SECRET_NAMES)
        or "secrets." in yaml.safe_dump(step)
    ]
    assert [step["name"] for step in secret_steps] == ["Run RealInstanceGateUITests"]

    run_script = secret_steps[0]["run"]
    _assert_secret_step_shell_lines_safe(run_script)
    assert run_script.index("SHAPE_PY") < run_script.index("/usr/bin/xcodebuild")

    # Password readback in Swift must not log exact password length.
    swift_text = GATE_TEST.read_text(encoding="utf-8")
    assert "masked_length=" not in swift_text
    assert "expected=\\(expectedPasswordLength)" not in swift_text

    # Valid email + clean password: exits 0, logs booleans/length classes only.
    sample_email = "gate-user@example.test"
    sample_pw = "CorrectHorseBattery99!"
    ok = _run_shape_check(sample_email, sample_pw)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (
        "email_shape: length_class=6-253, one_at=true, dot_after_at=true, "
        "has_whitespace_or_control=false, had_edge_whitespace=false, "
        "has_quote_or_angle=false, ascii_only=true"
    ) in ok.stdout
    assert "password_shape: length_class=6-253, has_leading_or_trailing_whitespace=false" in ok.stdout
    assert sample_email not in ok.stdout and sample_email not in ok.stderr
    assert sample_pw not in ok.stdout and sample_pw not in ok.stderr

    # Edge whitespace/newlines on email are trimmed by loadConfigOrFail, so they inform without failing.
    email_edge_ws = _run_shape_check(f" {sample_email}\n", sample_pw)
    assert email_edge_ws.returncode == 0, email_edge_ws.stdout + email_edge_ws.stderr
    assert "has_whitespace_or_control=false" in email_edge_ws.stdout
    assert "had_edge_whitespace=true" in email_edge_ws.stdout
    assert sample_email not in email_edge_ws.stdout and sample_email not in email_edge_ws.stderr

    # Password edge whitespace is flagged (password is not trimmed) without leaking the password.
    pw_ws_val = "  edge-secret-pw  "
    pw_ws = _run_shape_check(sample_email, pw_ws_val)
    assert pw_ws.returncode == 0
    assert "has_leading_or_trailing_whitespace=true" in pw_ws.stdout
    assert "edge-secret-pw" not in pw_ws.stdout and "edge-secret-pw" not in pw_ws.stderr

    # Malformed emails fail before xcodebuild with ::error:: naming only failed checks.
    bad_cases = [
        ("missing-at.example.test", ["one_at=false", "dot_after_at=false"]),
        ("two@@example.test", ["one_at=false", "dot_after_at=false"]),
        ("user@localhost", ["dot_after_at=false"]),
        ("   \n", ["one_at=false", "dot_after_at=false"]),
        ("user name@example.test", ["has_whitespace_or_control=true"]),
        ("user\nname@example.test", ["has_whitespace_or_control=true"]),
        ("user\x07@example.test", ["has_whitespace_or_control=true"]),
    ]
    for bad_email, expected_tokens in bad_cases:
        res = _run_shape_check(bad_email, sample_pw)
        assert res.returncode == 1, bad_email
        assert "::error::" in res.stdout, bad_email
        for token in expected_tokens:
            assert token in res.stdout, (bad_email, token, res.stdout)
        if bad_email.strip():
            assert bad_email.strip() not in res.stdout and bad_email.strip() not in res.stderr
        assert sample_pw not in res.stdout and sample_pw not in res.stderr


def test_secret_step_guard_rejects_common_shell_leak_patterns():
    leaky_snippets = [
        'echo "TEST_RUNNER_GATE_EMAIL=$TEST_RUNNER_GATE_EMAIL" >> "$GITHUB_ENV"',
        'echo "${TEST_RUNNER_GATE_EMAIL}"',
        'echo "e=$TEST_RUNNER_GATE_EMAIL"',
        'echo "pw=$TEST_RUNNER_GATE_PASSWORD" >> "$GITHUB_OUTPUT"',
        "printenv",
        "env | sort",
        "cat <<EOF\n$TEST_RUNNER_GATE_EMAIL\nEOF",
    ]
    for snippet in leaky_snippets:
        script = f"{ALLOWED_SECRET_SHELL_LINE}\n  exit 1\nfi\n{snippet}\n"
        try:
            _assert_secret_step_shell_lines_safe(script)
        except AssertionError:
            continue
        raise AssertionError(f"Secret step guard failed to reject leaky snippet: {snippet!r}")


EVIDENCE_LINE = re.compile(
    r"^\[real-gate\] screen=(consent|workbench|instance-list|sign-in|error|unknown) "
    r"composerFound=(true|false) consentShown=(true|false) awaitingBanner=(true|false) "
    r"alertShown=(true|false) buttons=\d+ statics=\d+$"
)


def _swift_func_body(text: str, signature: str) -> str:
    start = text.index(signature)
    brace = text.index("{", start)
    depth = 0
    for i in range(brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError(f"unbalanced braces after {signature}")


def test_screen_evidence_line_is_closed_alphabet_and_integers_only():
    text = GATE_TEST.read_text(encoding="utf-8")
    body = _swift_func_body(text, "func reportScreenEvidence(")

    # Reassemble the one print() template and fill every interpolation with a
    # representative value of its type; the result must match the pinned shape.
    template = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', body[body.index("print("):body.index("let shootable")]))
    assert template.startswith("[real-gate] screen=")
    values = {
        "screen.rawValue": "instance-list",
        "composerFound": "true",
        "consentIsShown": "false",
        "awaitingBanner": "false",
        "alertShown": "true",
        "buttons": "12",
        "statics": "34",
    }
    interpolated = re.findall(r"\\\(([^)]+)\)", template)
    assert set(interpolated) == set(values), interpolated
    line = re.sub(r"\\\(([^)]+)\)", lambda m: values[m.group(1)], template)
    assert EVIDENCE_LINE.match(line), line
    assert body.count("print(") == 1

    # Closed alphabet: exactly these six classes, nothing label-derived.
    enum = _swift_func_body(text, "enum GateScreen")
    assert re.findall(r"case (\w+)(?: = \"([a-z-]+)\")?", enum) == [
        ("consent", ""),
        ("workbench", ""),
        ("instanceList", "instance-list"),
        ("signIn", "sign-in"),
        ("error", ""),
        ("unknown", ""),
    ]
    for forbidden in (".label", ".value", "host", "email", "config."):
        assert forbidden not in body, f"evidence must not read {forbidden!r}"


def test_screen_evidence_shots_are_limited_to_consent_and_message_free_workbench():
    text = GATE_TEST.read_text(encoding="utf-8")
    assert 'static let afterOpenShot = "03-after-open"' in text
    assert 'static let timeoutShot = "04-timeout"' in text
    assert len(re.findall(r"attachScreenshot\(named: screenshotName\)", text)) == 1

    body = _swift_func_body(text, "func reportScreenEvidence(")
    assert "screen == .consent || (screen == .workbench && allowWorkbenchShot)" in body
    assert "shootable && !alertShown" in body
    for never in ("instanceList", "signIn", ".unknown", ".error"):
        assert never not in body.split("let shootable")[1]

    # (a) after Stage 3 on every exit; (b) at the Stage 4/5 timeout, and there a
    # workbench shot only while neither leg ever started.
    open_stage = _swift_func_body(text, "func runOpenInstanceStage(")
    assert "reportScreenEvidence(in: app, screenshotName: GateEvidence.afterOpenShot)" in open_stage
    assert open_stage.count("reportScreenEvidence(") == 1
    loop = _swift_func_body(text, "func runForegroundGateLoop(")
    assert loop.count("reportScreenEvidence(") == 1
    assert "screenshotName: GateEvidence.timeoutShot" in loop
    assert (
        "allowWorkbenchShot: alarmEvents.isEmpty && healthEvents.isEmpty && !alarmLegDone && !healthLegDone"
        in loop
    )
    assert loop.index("reportScreenEvidence(") < loop.index("XCTFail(", loop.index("reportScreenEvidence("))


def test_stage3_passes_only_on_workbench_and_taps_consent_continue_once():
    text = GATE_TEST.read_text(encoding="utf-8")
    assert 'static let consentNotPassed = "Stage 3 (open-instance): consent page not passed"' in text
    assert 'static let consentMarker = "one of your instances"' in text

    stage = _swift_func_body(text, "func runOpenInstanceStage(")
    # Passing: a workbench classification, never "not on the list".
    assert "screen == .workbench && !loadingOverlay" in stage
    assert "isOnInstancesOrEmptyScreen" not in stage
    assert "stillOnList" not in stage

    # One Continue tap per run, only when the page names the gate's instance host,
    # and a second or lingering consent page fails with the constant.
    assert stage.count('buttons["Continue"]') == 1
    assert stage.count("continueButton.tap()") == 1
    assert len(re.findall(r"\w+\.tap\(\)", stage)) == 4  # row, two refresh buttons, the one Continue
    assert "consentTappedAt = Date()" in stage
    assert stage.count("consentTappedAt = Date()") == 1
    assert "guard consentNames(host: host, in: webView) else" in stage
    assert stage.count("GateEvidence.consentNotPassed") == 2  # lingers or reappears; names another host
    assert "leftConsentAfterTap" in stage

    # The host is compared in code and never printed or put in a message.
    helper = _swift_func_body(text, "private func consentNames(")
    assert "print(" not in helper and "XCTFail" not in helper
    assert "openFailed.label" not in stage and ".label" not in helper


def test_workflow_artifact_allowlist_is_unchanged_apart_from_the_two_evidence_shots():
    raw, _ = _load_workflow()
    match = re.search(r"allowed_prefixes = \((.*?)\n\s*\)", raw, re.DOTALL)
    assert match
    assert re.findall(r'"([^"]+)"', match.group(1)) == [
        "01-health-seed",
        "03-after-open",
        "04-timeout",
        "05-health-consent",
        "06-health-sheet",
        "real-instance-gate-summary",
    ]
    assert 'suffix not in (".png", ".json", ".txt")' in raw
    assert 'att.get("isAssociatedWithFailure")' in raw
