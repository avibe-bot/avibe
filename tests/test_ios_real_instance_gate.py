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
    allowed_shot_prefixes = ("01-health-seed", "05-health-consent", "06-health-sheet", r"\(labelPrefix)")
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


def test_screen_evidence_log_line_and_screen_classes_are_the_public_contract():
    """The log line is public (repo + downloadable artifact): closed alphabet and integers only.

    Only the printed bytes are pinned, by position, so renaming a Swift identifier
    cannot break it. The consent/Continue and screenshot control flow has no
    seam a Python test can run; the Mac gate re-run is what exercises it.
    """
    text = GATE_TEST.read_text(encoding="utf-8")
    # The one print() that emits the line, found by its literal prefix.
    start = text.rindex("print(", 0, text.index('"[real-gate] screen='))
    depth, end = 0, start
    for end in range(text.index("(", start), len(text)):
        depth += text[end] == "("
        depth -= text[end] == ")"
        if depth == 0:
            break
    printed = text[start : end + 1]
    template = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', printed))
    # One interpolation per field, in order: class, four booleans, two integers.
    values = iter(["instance-list", "true", "false", "false", "true", "12", "34"])
    interpolations = re.findall(r"\\\([^)]*\)", template)
    assert len(interpolations) == 7, interpolations
    line = re.sub(r"\\\([^)]*\)", lambda _m: next(values), template)
    assert EVIDENCE_LINE.match(line), line

    # Nothing label- or config-derived may reach the log line.
    assert not re.search(r"\.(label|value|placeholderValue)\b", printed)

    # The emitted screen classes: the contiguous run of `case` lines that holds the
    # "instance-list" raw value, read by emitted value (raw string, else case name).
    lines = text.splitlines()
    anchor = next(n for n, line in enumerate(lines) if re.search(r'case\s+\w+\s*=\s*"instance-list"', line))
    first = anchor
    while re.match(r"\s*case\s", lines[first - 1]):
        first -= 1
    last = anchor
    while re.match(r"\s*case\s", lines[last + 1]):
        last += 1
    emitted = set()
    for line in lines[first : last + 1]:
        m = re.match(r'\s*case\s+(\w+)(?:\s*=\s*"([^"]+)")?\s*$', line)
        assert m, line
        emitted.add(m.group(2) or m.group(1))
    assert emitted == {"consent", "workbench", "instance-list", "sign-in", "error", "unknown"}


def test_screen_evidence_names_and_failure_constant_are_pinned():
    text = GATE_TEST.read_text(encoding="utf-8")
    # Public values only (attachment names, the failure line, the page text matched), as string literals.
    for literal in (
        "03-after-open",
        "04-timeout",
        "Stage 3 (open-instance): consent page not passed",
        "one of your instances",
    ):
        assert f'"{literal}"' in text, literal


def _swift_string_lists(text: str) -> list[list[str]]:
    """Every `["a", "b", ...]` string-array literal in the Swift file, by value (no declaration names)."""
    lists = re.findall(r'\[\s*"[^"\n]*"(?:\s*,\s*"[^"\n]*")*\s*\]', text)
    return [re.findall(r'"([^"\n]*)"', item) for item in lists]


def test_evidence_rules_survive_renames_screenshots_host_match_and_precedence():
    text = GATE_TEST.read_text(encoding="utf-8")
    lists = _swift_string_lists(text)

    # Only the message-free workbench may be screenshotted: the consent page shows
    # "Continue as <account email>", and sign-in / instance-list / unknown / error can too.
    assert ["workbench"] in lists

    # The consent host is matched exactly (case-insensitive), never as a substring, so
    # `qa.avibe.bot.evil.com` or an Agent message mentioning the host cannot pass.
    assert '"label ==[c] %@"' in text

    # First match wins and the composer screen is the workbench before consent text counts.
    orders = [item for item in lists if "workbench" in item and "consent" in item]
    assert len(orders) == 1
    assert orders[0].index("workbench") < orders[0].index("consent")
    assert set(orders[0]) <= {"workbench", "error", "consent", "instance-list", "sign-in"}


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


LINKED_LINE = re.compile(r"^\[real-gate\] linkedBeforeReactivation=(true|false)$")
REACTIVATED_LINE = re.compile(r"^\[real-gate\] reactivated=(true|false)$")


def _printed_lines(text: str, prefix: str) -> list[str]:
    """Every `print("<prefix>...")` string literal in the Swift file, `\\(x)` interpolations shown as `true`/`false`."""
    return re.findall(r'print\("(' + re.escape(prefix) + r'[^"\n]*)"\)', text)


def test_reactivation_probe_log_lines_are_closed_alphabet():
    text = GATE_TEST.read_text(encoding="utf-8")
    linked = _printed_lines(text, "[real-gate] linkedBeforeReactivation=")
    assert len(linked) == 1, linked
    # The one interpolation is a boolean value; nothing else may follow the prefix.
    assert re.fullmatch(r"\[real-gate\] linkedBeforeReactivation=\\\(\w+\)", linked[0]), linked
    for value in ("true", "false"):
        assert LINKED_LINE.match(re.sub(r"\\\(\w+\)", value, linked[0]))

    # `reactivated` is printed as two fixed literals, one per outcome, and never anything else.
    reactivated = _printed_lines(text, "[real-gate] reactivated=")
    assert sorted(reactivated) == ["[real-gate] reactivated=false", "[real-gate] reactivated=true"]
    assert all(REACTIVATED_LINE.match(line) for line in reactivated)

    # No other `[real-gate] linked...`/`reactivated...` spelling, and no screen text on the lines.
    assert len(re.findall(r"\[real-gate\] linkedBeforeReactivation=", text)) == 1
    assert len(re.findall(r"\[real-gate\] reactivated=", text)) == 2


def test_reactivation_probe_waits_60_seconds_and_reactivates_at_most_once():
    text = GATE_TEST.read_text(encoding="utf-8")
    assert re.search(r"TimeInterval\s*=\s*60\b", text)

    # One Home press and one `activate()` pair for the probe: the probe sits outside any loop.
    assert text.count("XCUIDevice.shared.press(.home)") == 1
    lines = text.splitlines()
    press = next(n for n, line in enumerate(lines) if "XCUIDevice.shared.press(.home)" in line)
    true_print = next(n for n, line in enumerate(lines) if '"[real-gate] reactivated=true"' in line)
    false_print = next(n for n, line in enumerate(lines) if '"[real-gate] reactivated=false"' in line)
    assert false_print < press < true_print
    # The Home press and the `reactivated=true` line share one straight run of statements with no loop.
    assert not re.search(r"^\s*(while|for|repeat)\b", "\n".join(lines[press - 1 : true_print + 1]), re.M)
    # The `false` outcome returns before the Home press.
    assert "return" in "\n".join(lines[false_print : press])


LINKED_AFTER_LINE = re.compile(r"^\[real-gate\] linkedAfterReactivation=(true|false)$")
COLD_RELAUNCHED_LINE = re.compile(r"^\[real-gate\] coldRelaunched=(true|false)$")


def test_cold_relaunch_log_lines_are_closed_alphabet():
    text = GATE_TEST.read_text(encoding="utf-8")
    after = _printed_lines(text, "[real-gate] linkedAfterReactivation=")
    assert len(after) == 1, after
    assert re.fullmatch(r"\[real-gate\] linkedAfterReactivation=\\\(\w+\)", after[0]), after
    for value in ("true", "false"):
        assert LINKED_AFTER_LINE.match(re.sub(r"\\\(\w+\)", value, after[0]))

    cold = _printed_lines(text, "[real-gate] coldRelaunched=")
    assert sorted(cold) == ["[real-gate] coldRelaunched=false", "[real-gate] coldRelaunched=true"]
    assert all(COLD_RELAUNCHED_LINE.match(line) for line in cold)
    assert len(re.findall(r"\[real-gate\] linkedAfterReactivation=", text)) == 1
    assert len(re.findall(r"\[real-gate\] coldRelaunched=", text)) == 2


def test_cold_relaunch_waits_and_happens_at_most_once_without_resetting_state():
    text = GATE_TEST.read_text(encoding="utf-8")
    # Two 60 s sign waits (before and after the reactivation) and one 90 s workbench wait.
    assert len(re.findall(r"TimeInterval\s*=\s*60\b", text)) == 2
    assert len(re.findall(r"TimeInterval\s*=\s*90\b", text)) == 1

    # The relaunch sits between the two `coldRelaunched` literals, by position: one terminate, then an
    # activate (the process starts again with its state), never a `launch(` call, and the `false`
    # outcome returns before it. Only XCTest API names are matched, no Swift declaration names.
    lines = text.splitlines()
    false_print = next(n for n, line in enumerate(lines) if '"[real-gate] coldRelaunched=false"' in line)
    true_print = next(n for n, line in enumerate(lines) if '"[real-gate] coldRelaunched=true"' in line)
    assert false_print < true_print
    relaunch = "\n".join(lines[false_print : true_print + 1])
    assert len(re.findall(r"\.terminate\(\)", relaunch)) == 1
    assert len(re.findall(r"\.activate\(\)", relaunch)) == 1
    assert relaunch.index(".terminate()") < relaunch.index(".activate()")
    assert ".launch(" not in relaunch
    assert "return" in relaunch[: relaunch.index(".terminate()")]
    between = relaunch[relaunch.index(".terminate()") : relaunch.index(".activate()")]
    assert not re.search(r"^\s*(while|for|repeat)\b", between, re.M)


SEED_RETRY_LINE = re.compile(r"^\[real-gate\] seed retry=(timeout|crash)$")
SEED_ATTEMPTS_LINE = re.compile(r"^\[real-gate\] seed attempts=(1|2)$")
CRASH_STEP_NAME = "Print the Health seed helper crash report summary"
CRASH_LINE_CHARSET = re.compile(r"^\[crash-report\] [A-Za-z0-9_.:+<>$ -]{1,160}$")


def test_seed_retry_log_lines_are_closed_alphabet():
    text = GATE_TEST.read_text(encoding="utf-8")
    retry = _printed_lines(text, "[real-gate] seed retry=")
    assert sorted(retry) == ["[real-gate] seed retry=crash", "[real-gate] seed retry=timeout"]
    assert all(SEED_RETRY_LINE.match(line) for line in retry)
    attempts = _printed_lines(text, "[real-gate] seed attempts=")
    assert sorted(attempts) == ["[real-gate] seed attempts=1", "[real-gate] seed attempts=2"]
    assert all(SEED_ATTEMPTS_LINE.match(line) for line in attempts)
    # No interpolation and no other spelling of either line.
    assert len(re.findall(r"\[real-gate\] seed retry=", text)) == 2
    assert len(re.findall(r"\[real-gate\] seed attempts=", text)) == 2


def test_seed_retry_error_text_is_the_closed_healthkit_contract():
    """Only the public byte contracts are source-pinned: the closed HealthKit error text the retry
    matches (domain, code and text together), and the helper launch flag the retry passes.

    The retry decision itself (one retry, which failures are retryable, the crash wrapper) has no
    seam a Python test can run; the Mac gate dispatch is what exercises it.
    """
    gate = GATE_TEST.read_text(encoding="utf-8")
    assert r'"Domain=com.apple.healthkit Code=100 \"Authorization session timed out\""' in gate
    helper = SEED_HELPER.read_text(encoding="utf-8")
    assert '"-SeedReplaceExisting", "YES"' in gate
    assert '"SeedReplaceExisting"' in helper


CRASH_SCRIPT = ROOT / "ios/scripts/helper_crash_report.py"


def _crash_step_script() -> str:
    _, wf = _load_workflow()
    steps = wf["jobs"]["gate"]["steps"]
    index = next(i for i, step in enumerate(steps) if step.get("name") == CRASH_STEP_NAME)
    # After the test step and before the artifact upload; it always runs, uploads nothing, holds no secret.
    names = [step.get("name") for step in steps]
    assert names.index("Run RealInstanceGateUITests") < index < names.index("Upload non-sensitive gate evidence")
    assert "always()" in steps[index]["if"] and "cancelled()" in steps[index]["if"]
    assert "secrets." not in yaml.safe_dump(steps[index])
    assert not any(name in yaml.safe_dump(steps[index]) for name in SECRET_NAMES)
    assert "upload-artifact" not in yaml.safe_dump(steps[index]) and "uses" not in steps[index]
    # The shared script is read from the workflow's own revision, so an older source_sha still gets it.
    run = steps[index]["run"]
    assert 'git show "$GITHUB_SHA:ios/scripts/helper_crash_report.py"' in run
    assert "EVIDENCE_WINDOW_SECONDS" in run
    body = CRASH_SCRIPT.read_text(encoding="utf-8")
    # The charset and the cut are the public contract of what reaches the log.
    assert 'UNSAFE = re.compile(r"[^A-Za-z0-9_.:+<>$ -]")' in body
    assert "[:160]" in body
    return body


def _run_crash_step(tmp_path, report_text: str | None):
    body = _crash_step_script()
    reports = tmp_path / "reports"
    reports.mkdir()
    if report_text is not None:
        (reports / "AvibeHealthSeedHelper-2026-12-05-120000.ips").write_text(report_text, encoding="utf-8")
    env = {"CRASH_REPORT_DIR": str(reports), "EVIDENCE_WINDOW_SECONDS": "420", "PATH": "/usr/bin:/bin"}
    done = subprocess.run([sys.executable, "-c", body], env=env, capture_output=True, text=True, check=True)
    return done.stdout.splitlines()


def test_crash_report_step_prints_only_the_closed_charset(tmp_path):
    import json

    header = {"app_name": "AvibeHealthSeedHelper", "slice_uuid": "11111111-2222-3333-4444-555555555555"}
    body = {
        "procName": "AvibeHealthSeedHelper",
        "procPath": "/Users/runner/secret-name/Library/Developer/CoreSimulator/AvibeHealthSeedHelper",
        "userID": 501,
        "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV", "codes": "0x1, 0x00007ff8a1b2c3d4"},
        "termination": {"namespace": "SIGNAL", "indicator": "Segmentation fault: 11", "reasons": ["/Users/runner/x"]},
        "faultingThread": 1,
        "usedImages": [
            {"name": "AvibeHealthSeedHelper", "path": "/Users/runner/secret-name/App"},
            {"name": "HealthKit", "path": "/System/Library/HealthKit"},
        ],
        "threads": [
            {"frames": []},
            {
                "triggered": True,
                "frames": [
                    {"imageIndex": i % 2, "symbol": f"-[HKHealthStore frame{i}:] /Users/runner/secret-name/x.swift", "imageOffset": 4096}
                    for i in range(20)
                ],
            },
        ],
    }
    lines = _run_crash_step(tmp_path, json.dumps(header) + "\n" + json.dumps(body))
    assert lines and all(CRASH_LINE_CHARSET.match(line) for line in lines), lines
    frames = [line for line in lines if line.startswith("[crash-report] frame ")]
    assert len(frames) == 12
    joined = "\n".join(lines)
    for forbidden in ("/", "secret-name", "runner", "4096", "501", "[", "]", ","):
        assert forbidden not in joined.replace("[crash-report]", ""), forbidden
    assert "exception type: EXC_BAD_ACCESS signal: SIGSEGV" in joined
    # A faulting address (ASLR) in the codes or a symbol is never printed: no long hex number at all.
    assert not re.search(r"(?i)0x[0-9a-f]{5,}", joined) and not re.search(r"(?i)\b[0-9a-f]{8,}\b", joined)
    assert re.search(r"exception codes: 0x1\s+0x-", joined)


def test_crash_report_step_says_none_or_unreadable_without_raw_text(tmp_path):
    assert _run_crash_step(_mk(tmp_path, "a"), None) == ["[crash-report] none"]
    lines = _run_crash_step(_mk(tmp_path, "b"), "not json at all /Users/runner/secret")
    assert lines == ["[crash-report] unreadable"]
    other = '{"x":1}\n{"procName": "SomethingElse"}'
    assert _run_crash_step(_mk(tmp_path, "c"), other) == ["[crash-report] other process"]


def _mk(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


STAGE3_LINE = re.compile(r"^\[real-gate\] stage3 iterations=\d+ elapsed=\d+$")


def _fill_interpolations(template: str, values: list[str]) -> str:
    """Replace each Swift `\\(...)` interpolation (parentheses may nest) with the next value."""
    out, i, remaining = [], 0, iter(values)
    while i < len(template):
        if template.startswith("\\(", i):
            depth, j = 0, i + 1
            while True:
                depth += template[j] == "("
                depth -= template[j] == ")"
                if depth == 0:
                    break
                j += 1
            out.append(next(remaining))
            i = j + 1
        else:
            out.append(template[i])
            i += 1
    return "".join(out)


def test_stage3_line_is_integers_only_and_the_open_wait_constants_are_pinned():
    text = GATE_TEST.read_text(encoding="utf-8")
    lines = _printed_lines(text, "[real-gate] stage3 iterations=")
    assert len(lines) == 1, lines
    # Two interpolations, one per integer; nothing read from the screen can reach the line.
    assert len(re.findall(r"\\\(", lines[0])) == 2
    assert STAGE3_LINE.match(_fill_interpolations(lines[0], ["7", "181"])), lines[0]
    assert len(re.findall(r"\[real-gate\] stage3 iterations=", text)) == 1

    # Open budget 180 s (was 90 s), workbench observed continuously for 3 s; public values as literals.
    assert len(re.findall(r"TimeInterval\s*=\s*180\b", text)) == 1
    assert len(re.findall(r"TimeInterval\s*=\s*3\b", text)) == 1


VERDICT_SCRIPT = ROOT / "ios/scripts/real_instance_gate_verdict.py"
VERDICT_STEP_NAME = "Print closed-alphabet gate verdict"
CLOSED_VERDICT_LINE = re.compile(
    r"^\[gate\] (?:"
    r"verdict=all_stages_passed legs=all"
    r"|verdict=stages_01_03_passed legs=through_open_instance"
    r"|verdict=failed stage=(01|02|03|04_05|unknown) legs=(all|through_open_instance|unknown)"
    r"|note=device-channel legs not exercised"
    r")$"
)


def _load_verdict_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("real_instance_gate_verdict", VERDICT_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_verify_input_python(tmp_path: Path, legs: str, *, include_gate_legs_in_swift: bool = True):
    run_script = _step_run("Verify master dispatch")
    match = re.search(r"<<'PY'\n(.*?)\nPY\n", run_script + "\n", re.S)
    assert match, "Expected Python validation block in Verify step"
    swift_file = tmp_path / "ios/AvibeRealGateUITests/RealInstanceGateUITests.swift"
    swift_file.parent.mkdir(parents=True, exist_ok=True)
    swift_file.write_text(
        'let x = env["GATE_LEGS"]\n' if include_gate_legs_in_swift else "// old pre-legs test\n",
        encoding="utf-8",
    )
    github_env = tmp_path / "github_env.txt"
    github_env.write_text("", encoding="utf-8")
    env = {
        "SOURCE_SHA": "a" * 40,
        "INSTANCE_URL": "https://example.avibe.bot",
        "TIMEOUT_MINUTES": "20",
        "RUN_LABEL": "",
        "LEGS": legs,
        "GITHUB_ENV": str(github_env),
    }
    proc = subprocess.run(
        [sys.executable, "-"],
        input=match.group(1),
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    return proc, github_env.read_text(encoding="utf-8")


def test_legs_input_wiring_and_verify_validation(tmp_path):
    _, wf = _load_workflow()
    triggers = wf.get("on", wf.get(True))
    legs_input = triggers["workflow_dispatch"]["inputs"]["legs"]
    assert legs_input["required"] is False
    assert legs_input["default"] == "all"
    assert legs_input["type"] == "choice"
    assert legs_input["options"] == ["all", "through_open_instance"]

    steps = wf["jobs"]["gate"]["steps"]
    verify_step = next(s for s in steps if "Verify master dispatch" in s.get("name", ""))
    assert verify_step["env"]["LEGS"] == "${{ inputs.legs }}"

    run_step = next(s for s in steps if s.get("name") == "Run RealInstanceGateUITests")
    assert run_step["env"]["TEST_RUNNER_GATE_LEGS"] == "${{ env.GATE_LEGS }}"

    ok_all, env_all = _run_verify_input_python(tmp_path / "all", "all", include_gate_legs_in_swift=False)
    assert ok_all.returncode == 0, ok_all.stderr
    assert "GATE_LEGS=all\n" in env_all

    ok_empty, env_empty = _run_verify_input_python(tmp_path / "empty", "", include_gate_legs_in_swift=False)
    assert ok_empty.returncode == 0, ok_empty.stderr
    assert "GATE_LEGS=all\n" in env_empty

    ok_partial, env_partial = _run_verify_input_python(tmp_path / "partial", "through_open_instance")
    assert ok_partial.returncode == 0, ok_partial.stderr
    assert "GATE_LEGS=through_open_instance\n" in env_partial

    old_sha, _ = _run_verify_input_python(
        tmp_path / "old-sha",
        "through_open_instance",
        include_gate_legs_in_swift=False,
    )
    assert old_sha.returncode != 0
    assert "GATE_LEGS" in old_sha.stderr

    bad, _ = _run_verify_input_python(tmp_path / "bad", "stage_99")
    assert bad.returncode != 0
    assert "legs must be" in bad.stderr


def test_verdict_formatting_covers_all_pass_partial_pass_and_stage_failures():
    verdict = _load_verdict_module()

    # Full pass (default `all`)
    full_log = (
        "01-health-seed\n02-sign-in\n03-open-instance\n04-05-foreground-gate-loop\n"
        "[real-gate] legs=all all_stages_passed=true\n"
    )
    lines, rc = verdict.format_verdict("success", "all", full_log)
    assert rc == 0
    assert lines == ["[gate] verdict=all_stages_passed legs=all"]

    # Historical source_sha with default `all` (no new pass marker, non-empty log, no partial marker)
    legacy_log = "01-health-seed\n02-sign-in\n03-open-instance\n04-05-foreground-gate-loop\n** TEST EXECUTE SUCCEEDED **\n"
    lines, rc = verdict.format_verdict("success", "all", legacy_log)
    assert rc == 0
    assert lines == ["[gate] verdict=all_stages_passed legs=all"]

    # Partial pass (`through_open_instance`)
    partial_log = (
        "01-health-seed\n02-sign-in\n03-open-instance\n"
        "[real-gate] legs=through_open_instance stages_01_03_passed=true\n"
    )
    lines, rc = verdict.format_verdict("success", "through_open_instance", partial_log)
    assert rc == 0
    assert lines == [
        "[gate] verdict=stages_01_03_passed legs=through_open_instance",
        "[gate] note=device-channel legs not exercised",
    ]

    # Fail closed if `through_open_instance` lacks its pass marker or unexpectedly ran 04-05
    for bad_partial_log in (
        "01-health-seed\n02-sign-in\n03-open-instance\n",
        partial_log + "04-05-foreground-gate-loop\n",
        partial_log + "[real-gate] legs=all all_stages_passed=true\n",
        "",
    ):
        lines, rc = verdict.format_verdict("success", "through_open_instance", bad_partial_log)
        assert rc == 1
        assert lines[0].startswith("[gate] verdict=failed stage=")
        assert lines[0].endswith(" legs=through_open_instance")
        assert lines[1] == "[gate] note=device-channel legs not exercised"

    # Fail closed if `all` log contradicts full pass or is empty
    for bad_full_log in (partial_log, ""):
        lines, rc = verdict.format_verdict("success", "all", bad_full_log)
        assert rc == 1
        assert lines == ["[gate] verdict=failed stage=unknown legs=all"]

    # Explicit stage failures and activity/probe fallbacks
    failure_cases = [
        ("Stage 1 (health-seed): timed out", "01"),
        ("01-health-seed\nStage 2 (sign-in): Avibe did not reach runningForeground", "02"),
        ("01-health-seed\n02-sign-in\nStage 3 (open-instance): consent page not passed", "03"),
        ("03-open-instance\nStage 4 (alarm-leg): did not dismiss", "04_05"),
        ("03-open-instance\nStage 5 (health-connect): Health alert", "04_05"),
        ("03-open-instance\nStage 4/5 (foreground-gate): timed out after 20m", "04_05"),
        ("01-health-seed\n02-sign-in\n03-open-instance\n[real-gate] linkedBeforeReactivation=false\n", "04_05"),
        ("01-health-seed\n02-sign-in\nUnexpected crash", "02"),
        ("Stage 0 (config): GATE_LEGS invalid", "unknown"),
        ("", "unknown"),
    ]
    for log_text, expected_stage in failure_cases:
        for legs_val in ("all", "through_open_instance"):
            lines, rc = verdict.format_verdict("failure", legs_val, log_text)
            assert rc == 0
            assert lines[0] == f"[gate] verdict=failed stage={expected_stage} legs={legs_val}", (log_text, lines)
            if legs_val == "through_open_instance":
                assert lines == [lines[0], "[gate] note=device-channel legs not exercised"]
            else:
                assert len(lines) == 1
            assert all(CLOSED_VERDICT_LINE.match(line) for line in lines), lines


def test_verdict_script_never_leaks_poison_inputs_and_writes_step_summary(tmp_path):
    poison_log = tmp_path / "gate-run.log"
    poison_log.write_text(
        "01-health-seed\n"
        "https://health-demo-app.avibe.bot/chat/ses_123\n"
        "owner@example.com /Users/runner/secret\n"
        "Stage 3 (open-instance): could not open 'health-demo-app.avibe.bot'\n",
        encoding="utf-8",
    )
    summary_file = tmp_path / "step-summary.md"
    proc = subprocess.run(
        [
            sys.executable,
            str(VERDICT_SCRIPT),
            "--outcome",
            "failure",
            "--legs",
            "through_open_instance",
            "--log",
            str(poison_log),
            "--summary-file",
            str(summary_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out_lines = proc.stdout.splitlines()
    assert out_lines == [
        "[gate] verdict=failed stage=03 legs=through_open_instance",
        "[gate] note=device-channel legs not exercised",
    ]
    assert all(CLOSED_VERDICT_LINE.match(line) for line in out_lines)
    assert summary_file.read_text(encoding="utf-8").splitlines() == out_lines

    # Arbitrary untrusted `--legs` / `--outcome` values collapse to closed tokens only.
    poison_env = subprocess.run(
        [
            sys.executable,
            str(VERDICT_SCRIPT),
            "--outcome",
            "failure; owner@example.com",
            "--legs",
            "https://health-demo-app.avibe.bot",
            "--log",
            str(poison_log),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = poison_env.stdout.splitlines()
    assert lines == ["[gate] verdict=failed stage=unknown legs=unknown"]
    for forbidden in ("health-demo", "avibe.bot", "owner@", "example.com", "/Users", "ses_123"):
        assert forbidden not in proc.stdout and forbidden not in poison_env.stdout


def test_verdict_and_timing_workflow_steps_are_secret_free_and_run_workflows_own_revision(tmp_path):
    _, wf = _load_workflow()
    steps = wf["jobs"]["gate"]["steps"]
    names = [step.get("name") for step in steps]
    verdict_idx = names.index(VERDICT_STEP_NAME)
    assert names.index("Run RealInstanceGateUITests") < verdict_idx < names.index("Upload non-sensitive gate evidence")

    step = steps[verdict_idx]
    assert "always()" in step["if"] and "!cancelled()" in step["if"]
    serialized = yaml.safe_dump(step)
    assert "secrets." not in serialized
    assert not any(name in serialized for name in SECRET_NAMES)
    assert "upload-artifact" not in serialized and "uses" not in step
    assert 'git show "$GITHUB_SHA:ios/scripts/real_instance_gate_verdict.py"' in step["run"]

    # Execute the verdict step shell with a stubbed `git` returning the repo script and missing script.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text(
        "#!/bin/bash\n"
        'if [ "$GIT_MODE" = "missing" ]; then exit 128; fi\n'
        'git_path="${2#*:}"; cat "$REPO_ROOT/$git_path"\n',
        encoding="utf-8",
    )
    git.chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    evidence_dir = runner_temp / "real-instance-gate-evidence"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "gate-run.log").write_text(
        "01-health-seed\n02-sign-in\n03-open-instance\n"
        "[real-gate] legs=through_open_instance stages_01_03_passed=true\n",
        encoding="utf-8",
    )
    shell_body = step["run"].replace("/usr/bin/python3", sys.executable)
    base_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GITHUB_SHA": "a" * 40,
        "RUNNER_TEMP": str(runner_temp),
        "REPO_ROOT": str(ROOT),
        "GATE_OUTCOME": "success",
        "GATE_LEGS": "through_open_instance",
    }
    real_run = subprocess.run(
        ["bash", "-c", shell_body],
        env={**base_env, "GIT_MODE": "real"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert real_run.stdout.splitlines() == [
        "[gate] verdict=stages_01_03_passed legs=through_open_instance",
        "[gate] note=device-channel legs not exercised",
    ]
    missing_run = subprocess.run(
        ["bash", "-c", shell_body],
        env={**base_env, "GIT_MODE": "missing"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert missing_run.stdout.splitlines() == [
        "[gate] verdict=failed stage=unknown legs=unknown",
        "[gate] note=device-channel legs not exercised",
    ]

    # Timing summary also notes device-channel legs not exercised for `through_open_instance`.
    timing_run = _step_run("Record gate timing summary").replace("/usr/bin/python3", sys.executable)
    for legs_val, expect_note in (("through_open_instance", True), ("all", False)):
        t_dir = tmp_path / f"timing-{legs_val}"
        t_dir.mkdir()
        done = subprocess.run(
            ["bash", "-c", timing_run],
            env={
                "PATH": "/usr/bin:/bin",
                "JOB_START_EPOCH": "1700000000",
                "BUILD_SECONDS": "12",
                "GATE_SECONDS": "34",
                "GATE_LEGS": legs_val,
                "RUNNER_TEMP": str(t_dir),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"legs={legs_val}" in done.stdout
        assert ("note=device-channel legs not exercised" in done.stdout) is expect_note


def test_swift_gate_legs_env_keys_and_pass_markers_are_closed_alphabet():
    """Only the externally visible byte contracts are source-pinned: the env keys, the
    `through_open_instance` input token, the closed-alphabet pass markers, and the non-exercised
    summary note. No private Swift identifier is matched, so identifier-only refactors cannot
    break this test; the Mac gate dispatch is what exercises the UI test runtime control flow.
    """
    text = GATE_TEST.read_text(encoding="utf-8")
    for literal in (
        "GATE_LEGS",
        "TEST_RUNNER_GATE_LEGS",
        "through_open_instance",
        "device-channel legs not exercised",
    ):
        assert f'"{literal}"' in text, literal

    markers = _printed_lines(text, "[real-gate] legs=")
    assert sorted(markers) == [
        "[real-gate] legs=all all_stages_passed=true",
        "[real-gate] legs=through_open_instance stages_01_03_passed=true",
    ]
    assert len(re.findall(r"\[real-gate\] legs=", text)) == 2
