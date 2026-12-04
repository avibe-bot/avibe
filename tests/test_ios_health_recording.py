"""Security and behaviour contract tests for the dispatch-only Health flow recording."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ios-health-recording.yml"
PBXPROJ = ROOT / "ios/Avibe.xcodeproj/project.pbxproj"
RECORDING_TEST = ROOT / "ios/AvibeRealGateUITests/HealthRecordingUITests.swift"

SECRET_NAMES = ("AVIBE_CI_PAIRING_EMAIL", "AVIBE_CI_PAIRING_PASSWORD")
PHASE_A = "Phase A: seed, sign in, and open the instance (not recorded)"
PHASE_B = "Phase B: record the Health flow"
VERIFY_RECORDING = "Verify the recording and write its step timings"
UPLOAD_VIDEO = "Upload the Health flow video"
UPLOAD_FAILURE = "Upload phase B failure evidence"


def _workflow() -> dict:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps() -> list[dict]:
    return _workflow()["jobs"]["record"]["steps"]


def _step(name: str) -> dict:
    return next(s for s in _steps() if s.get("name") == name)


def _index(name_part: str) -> int:
    return next(i for i, s in enumerate(_steps()) if name_part in s.get("name", ""))


def _python(step_name: str) -> str:
    match = re.search(r"<<'PY'\n(.*?)\nPY\n", _step(step_name)["run"] + "\n", re.S)
    assert match, step_name
    return match.group(1)


def test_workflow_is_dispatch_only_master_environment_and_sha_pinned():
    wf = _workflow()
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"source_sha", "instance_url", "run_label"}
    assert inputs["source_sha"]["required"] is True
    assert inputs["instance_url"]["required"] is True
    assert wf["permissions"] == {"contents": "read"}

    job = wf["jobs"]["record"]
    assert list(wf["jobs"]) == ["record"]
    assert job["runs-on"] == "xcode-27"
    assert job["environment"] == "ios-real-pairing"

    for step in job["steps"]:
        if "uses" in step:
            assert re.match(r"^[^@\s]+@[0-9a-f]{40}$", step["uses"]), step["uses"]
        run = step.get("run", "")
        assert "inputs." not in run, f"inputs.* interpolated into the shell of {step.get('name')!r}"
        assert "set -x" not in run and "set -o xtrace" not in run

    checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ inputs.source_sha }}", "fetch-depth": 0, "persist-credentials": False}

    verify = _step("Verify master dispatch, exact source_sha ancestor, inputs, and toolchain")["run"]
    for check in (
        '[ "$GITHUB_REF" = "refs/heads/master" ]',
        '[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]',
        '[ "$(git rev-parse HEAD)" = "$SOURCE_SHA" ]',
        'git merge-base --is-ancestor "$SOURCE_SHA" origin/master',
        '[ "$(xcodebuild -version | sed -n \'1p\')" = "Xcode 27.2" ]',
    ):
        assert check in verify


def test_steps_run_in_order_and_everything_is_built_before_secrets():
    order = [
        _index("Verify master dispatch"),
        _index("Flip DeviceChannelRelease.shipsV1"),
        _index("Verify DeviceChannelRelease.shipsV1"),
        _index("Build real Avibe"),
        _index("Boot simulator and install"),
        _index(PHASE_A),
        _index(PHASE_B),
        _index(VERIFY_RECORDING),
        _index(UPLOAD_VIDEO),
    ]
    assert order == sorted(order)


def test_secrets_reach_only_phase_a_which_uploads_nothing():
    wf = _workflow()
    job = wf["jobs"]["record"]
    assert "secrets." not in yaml.safe_dump(wf.get("env", {}))
    assert "secrets." not in yaml.safe_dump(job.get("env", {}))

    secret_steps = [
        s["name"] for s in job["steps"]
        if "secrets." in yaml.safe_dump(s) or any(n in yaml.safe_dump(s) for n in SECRET_NAMES)
    ]
    assert secret_steps == [PHASE_A]

    phase_a = _step(PHASE_A)
    assert phase_a["env"]["TEST_RUNNER_GATE_EMAIL"] == "${{ secrets.AVIBE_CI_PAIRING_EMAIL }}"
    assert phase_a["env"]["TEST_RUNNER_GATE_PASSWORD"] == "${{ secrets.AVIBE_CI_PAIRING_PASSWORD }}"
    run = phase_a["run"]
    assert "-only-testing:AvibeRealGateUITests/HealthRecordingUITests/testRecordingSetup" in run
    assert "test-without-building" in run and "build-for-testing" not in run
    assert not re.search(r"(?m)^\s*xcrun\b", run)
    assert "ios/scripts/" not in run and "npm " not in run
    assert "trap cleanup EXIT INT TERM" in run and 'rm -rf "$xcresult" "$raw_log"' in run
    assert "xcresulttool" not in run

    phase_b = _step(PHASE_B)
    assert set(phase_b["env"]) == {"TEST_RUNNER_GATE_INSTANCE_URL"}
    assert "-only-testing:AvibeRealGateUITests/HealthRecordingUITests/testRecordedHealthFlow" in phase_b["run"]

    for step in job["steps"]:
        if step.get("uses", "").startswith("actions/upload-artifact@"):
            path = step["with"]["path"]
            for forbidden in (".xcresult", "raw-", "HealthRecordingSetup", "RealGateDerivedData"):
                assert forbidden not in path, (step["name"], forbidden)


def test_video_and_timings_are_uploaded_only_on_success_for_three_days():
    upload = _step(UPLOAD_VIDEO)
    assert "if" not in upload, "the video upload must run only when every earlier step succeeded"
    assert upload["with"]["name"] == "health-flow-video-${{ github.run_id }}"
    assert upload["with"]["path"].splitlines() == [
        "${{ runner.temp }}/health-flow-video/health-flow.mp4",
        "${{ runner.temp }}/health-flow-video/health-flow-timings.json",
    ]
    assert upload["with"]["retention-days"] == 3
    assert upload["with"]["if-no-files-found"] == "error"

    failure = _step(UPLOAD_FAILURE)
    assert failure["if"] == "${{ failure() && steps.recorded-flow.outcome == 'failure' }}"
    assert _step(PHASE_B)["id"] == "recorded-flow"
    assert failure["with"]["path"] == "${{ runner.temp }}/health-recording-failure"
    assert failure["with"]["retention-days"] == 3

    cleanup = _steps()[-1]
    assert cleanup["if"] == "${{ always() }}"
    assert '"$RUNNER_TEMP/health-flow.mp4"' in cleanup["run"]


def _mvhd(timescale: int, duration: int, version: int = 0) -> bytes:
    if version == 1:
        body = struct.pack(">B3xQQIQ", 1, 0, 0, timescale, duration) + bytes(80)
    else:
        body = struct.pack(">B3xIIII", 0, 0, 0, timescale, duration) + bytes(80)
    return struct.pack(">I4s", 8 + len(body), b"mvhd") + body


def _mp4(path: Path, *, seconds: float, payload: int = 300 * 1024, version: int = 0, moov: bool = True) -> Path:
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom" + bytes(4)
    mdat = struct.pack(">I4s", 8 + payload, b"mdat") + bytes(payload)
    box = _mvhd(600, int(seconds * 600), version)
    data = ftyp + mdat + (struct.pack(">I4s", 8 + len(box), b"moov") + box if moov else b"")
    path.write_bytes(data)
    return path


def _verify(tmp_path: Path, video: Path, steps: list | None = None) -> subprocess.CompletedProcess:
    steps_path = tmp_path / "steps.json"
    if steps is not None:
        steps_path.write_text(json.dumps(steps), encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    env = {**os.environ, "RECORDER_STARTED_EPOCH": "1000.0", "RECORDER_STOPPED_EPOCH": "1100.0"}
    return subprocess.run(
        [sys.executable, "-", str(video), str(steps_path), str(out_dir)],
        input=_python(VERIFY_RECORDING), capture_output=True, text=True, env=env,
    )


def test_recording_check_accepts_a_finished_video_and_maps_steps_to_video_time(tmp_path):
    for version in (0, 1):
        case = tmp_path / f"v{version}"
        case.mkdir()
        video = _mp4(case / "health-flow.mp4", seconds=95.5, version=version)
        result = _verify(case, video, [{"step": "02-ask-to-connect", "startEpoch": 1012.5, "ok": True}])
        assert result.returncode == 0, result.stderr
        assert (case / "out/health-flow.mp4").is_file()
        timings = json.loads((case / "out/health-flow-timings.json").read_text(encoding="utf-8"))
        assert timings["videoSeconds"] == 95.5
        assert timings["steps"][0]["videoOffsetSeconds"] == 12.5


def test_recording_check_rejects_short_long_small_missing_or_unfinished_videos(tmp_path):
    cases = {
        "short": dict(seconds=20),
        "long": dict(seconds=301),
        "small": dict(seconds=60, payload=100 * 1024),
        "unfinished": dict(seconds=60, moov=False),
    }
    for name, kwargs in cases.items():
        case = tmp_path / name
        case.mkdir()
        result = _verify(case, _mp4(case / "health-flow.mp4", **kwargs), [])
        assert result.returncode != 0, name
        assert not (case / "out/health-flow.mp4").exists(), name
    missing = tmp_path / "missing"
    missing.mkdir()
    assert _verify(missing, missing / "health-flow.mp4", []).returncode != 0


def test_phase_b_failure_keeps_only_the_log_and_the_timing_attachment(tmp_path):
    raw_log = tmp_path / "raw.log"
    report = {"phase": "recorded", "steps": [{"step": "01-open-runtime", "startEpoch": 1.0, "ok": False}]}
    raw_log.write_text(
        "t = 1s Type 'Connect my Apple Health.' into TextView\n"
        f"HEALTH_RECORDING_TIMINGS_BEGIN\n{json.dumps(report)}\nHEALTH_RECORDING_TIMINGS_END\n",
        encoding="utf-8",
    )
    attachments = tmp_path / "attach"
    attachments.mkdir()
    (attachments / "a.json").write_text('{"steps": []}', encoding="utf-8")
    (attachments / "b.png").write_bytes(b"png")
    (attachments / "c.json").write_text("{}", encoding="utf-8")
    (attachments / "manifest.json").write_text(json.dumps([{"attachments": [
        {"suggestedHumanReadableName": "health-recording-timings_1.json", "exportedFileName": "a.json"},
        {"suggestedHumanReadableName": "Screenshot", "exportedFileName": "b.png", "isAssociatedWithFailure": True},
        {"suggestedHumanReadableName": "UI hierarchy", "exportedFileName": "c.json"},
    ]}]), encoding="utf-8")
    failure_dir = tmp_path / "failure"
    failure_dir.mkdir()
    steps_path = tmp_path / "steps.json"

    result = subprocess.run(
        [sys.executable, "-", str(raw_log), str(attachments), str(failure_dir), str(steps_path), "65"],
        input=_python(PHASE_B), capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in failure_dir.iterdir()) == ["health-recording-timings.json", "recording-run.log"]
    assert "[REDACTED_INPUT]" in (failure_dir / "recording-run.log").read_text(encoding="utf-8")
    assert json.loads(steps_path.read_text(encoding="utf-8")) == report["steps"]


def test_recording_test_takes_no_screenshots_and_is_only_in_the_gate_target():
    text = RECORDING_TEST.read_text(encoding="utf-8")
    assert "override var capturesScreenshots: Bool { false }" in text
    for forbidden in ("attachScreenshot(", "XCUIScreen", "debugDescription", "attachText(", "UIPasteboard"):
        assert forbidden not in text, forbidden
    assert not re.search(r"[A-Za-z0-9._%+-]+@avibe\.bot", text + WORKFLOW.read_text(encoding="utf-8"))

    project = PBXPROJ.read_text(encoding="utf-8")
    sources = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "/* End PBXSourcesBuildPhase section */", 1
    )[0]
    gate_sources = sources.split("/* Real Gate UI Tests Sources */ = {", 1)[1].split("};", 1)[0]
    assert "HealthRecordingUITests.swift in Sources" in gate_sources
    assert sources.count("HealthRecordingUITests.swift in Sources") == 1
