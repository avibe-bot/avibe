"""Credential-free optional proof, with real marker searches on synthetic products."""

import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ios-optional-pr.yml"
SCRIPT = ROOT / "ios/scripts/verify_rehearsal_app_hooks.sh"
# Independent controls: an old launch key and both kinds of new marker.
HOOKS = (
    b"AvibeDirectBindDelayMs", b"AvibeDirectPathMode", b"AvibeCookieProbes", b"Cookie probe:",
    b"AvibeRehearsalStageProbe", b"$s5Avibe19RehearsalStageProbeO", b"Review stage: seq=",
)


@pytest.fixture
def proof():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    return workflow, workflow["jobs"]["release-exclusion-proof"]


@pytest.mark.parametrize(("ref", "same", "fixture", "ok"), [
    ("refs/heads/pr-branch", True, "", True), ("refs/heads/pr-branch", False, "", False),
    ("refs/heads/pr-branch", True, "Fixture.test", False), ("refs/tags/rc", True, "", False),
])
def test_build_only_dispatch_uses_exact_branch_and_excludes_normal_jobs(proof, ref, same, fixture, ok):
    workflow, job = proof
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["release_exclusion_proof"]["default"] is False
    assert job["if"] == "${{ inputs.release_exclusion_proof }}"
    assert workflow["jobs"]["prepare"]["if"] == "${{ !inputs.release_exclusion_proof }}"
    assert "environment" not in job and "needs" not in job and workflow["permissions"] == {"contents": "read"}
    checkout, = [step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["ref"] == "${{ github.sha }}" and checkout["with"]["persist-credentials"] is False
    assert not any(word in yaml.safe_dump(job) for word in ("secrets.", "upload-artifact", "test-without-building"))
    result = subprocess.run(["/bin/bash", "-c", job["steps"][0]["run"]], capture_output=True, check=False, timeout=4,
                            env={"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": ref,
                                 "GITHUB_SHA": "a" * 40, "SOURCE_SHA": ("a" if same else "b") * 40,
                                 "FIXTURE_TEST": fixture})
    assert (result.returncode, result.stdout, result.stderr) == (int(not ok), b"", b"")


@pytest.mark.parametrize(("fault", "expected"), [
    ("clean", (True, True, True)), ("debug_marker_missing", (False, False, False)),
    ("release_binary_marker", (True, False, True)), ("release_bundle_marker", (True, False, True)),
    ("release_app_missing", (True, False, False)), ("release_build_failed", (True, False, False)),
])
def test_build_only_proof_publishes_only_the_closed_verdict(proof, tmp_path, fault, expected):
    _, job = proof
    # Stub preparation and Xcode; run the deployed shell's branches and production searches.
    real_script = job["steps"][-1]["run"]
    start = real_script.index("(\n  [[ \"$(git rev-parse HEAD)")
    end = real_script.index("\nbuild()", start)
    body = real_script[:start] + real_script[end+1:]
    fake_xcode = tmp_path / "xcodebuild"
    fake_xcode.write_text('''#!/bin/bash
set -eu
[[ -z "${GITHUB_STEP_SUMMARY:-}${GITHUB_OUTPUT:-}${GITHUB_ENV:-}${GITHUB_PATH:-}${GITHUB_STATE:-}" ]]
[[ " $* " == *" CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO build "* ]]
while [[ $# -gt 0 ]]; do
  case "$1" in
    -configuration) config=$2; shift ;;
    -derivedDataPath) derived=$2; shift ;;
  esac
  shift
done
app="$derived/Build/Products/$config-iphonesimulator/Avibe.app"
printf 'private build output\n'
if [[ "$config" == Debug ]]; then
  mkdir -p "$app"
  printf 'main executable\n' > "$app/Avibe"
  /bin/cat "$HOOK_FIXTURE" > "$app/Avibe.debug.dylib"
elif [[ "$FAULT" != release_app_missing ]]; then
  [[ "$FAULT" != release_build_failed ]] || exit 42
  mkdir -p "$app/resources"
  printf 'main executable\n' > "$app/Avibe"
  if [[ "$FAULT" == release_binary_marker ]]; then printf 'Review stage: seq=\n' >> "$app/Avibe"; fi
  if [[ "$FAULT" == release_bundle_marker ]]; then printf 'AvibeCookieProbes\n' > "$app/resources/private"; fi
fi
''')
    fake_xcode.chmod(0o700)
    markers = tmp_path / "debug-markers"
    markers.write_bytes(b"\n".join(HOOKS if fault != "debug_marker_missing" else HOOKS[:-1]) + b"\n")
    env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path),
           "FAULT": fault, "HOOK_FIXTURE": str(markers)}
    command_files = [tmp_path / key for key in ("GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE")]
    env.update({file.name: str(file) for file in command_files})
    result = subprocess.run(["/bin/bash", "-c", body], cwd=ROOT, env=env, capture_output=True, check=False, timeout=6)
    values = [str(value).lower() for value in expected]
    assert (result.returncode, result.stdout, result.stderr) == (
        int(not all(expected)),
        ("[proof] debug_probe_present={} release_probe_absent={} release_bundle_scanned={}\n".format(*values)).encode(),
        b"",
    )
    assert not list(tmp_path.glob("rehearsal-proof.*")) and not any(file.exists() for file in command_files)
    assert SCRIPT.is_file()
