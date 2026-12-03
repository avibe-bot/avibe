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
