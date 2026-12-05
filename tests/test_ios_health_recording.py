"""Security and behaviour contract tests for the dispatch-only Health flow recording."""

from __future__ import annotations

import hashlib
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
GATE_TEST = ROOT / "ios/AvibeRealGateUITests/RealInstanceGateUITests.swift"

SECRET_NAMES = ("AVIBE_CI_PAIRING_EMAIL", "AVIBE_CI_PAIRING_PASSWORD")
PHASE_A = "Phase A: seed, sign in, and open the instance (not recorded)"
PHASE_B = "Phase B: record the Health flow"
VERIFY_RECORDING = "Verify the recording and plan its masks"
MASK = "Mask the account address and cut the recording"
OCR = "Read the masked video for the account address (OCR)"
HASHES = "$RUNNER_TEMP/account-hashes.json"
UPLOAD_VIDEO = "Upload the Health flow video"
UPLOAD_FAILURE = "Upload phase B failure summary"
RAW_VIDEO = "$RUNNER_TEMP/raw-health-flow.mp4"
MASKED_VIDEO = "$RUNNER_TEMP/health-flow-video/health-flow.mp4"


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
    assert set(inputs) == {"source_sha", "instance_url", "run_label", "upload"}
    # The first dispatch proves the pipeline and uploads nothing.
    assert inputs["upload"]["type"] == "boolean" and inputs["upload"]["default"] is False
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
        _index(MASK),
        _index(OCR),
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
    assert "-only-testing:AvibeRealGateUITests/HealthRecordingSetupUITests" in run
    assert "-only-testing:AvibeRealGateUITests/HealthRecordingSetupUITests/" not in run
    assert "test-without-building" in run and "build-for-testing" not in run
    assert not re.search(r"(?m)^\s*xcrun\b", run)
    assert "ios/scripts/" not in run and "npm " not in run
    assert "trap cleanup EXIT INT TERM" in run and 'rm -rf "$xcresult" "$raw_log"' in run
    assert "xcresulttool" not in run

    phase_b = _step(PHASE_B)
    assert set(phase_b["env"]) == {"TEST_RUNNER_GATE_INSTANCE_URL"}
    assert "-only-testing:AvibeRealGateUITests/HealthRecordedFlowUITests" in phase_b["run"]
    assert "-only-testing:AvibeRealGateUITests/HealthRecordedFlowUITests/" not in phase_b["run"]
    # Phase B must delete the raw video after the zero-test checker can turn exit 0 into failure.
    assert phase_b["run"].index('py_status=$?') < phase_b["run"].rindex('rm -f "$raw_video"')

    for step in job["steps"]:
        if step.get("uses", "").startswith("actions/upload-artifact@"):
            path = step["with"]["path"]
            for forbidden in (".xcresult", "raw-", "HealthRecordingSetup", "RealGateDerivedData"):
                assert forbidden not in path, (step["name"], forbidden)


def test_only_the_masked_video_and_timings_are_uploaded_on_success_for_three_days():
    upload = _step(UPLOAD_VIDEO)
    # Only when asked, and only when every earlier step (masks, read-back, OCR) succeeded.
    assert upload["if"] == "${{ success() && inputs.upload }}"
    assert upload["with"]["name"] == "health-flow-video-${{ github.run_id }}"
    assert upload["with"]["path"].splitlines() == [
        "${{ runner.temp }}/health-flow-video/health-flow.mp4",
        "${{ runner.temp }}/health-flow-video/health-flow-timings.json",
    ]
    assert upload["with"]["retention-days"] == 1
    assert upload["with"]["if-no-files-found"] == "error"

    # The uploaded mp4 is the mask step's output; the recorder writes only the raw file.
    mask = _step(MASK)["run"]
    assert mask.index(f'"{RAW_VIDEO}"') < mask.index(f'"{MASKED_VIDEO}"')
    assert f'rm -f "{RAW_VIDEO}"' in mask
    assert "ios/scripts/mask_recording.swift" in mask
    phase_b = _step(PHASE_B)["run"]
    assert f'raw_video="{RAW_VIDEO}"' in phase_b and "health-flow-video" not in phase_b
    assert '"$raw_video" > "$recorder_log"' in phase_b

    failure = _step(UPLOAD_FAILURE)
    assert failure["if"] == "${{ failure() && steps.recorded-flow.outcome == 'failure' }}"
    assert _step(PHASE_B)["id"] == "recorded-flow"
    assert failure["with"]["path"] == "${{ runner.temp }}/health-recording-failure/summary.json"
    assert failure["with"]["retention-days"] == 1

    uploads = [s for s in _steps() if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert [s["name"] for s in uploads] == [UPLOAD_VIDEO, UPLOAD_FAILURE]
    for step in uploads:
        assert "account-hashes" not in step["with"]["path"]

    # The OCR layer reads the uploaded file itself, with the hash file phase A wrote.
    ocr = _step(OCR)["run"]
    assert f'[ -s "{HASHES}" ]' in ocr and "ios/scripts/ocr_check.swift" in ocr
    assert f'"{MASKED_VIDEO}"' in ocr and f'"{HASHES}"' in ocr
    # What Vision read stays in a mode-600 file the step deletes; the matcher prints counts only.
    assert """trap 'rm -f "$readings"' EXIT INT TERM""" in ocr
    assert "O_WRONLY | O_CREAT | O_EXCL, 0o600" in (ROOT / "ios/scripts/ocr_check.swift").read_text(encoding="utf-8")
    assert "secrets." not in yaml.safe_dump(_step(OCR)) and "TEST_RUNNER_GATE" not in ocr

    cleanup = _steps()[-1]
    assert cleanup["if"] == "${{ always() }}"
    assert f'"{RAW_VIDEO}"' in cleanup["run"] and f'"{HASHES}"' in cleanup["run"]
    assert 'xcrun simctl delete "$PRIVATE_SIMULATOR_ID"' in cleanup["run"]


def test_phase_b_runs_on_a_private_simulator_and_the_recorder_can_end_on_sigint():
    create = _step("Create a private iOS 27.2 simulator for this run")["run"]
    assert 'xcrun simctl create "health-recording-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in create
    assert 'echo "SIMULATOR_ID=$simulator_id" >> "$GITHUB_ENV"' in create
    assert 'echo "PRIVATE_SIMULATOR_ID=$simulator_id" >> "$GITHUB_ENV"' in create
    assert _index("Create a private iOS 27.2 simulator") < _index("Request early simulator boot")
    assert not any(s.get("name") == "Select the pinned iOS 27.2 simulator" for s in _steps())

    # A non-interactive shell starts background jobs with SIGINT ignored; the wrapper resets it.
    phase_b = _step(PHASE_B)["run"]
    assert "signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp" in phase_b
    assert 'echo "RECORDER_KILLED=1" >> "$GITHUB_ENV"' in phase_b


def _xcodebuild_log(cls: str, method: str, *, executed: int = 1, failures: int = 0, passed: bool = True, extra: list[tuple[str, str]] | None = None) -> str:
    """Realistic xcodebuild test-without-building log lines for the given test case(s)."""
    lines = [
        "Test Suite 'Selected tests' started at 2026-12-04 17:14:36.916.",
        "Test Suite 'AvibeRealGateUITests.xctest' started at 2026-12-04 17:14:36.922.",
    ]
    cases = ([] if executed == 0 else [(cls, method)]) + list(extra or [])
    for c, m in cases:
        lines.append(f"Test Suite '{c}' started at 2026-12-04 17:14:36.922.")
        lines.append(f"Test Case '-[AvibeRealGateUITests.{c} {m}]' started.")
        if passed:
            lines.append(f"Test Case '-[AvibeRealGateUITests.{c} {m}]' passed (12.345 seconds).")
        else:
            lines.append(f"Test Case '-[AvibeRealGateUITests.{c} {m}]' failed (12.345 seconds).")
    word = "test" if executed == 1 else "tests"
    fail_word = "failure" if failures == 1 else "failures"
    summary = f"\t Executed {executed} {word}, with {failures} {fail_word} (0 unexpected) in 12.345 (12.346) seconds"
    lines.extend([
        "Test Suite 'AvibeRealGateUITests.xctest' passed at 2026-12-04 17:14:49.267.",
        summary,
        "Test Suite 'Selected tests' passed at 2026-12-04 17:14:49.268.",
        summary,
    ])
    return "\n".join(lines) + "\n"


def test_secret_names_appear_in_phase_a_shell_only_in_the_presence_check_and_its_log_is_redacted():
    run = _step(PHASE_A)["run"]
    shell = re.sub(r"<<'PY'\n.*?\nPY\n", "<<'PY'\nPY\n", run, flags=re.S)
    lines = [line.strip() for line in shell.splitlines() if "TEST_RUNNER_GATE_EMAIL" in line or "TEST_RUNNER_GATE_PASSWORD" in line]
    assert lines == ['if [ -z "${TEST_RUNNER_GATE_EMAIL:-}" ] || [ -z "${TEST_RUNNER_GATE_PASSWORD:-}" ]; then']
    assert '> "$raw_log" 2>&1 || status=$?' in shell
    for step in (PHASE_A, PHASE_B):
        body = re.sub(r"<<'PY'\n.*?\nPY\n", "", _step(step)["run"], flags=re.S)
        assert not re.search(r"\b(cat|echo|printf|tee|head|tail|less|more)\b[^\n]*raw_log", body), step

    email, password = "ci.owner@example.test", "p@ss w'rd\"x"
    log = Path(os.environ.get("TMPDIR", "/tmp")) / f"phase-a-{os.getpid()}.log"
    log.write_text(
        f"t = 1s Type '{email}' into TextField\nTyping \"{password}\" into SecureTextField\n"
        f"No matches found for {email.upper()} and {password}\n"
        + _xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup"),
        encoding="utf-8",
    )
    hashes = log.with_suffix(".hashes.json")
    try:
        result = subprocess.run(
            [sys.executable, "-", str(log), str(hashes), "0"], input=_python(PHASE_A), capture_output=True, text=True,
            env={**os.environ, "TEST_RUNNER_GATE_EMAIL": f" {email.upper()} ", "TEST_RUNNER_GATE_PASSWORD": password},
        )
        assert result.returncode == 0, result.stderr
        assert email.lower() not in result.stdout.lower() and password not in result.stdout
        assert result.stdout.count("[REDACTED") >= 4
        assert "[health-recording] phase A tests: executed=1 started=AvibeRealGateUITests.HealthRecordingSetupUITests.testRecordingSetup" in result.stdout
        # The OCR layer's salted hashes; mode 600, no plaintext.
        assert hashes.stat().st_mode & 0o777 == 0o600
        stored = hashes.read_text(encoding="utf-8")
        assert "ci.owner" not in stored and "example" not in stored and password not in stored
        data = json.loads(stored)
        assert len(data["salt"]) == 32
        assert data == {"salt": data["salt"], "domain_is_product_domain": False, **{
            k: hashlib.sha256((data["salt"] + v).encode()).hexdigest()
            for k, v in (("address", email), ("local", "ci.owner"), ("domain", "example.test"), ("local_normalized", "ciowner"))
        }}
    finally:
        log.unlink()
        hashes.unlink(missing_ok=True)
    assert 'account_hashes="$RUNNER_TEMP/account-hashes.json"' in _step(PHASE_A)["run"]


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


STARTED = 1000.0
RECT = [20.0, 100.0, 200.0, 20.0]


def _samples(times=range(0, 91), *, address_from=62, sign_out_from=70, rect=RECT, extra=None):
    """A sample a second; from `address_from` the Devices page shows the address, from
    `sign_out_from` the device dialog's sign-out line does too."""
    out = []
    for t in times:
        rects = [list(rect)] if address_from is not None and t >= address_from else []
        rects += (extra or {}).get(t, [])
        out.append({"t": STARTED + t, "rects": rects, "signOut": sign_out_from is not None and t >= sign_out_from})
    return out


def _report(samples=None, *, devices_at=60.0, screen=(400.0, 800.0), steps=None) -> dict:
    """A phase B report: steps, and by default a working sampler from 0 to 90 s of video."""
    if steps is None:
        steps = [
            {"step": "01-open-runtime", "startEpoch": STARTED - 3, "seconds": 8.0, "ok": True},
            {"step": "02-ask-to-connect", "startEpoch": STARTED + 12.5, "seconds": 3.0, "ok": True},
            {"step": "05-sync-finished", "startEpoch": STARTED + 40, "seconds": 9.0, "ok": True},
        ]
    if devices_at is not None:
        steps = steps + [{"step": "07-open-this-iphone", "startEpoch": STARTED + devices_at, "seconds": 9.0, "ok": True}]
    return {"phase": "recorded", "steps": steps, "screen": list(screen),
            "samples": _samples() if samples is None else samples}


def _verify(tmp_path: Path, video: Path, report: dict | None, **env: str) -> tuple[subprocess.CompletedProcess, dict, dict]:
    report_path = tmp_path / "report.json"
    if report is not None:
        report_path.write_text(json.dumps(report), encoding="utf-8")
    plan_path, timings_path = tmp_path / "plan.json", tmp_path / "timings.json"
    environment = {k: v for k, v in os.environ.items() if not k.startswith("RECORDER_")}
    environment.update({"RECORDER_STARTED_EPOCH": str(STARTED), "RECORDER_SIGINT_EPOCH": str(STARTED + 95.2), **env})
    result = subprocess.run(
        [sys.executable, "-", str(video), str(report_path), str(plan_path), str(timings_path)],
        input=_python(VERIFY_RECORDING), capture_output=True, text=True, env=environment,
    )

    def load(path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    return result, load(plan_path), load(timings_path)


def _covers(masks: list[dict], t: float, x: float, y: float) -> bool:
    return any(m["start"] <= t <= m["end"] and m["x"] <= x <= m["x"] + m["width"] and m["y"] <= y <= m["y"] + m["height"]
               for m in masks)


CENTRE = (RECT[0] + RECT[2] / 2, RECT[1] + RECT[3] / 2)


def test_recording_check_accepts_a_finished_video_and_maps_steps_to_video_time(tmp_path):
    for version in (0, 1):
        case = tmp_path / f"v{version}"
        case.mkdir()
        video = _mp4(case / "raw.mp4", seconds=95.5, version=version)
        result, plan, timings = _verify(case, video, _report(_samples(range(5, 91))))
        assert result.returncode == 0, result.stderr
        assert (plan["screenWidth"], plan["screenHeight"], plan["trimStart"], plan["trimEnd"]) == (400.0, 800.0, 5.0, 90.0)
        assert timings["rawVideoSeconds"] == 95.5 and timings["videoSeconds"] == 85.0
        # Offsets are into the cut video, which starts at the first sample.
        assert timings["steps"][1] == {"step": "02-ask-to-connect", "seconds": 3.0, "ok": True, "videoOffsetSeconds": 7.5}


def test_mask_plan_keeps_an_address_masked_until_the_flow_moves_on(tmp_path):
    moved = {t: [[20.0, 300.0, 200.0, 20.0]] for t in (23,)}
    early = _samples(extra={t: [list(RECT)] for t in (20, 21, 22, 24, 25)} | moved)
    result, plan, timings = _verify(tmp_path, _mp4(tmp_path / "raw.mp4", seconds=95), _report(early))
    assert result.returncode == 0, result.stderr
    masks = plan["masks"]
    assert timings["masks"] == masks
    # Seen from 20 s (sample before: 19 s), kept through the step it was in, until 05 starts at 40 s.
    for t in (18.5, 20.0, 30.0, 40.5):
        assert _covers(masks, t, *CENTRE), t
    assert not _covers(masks, 45.0, *CENTRE)
    # Between 22 and 24 s it moved to y=300 and back: everything in between is covered.
    for y in (100, 200, 310):
        assert _covers(masks, 22.5, 100, y), y
    # It appeared between 19 and 20 s and left between 25 and 26 s: a band to the bottom covers both.
    assert _covers(masks, 19.5, 5, 790) and _covers(masks, 25.5, 395, 790)
    assert not _covers(masks, 30.0, 5, 790)


def test_mask_plan_covers_a_domain_split_from_its_at_sign(tmp_path):
    # KeptTail wraps "example.com" in its own nowrap span: the "@" element ends at "ci@", and the
    # domain follows on the same line or wraps to the next, with no "@" of its own.
    at_part = [16.0, 600.0, 230.0, 16.0]
    samples = _samples(rect=at_part)
    result, plan, _ = _verify(tmp_path, _mp4(tmp_path / "raw.mp4", seconds=95), _report(samples))
    assert result.returncode == 0, result.stderr
    for x, y in ((260, 608), (380, 608), (30, 626)):  # the rest of the line, its end, the next line
        assert _covers(plan["masks"], 80.0, x, y), (x, y)


def test_mask_plan_keeps_an_address_seen_on_the_devices_page_until_the_cut(tmp_path):
    # The reach panel's address leaves the accessibility tree when the dialog opens at 66 s,
    # but stays visible behind its translucent backdrop.
    samples = _samples(address_from=62, sign_out_from=66)
    for sample in samples:
        if sample["t"] >= STARTED + 66:
            sample["rects"] = [[20.0, 600.0, 300.0, 20.0]]
    result, plan, _ = _verify(tmp_path, _mp4(tmp_path / "raw.mp4", seconds=95), _report(samples))
    assert result.returncode == 0, result.stderr
    assert plan["trimEnd"] == 90.0
    for t in (61.0, 70.0, 85.0, 90.0):
        assert _covers(plan["masks"], t, *CENTRE), t
    assert _covers(plan["masks"], 90.0, 100, 610)


def test_recording_check_fails_closed(tmp_path):
    gap = [s for s in _samples() if not 65 <= s["t"] - STARTED < 72]
    opening_gap = [s for s in _samples() if not 2 <= s["t"] - STARTED < 10]
    header_only = _samples(rect=[20.0, 20.0, 200.0, 20.0])
    cases = {
        "short": (dict(seconds=20), _report(), {}),
        "long": (dict(seconds=301), _report(), {}),
        "small": (dict(seconds=60, payload=100 * 1024), _report(), {}),
        "unfinished": (dict(seconds=60, moov=False), _report(), {}),
        "killed": (dict(seconds=95), _report(), {"RECORDER_KILLED": "1"}),
        "longer than the recorder ran": (dict(seconds=95), _report(), {"RECORDER_SIGINT_EPOCH": str(STARTED + 80)}),
        "start lag above the time pad": (dict(seconds=95), _report(), {"RECORDER_SIGINT_EPOCH": str(STARTED + 93.9)}),
        "first frame later than the start line": (dict(seconds=95), _report(), {"RECORDER_SIGINT_EPOCH": str(STARTED + 96.1)}),
        "no report": (dict(seconds=95), None, {}),
        "no samples": (dict(seconds=95), _report([]), {}),
        "a blind sampler: no address anywhere": (dict(seconds=95), _report(_samples(address_from=None, sign_out_from=None)), {}),
        "address only in the header": (dict(seconds=95), _report(header_only), {}),
        "address in too few samples": (dict(seconds=95), _report(_samples(address_from=89, sign_out_from=89)), {}),
        "dialog sign-out line never seen": (dict(seconds=95), _report(_samples(sign_out_from=None)), {}),
        "sample gap on the Devices page": (dict(seconds=95), _report(gap), {}),
        "sample gap while opening": (dict(seconds=95), _report(opening_gap), {}),
        "Devices step never started": (dict(seconds=95), _report(devices_at=None), {}),
        "no screen size": (dict(seconds=95), _report(screen=()), {}),
        "cut too short": (dict(seconds=95), _report(_samples(range(0, 25), address_from=11, sign_out_from=15), devices_at=10,
                                                    steps=[]), {}),
    }
    for name, (video_args, report, env) in cases.items():
        case = tmp_path / re.sub(r"\W+", "-", name)
        case.mkdir()
        result, plan, timings = _verify(case, _mp4(case / "raw.mp4", **video_args), report, **env)
        assert result.returncode != 0, name
        assert not plan and not timings, name
    missing = tmp_path / "missing"
    missing.mkdir()
    assert _verify(missing, missing / "raw.mp4", _report())[0].returncode != 0
    unfinished = tmp_path / "unfinished"
    assert "did not end normally" in _verify(unfinished, unfinished / "raw.mp4", _report())[0].stderr
    blind = tmp_path / "a-blind-sampler-no-address-anywhere"
    assert "cannot be trusted" in _verify(blind, blind / "raw.mp4", _report(_samples(address_from=None, sign_out_from=None)))[0].stderr


def test_phase_b_never_prints_or_uploads_its_log_and_writes_a_whitelist_summary(tmp_path):
    email = "ci.owner@example.test"
    report = {"phase": "recorded", "steps": [
        {"step": "01-open-runtime", "startEpoch": 1.0, "seconds": 4.2, "ok": True},
        {"step": "07-open-this-iphone", "startEpoch": 9.0, "ok": False, "note": email},
    ], "screen": [400, 800], "samples": [{"t": 1.0, "rects": [RECT]}]}
    base_log = (
        "t = 1s Type 'Connect my Apple Health.' into TextView\n"
        f"No matches found for Button from input {{( StaticText, label: '{email}', StaticText, label: 'You slept 7 hours' )}}\n"
        "[health-recording] agent reply matched=true\n"
        f"[health-recording] leaked {email}\n"
        "Phase B (devices): the row marked 'This device' was not hittable within 60s\n"
        f"HEALTH_RECORDING_TIMINGS_BEGIN\n{json.dumps(report)}\nHEALTH_RECORDING_TIMINGS_END\n"
    )

    def run(status: str, case: str, *, log_text: str):
        raw_log = tmp_path / f"{case}-raw.log"
        raw_log.write_text(log_text, encoding="utf-8")
        failure_dir = tmp_path / case
        failure_dir.mkdir()
        report_path = tmp_path / f"{case}-report.json"
        result = subprocess.run(
            [sys.executable, "-", str(raw_log), str(report_path), str(failure_dir), status],
            input=_python(PHASE_B), capture_output=True, text=True,
        )
        return result, failure_dir, report_path

    result, failure_dir, report_path = run(
        "65", "failed",
        log_text=base_log + _xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=1, failures=1, passed=False),
    )
    assert result.returncode == 65
    stdout = result.stdout
    for leaked in (email, "slept", "Type '"):
        assert leaked not in stdout
    assert "[health-recording] agent reply matched=true" in stdout
    assert "[health-recording] phase B tests: executed=1 started=AvibeRealGateUITests.HealthRecordedFlowUITests.testRecordedHealthFlow" in stdout
    assert "phase B ran no test" not in stdout
    assert not report_path.exists()
    assert [p.name for p in failure_dir.iterdir()] == ["summary.json"]
    summary = json.loads((failure_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary == {"exitCode": 65, "failedStages": ["devices"], "failures": [], "steps": [
        {"step": "01-open-runtime", "seconds": 4.2, "ok": True},
        {"step": "07-open-this-iphone", "seconds": None, "ok": False},
    ]}

    result, failure_dir, report_path = run(
        "0", "passed",
        log_text=base_log + _xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow"),
    )
    assert result.returncode == 0, result.stderr
    assert email not in result.stdout
    assert "[health-recording] phase B tests: executed=1 started=AvibeRealGateUITests.HealthRecordedFlowUITests.testRecordedHealthFlow" in result.stdout
    assert list(failure_dir.iterdir()) == []
    assert json.loads(report_path.read_text(encoding="utf-8"))["samples"] == report["samples"]


def test_failure_summary_keeps_only_safe_constant_messages(tmp_path):
    email = "ci.owner@example.test"
    const_composer = "Phase B (connect request): the Main Bot composer was not hittable within 60s"
    const_send = "Phase B (step 2): the 'Send' button was not hittable"
    const_sign_in = "Phase B (open-runtime): Avibe is not signed in; testRecordingSetup must run first"
    const_sync = "Phase B (sync): neither a card status nor the end of the Bot's turn within 120s (sawBusy=false)"
    const_clear = "Phase B (clear): the 'Clear Health data?' confirmation did not open"
    phase_b_log = tmp_path / "phase-b-fail.log"
    phase_b_log.write_text(
        f"/repo/HealthRecordingUITests.swift:295: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - {const_composer}\n"
        f"/repo/HealthRecordingUITests.swift:305: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - {const_send}\n"
        f"/repo/HealthRecordingUITests.swift:236: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - {const_sign_in}\n"
        f"/repo/HealthRecordingUITests.swift:412: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - {const_sync}\n"
        f"/repo/HealthRecordingUITests.swift:518: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - {const_clear}\n"
        # XCTest element description with screen text must be discarded.
        f"/repo/HealthRecordingUITests.swift:300: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : Failed to synthesize event: Neither element nor any descendant has keyboard focus. Event dispatch snapshot: TextView, label: '{email}', StaticText, label: 'You slept 7 hours'\n"
        # A failure line containing '@' must be discarded even if prefixed with Phase B.
        f"/repo/HealthRecordingUITests.swift:310: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - Phase B (devices): account {email} not found\n"
        # A failure line with an extra colon (e.g. dynamic alert text) must be discarded.
        "/repo/HealthRecordingUITests.swift:337: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - Phase B (sync): Avibe showed a Health alert: You slept 7 hours\n"
        "[health-recording] send failure state: composerFound=true composerHittable=false keyboardExists=false sendExists=false sendHittable=false\n"
        "[health-recording] send diagnostics: sendMatches=2 keyboardExists=true composerHittable=true\n"
        "[health-recording] send match 1: exists=true hittable=false enabled=true\n"
        "[health-recording] sendRecovery=none\n"
        + _xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=1, failures=1, passed=False),
        encoding="utf-8",
    )
    failure_dir = tmp_path / "phase-b-failure"
    failure_dir.mkdir()
    report_path = tmp_path / "phase-b-report.json"
    result_b = subprocess.run(
        [sys.executable, "-", str(phase_b_log), str(report_path), str(failure_dir), "65"],
        input=_python(PHASE_B), capture_output=True, text=True,
    )
    assert result_b.returncode == 65
    for leaked in (email, "slept", "synthesize", "keyboard focus", "Health alert"):
        assert leaked not in result_b.stdout
    for expected_msg in (const_composer, const_send, const_sign_in, const_sync, const_clear):
        assert f"[health-recording] failure: {expected_msg}" in result_b.stdout
    assert "[health-recording] send failure state: composerFound=true composerHittable=false keyboardExists=false sendExists=false sendHittable=false" in result_b.stdout
    # The send diagnostics are closed-alphabet lines the public filter keeps.
    for kept in (
        "[health-recording] send diagnostics: sendMatches=2 keyboardExists=true composerHittable=true",
        "[health-recording] send match 1: exists=true hittable=false enabled=true",
        "[health-recording] sendRecovery=none",
    ):
        assert kept in result_b.stdout
    summary = json.loads((failure_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["failures"] == [const_composer, const_send, const_sign_in, const_sync, const_clear]
    assert summary["failedStages"] == ["clear", "connect request", "devices", "open-runtime", "step 2", "sync"]
    assert email not in json.dumps(summary) and "slept" not in json.dumps(summary)

    # Bounded: more than 20 distinct constant failure lines are capped at 20.
    many_log = tmp_path / "phase-b-many.log"
    many_log.write_text(
        "".join(
            f"/repo/HealthRecordingUITests.swift:{i}: error: -[AvibeRealGateUITests.HealthRecordedFlowUITests testRecordedHealthFlow] : failed - Phase B (step {i}): failure number {i}\n"
            for i in range(25)
        )
        + _xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=1, failures=1, passed=False),
        encoding="utf-8",
    )
    many_dir = tmp_path / "phase-b-many-failure"
    many_dir.mkdir()
    result_many = subprocess.run(
        [sys.executable, "-", str(many_log), str(tmp_path / "many-report.json"), str(many_dir), "65"],
        input=_python(PHASE_B), capture_output=True, text=True,
    )
    assert result_many.returncode == 65
    many_summary = json.loads((many_dir / "summary.json").read_text(encoding="utf-8"))
    assert len(many_summary["failures"]) == 20
    assert result_many.stdout.count("[health-recording] failure: ") == 20

    const_a = "Phase A (setup 1): password sign-in did not finish"
    phase_a_log = tmp_path / "phase-a-fail.log"
    phase_a_log.write_text(
        f"/repo/HealthRecordingUITests.swift:106: error: -[AvibeRealGateUITests.HealthRecordingSetupUITests testRecordingSetup] : failed - {const_a}\n"
        f"/repo/HealthRecordingUITests.swift:107: error: -[AvibeRealGateUITests.HealthRecordingSetupUITests testRecordingSetup] : failed - Phase A (setup): leaked {email}\n"
        "/repo/HealthRecordingUITests.swift:108: error: -[AvibeRealGateUITests.HealthRecordingSetupUITests testRecordingSetup] : Failed to synthesize event: TextField\n"
        + _xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup", executed=1, failures=1, passed=False),
        encoding="utf-8",
    )
    hashes_a = tmp_path / "phase-a-hashes.json"
    result_a = subprocess.run(
        [sys.executable, "-", str(phase_a_log), str(hashes_a), "65"],
        input=_python(PHASE_A), capture_output=True, text=True,
        env={**os.environ, "TEST_RUNNER_GATE_EMAIL": email, "TEST_RUNNER_GATE_PASSWORD": "secret"},
    )
    assert result_a.returncode == 65
    assert f"[health-recording] failure: {const_a}" in result_a.stdout
    assert "[health-recording] failure: Phase A (setup): leaked" not in result_a.stdout
    assert email not in result_a.stdout


def test_zero_test_guard_fails_closed_for_both_phases(tmp_path):
    phase_a_cases = {
        "zero-tests": (_xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup", executed=0), "phase A ran no test", "executed=0 started=none"),
        "two-tests": (_xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup", executed=2, extra=[("HealthRecordingSetupUITests", "testExtra")]), "phase A unexpected test execution", "executed=2"),
        "wrong-class": (_xcodebuild_log("RealInstanceGateUITests", "testRealInstanceAlarmAndHealthGate", executed=1), "phase A unexpected test execution", "RealInstanceGateUITests.testRealInstanceAlarmAndHealthGate"),
        "not-passed": (_xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup", executed=1, failures=0, passed=False), "phase A unexpected test execution", "executed=1"),
    }
    for name, (log_text, error_line, count_line) in phase_a_cases.items():
        log = tmp_path / f"a-{name}.log"
        hashes = tmp_path / f"a-{name}.json"
        log.write_text(log_text, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-", str(log), str(hashes), "0"], input=_python(PHASE_A), capture_output=True, text=True,
            env={**os.environ, "TEST_RUNNER_GATE_EMAIL": "ci@example.test", "TEST_RUNNER_GATE_PASSWORD": "secret"},
        )
        assert result.returncode != 0, name
        assert error_line in result.stdout, (name, result.stdout)
        assert count_line in result.stdout, (name, result.stdout)
        assert "@" not in result.stdout, (name, result.stdout)

    phase_b_cases = {
        "zero-tests": (_xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=0), "phase B ran no test", "executed=0 started=none"),
        "two-tests": (_xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=2, extra=[("HealthRecordedFlowUITests", "testExtra")]), "phase B unexpected test execution", "executed=2"),
        "wrong-class": (_xcodebuild_log("RealInstanceGateUITests", "testRealInstanceAlarmAndHealthGate", executed=1), "phase B unexpected test execution", "RealInstanceGateUITests.testRealInstanceAlarmAndHealthGate"),
        "not-passed": (_xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow", executed=1, failures=0, passed=False), "phase B unexpected test execution", "executed=1"),
    }
    for name, (log_text, error_line, count_line) in phase_b_cases.items():
        log = tmp_path / f"b-{name}.log"
        report_path = tmp_path / f"b-{name}-report.json"
        failure_dir = tmp_path / f"b-{name}-failure"
        failure_dir.mkdir()
        log.write_text(log_text, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-", str(log), str(report_path), str(failure_dir), "0"],
            input=_python(PHASE_B), capture_output=True, text=True,
        )
        assert result.returncode != 0, name
        assert error_line in result.stdout, (name, result.stdout)
        assert count_line in result.stdout, (name, result.stdout)
        assert "@" not in result.stdout, (name, result.stdout)
        assert not report_path.exists(), name
        summary = json.loads((failure_dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["exitCode"] == 1, (name, summary)


def _hashes(tmp_path: Path, address: str) -> Path:
    """The hash file exactly as phase A writes it."""
    log, hashes = tmp_path / "setup.log", tmp_path / f"hashes-{len(list(tmp_path.iterdir()))}.json"
    log.write_text(_xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup"), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-", str(log), str(hashes), "0"], input=_python(PHASE_A), capture_output=True, text=True,
        env={**os.environ, "TEST_RUNNER_GATE_EMAIL": address, "TEST_RUNNER_GATE_PASSWORD": "x"},
    )
    assert result.returncode == 0, result.stderr
    return hashes


def _ocr(tmp_path: Path, hashes: Path, *frames: list[str]) -> subprocess.CompletedProcess:
    readings = tmp_path / "readings.jsonl"
    readings.write_text("".join(json.dumps(frame) + "\n" for frame in frames), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-", str(hashes), str(readings)], input=_python(OCR), capture_output=True, text=True,
    )


UI_TEXT = ["Settings", "Devices", "Clear Health data", "This device", "iPhone", "Connect Apple Health"]


def test_ocr_matcher_finds_the_address_and_its_misread_forms(tmp_path):
    hashes = _hashes(tmp_path, "qa+ci_bot@example-corp.test")
    clean = _ocr(tmp_path, hashes, UI_TEXT, UI_TEXT)
    assert clean.returncode == 0, clean.stderr
    assert "2 frames, 12 readings, 0 with an @, 0 matching" in clean.stdout
    assert "domain checked: True, local normalized checked: True" in clean.stdout
    short = _ocr(tmp_path, _hashes(tmp_path, "q_a@example.test"), UI_TEXT)
    assert short.returncode == 0 and "local normalized checked: False" in short.stdout
    for reading in (
        "signed out of qa+ci_bot@example-corp.test and",   # whole, and an "@"
        "signed out of qaaci_botaexample-corp.test",       # "@" misread as a letter: the domain suffix
        "out of qa+ci_bot\u00a9example-corp.test",         # "@" misread as a symbol
        "out of qa-ci.bot and can",                        # punctuation misread: the normalized local part
        "signed out of qa+ci bot",                         # "_" read as a space: runs across words
    ):
        result = _ocr(tmp_path, hashes, UI_TEXT, [reading])
        assert result.returncode != 0, reading
        assert "readable in the video" in result.stderr
        assert "qa" not in result.stdout.replace("frames", "")  # counts only
    empty = _ocr(tmp_path, hashes)
    assert empty.returncode != 0 and "cannot be trusted" in empty.stderr


def test_ocr_matcher_leaves_the_product_domain_to_the_masks(tmp_path):
    hashes = _hashes(tmp_path, "qa+ci@avibe.bot")
    data = json.loads(hashes.read_text(encoding="utf-8"))
    assert data["domain_is_product_domain"] is True and "domain" not in data
    hosts = ["demo-app.avibe.bot", "https://xxx-app.avibe.bot", "Open avibe.bot in a browser", "qa.avibe.bot"]
    result = _ocr(tmp_path, hashes, UI_TEXT + hosts)
    assert result.returncode == 0, result.stderr
    assert "domain checked: False" in result.stdout
    for reading in ("qa+ci@avibe.bot", "qa_ci and more", "signed out of qa-ci"):
        assert _ocr(tmp_path, hashes, UI_TEXT, [reading]).returncode != 0, reading
    # A hash file that neither holds a domain hash nor says why is refused.
    hashes.write_text(json.dumps({k: v for k, v in data.items() if k != "domain_is_product_domain"}), encoding="utf-8")
    assert "no product-domain flag" in _ocr(tmp_path, hashes, UI_TEXT).stderr


def test_recording_test_takes_no_screenshots_and_is_only_in_the_gate_target():
    text = RECORDING_TEST.read_text(encoding="utf-8")
    assert "final class HealthRecordingSetupUITests: RealGateUITestCase" in text
    assert "final class HealthRecordedFlowUITests: RealGateUITestCase" in text
    assert "class HealthRecordingUITests" not in text
    assert text.count("override var capturesScreenshots: Bool { false }") == 2
    for forbidden in ("attachScreenshot(", "XCUIScreen", "debugDescription", "attachText(", "UIPasteboard"):
        assert forbidden not in text, forbidden
    # Phase B samples the screen and reports where an "@" is, never what it says.
    assert 'screenSamples.append(["t": epoch(at), "rects": frames, "signOut": signOut])' in text
    assert "override func observeScreen()" in text
    assert "[health-recording] send failure state: composerFound=\\(composerFound)" in text
    assert 'XCTFail("Phase B (sync): Avibe showed a Health alert")' in text
    assert "Avibe showed a Health alert:" not in text
    # The sign-out line counts when KeptTail splits it into "…of ci.bot", "@", "x.com …"; the
    # rule is proven at the start of every phase B run.
    assert 'labels.joined().contains("signed out of") && labels.contains { $0.contains("@") }' in text
    assert 'Self.namesAccount(["This device is signed out of ci.bot", "@", "x.com and can no longer open your Avibe."])' in text
    assert "Self.namesAccount([node.label]) || Self.namesAccount(kids.map(\\.label))" in text
    assert '"screen": screenPoints, "samples": screenSamples' in text
    assert not re.search(r"[A-Za-z0-9._%+-]+@avibe\.bot", text + WORKFLOW.read_text(encoding="utf-8"))

    project = PBXPROJ.read_text(encoding="utf-8")
    sources = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "/* End PBXSourcesBuildPhase section */", 1
    )[0]
    gate_sources = sources.split("/* Real Gate UI Tests Sources */ = {", 1)[1].split("};", 1)[0]
    assert "HealthRecordingUITests.swift in Sources" in gate_sources
    assert sources.count("HealthRecordingUITests.swift in Sources") == 1


SEND_DIAGNOSTICS_LINE = re.compile(
    r"^\[health-recording\] send diagnostics: sendMatches=\d+ keyboardExists=(true|false) composerHittable=(true|false)$"
)
SEND_MATCH_LINE = re.compile(
    r"^\[health-recording\] send match \d+: exists=(true|false) hittable=(true|false) enabled=(true|false)$"
)
SEND_RECOVERY_LINE = re.compile(r"^\[health-recording\] sendRecovery=(tried|none)$")
PUBLIC_LINE_ALPHABET = re.compile(r"^\[health-recording\] [A-Za-z0-9 :;=_.()-]+$")


def _print_template(text: str, prefix: str) -> str:
    """The text a `print(...)` call emits, found by the literal prefix of its first string literal.

    Adjacent string literals are joined and each Swift interpolation is left as `\\(...)`.
    """
    start = text.rindex("print(", 0, text.index(f'"{prefix}'))
    depth, end = 0, start
    for end in range(text.index("(", start), len(text)):
        depth += text[end] == "("
        depth -= text[end] == ")"
        if depth == 0:
            break
    return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', text[start : end + 1]))


def _fill(template: str, values: list[str]) -> str:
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


def test_send_diagnostics_lines_and_bounds_are_the_public_contract():
    text = RECORDING_TEST.read_text(encoding="utf-8")
    diagnostics = _fill(_print_template(text, "[health-recording] send diagnostics: "), ["3", "true", "false"])
    match = _fill(_print_template(text, "[health-recording] send match "), ["1", "true", "false", "true"])
    recovery = _fill(_print_template(text, "[health-recording] sendRecovery="), ["tried"])
    assert SEND_DIAGNOSTICS_LINE.match(diagnostics), diagnostics
    assert SEND_MATCH_LINE.match(match), match
    assert SEND_RECOVERY_LINE.match(recovery), recovery
    # Every new line survives the public log filter's alphabet: no screen text can be in it.
    for line in (diagnostics, match, recovery):
        assert PUBLIC_LINE_ALPHABET.match(line), line
    # The two bounds, as literals: 10 s to find a hittable Send, 5 s after the one recovery.
    assert len(re.findall(r"TimeInterval\s*=\s*10\b", text)) == 1
    assert len(re.findall(r"TimeInterval\s*=\s*5\b", text)) == 1
    # The recovery line says `tried` or `none` and nothing else.
    assert '"tried"' in text and '"none"' in text


SEND_PROBE_LINE = re.compile(
    r"^\[health-recording\] send probe: sendMatches=\d+ hittable=(true|false) "
    r"intersectsKeyboard=(true|false) insideViewport=(true|false) "
    r"sendFrame=-?\d+(;-?\d+){3} keyboardFrame=-?\d+(;-?\d+){3} viewportFrame=-?\d+(;-?\d+){3}$"
)
SEND_TAP_LINE = re.compile(r"^\[health-recording\] sendTap=coordinate$")
PUBLIC_FAILURE = re.compile(r"^Phase [AB] \([a-z0-9 -]{1,40}\): [A-Za-z0-9 ',.()/;=?-]{1,160}$")


def test_send_probe_and_coordinate_tap_lines_are_the_public_contract():
    text = RECORDING_TEST.read_text(encoding="utf-8")
    template = _print_template(text, "[health-recording] send probe: ")
    # Three frames, each filled by one interpolation: the frame text helper (no comma) is the only one.
    frames = ["10;-20;30;40", "0;0;0;0", "0;600;390;300"]
    probe = _fill(template, ["1", "false", "false", "true", *frames])
    assert SEND_PROBE_LINE.match(probe), probe
    tap = "[health-recording] sendTap=coordinate"
    assert SEND_TAP_LINE.match(tap), tap
    assert '"[health-recording] sendTap=coordinate"' in text
    # Both survive the public log filter's alphabet (a comma in a frame would be stripped).
    for line in (probe, tap):
        assert PUBLIC_LINE_ALPHABET.match(line), line
    assert 'joined(separator: ";")' in text and 'joined(separator: ",")' not in text


def test_send_stop_constants_match_the_public_failure_filter():
    text = RECORDING_TEST.read_text(encoding="utf-8")
    for what in ("connect request", "sleep and steps question"):
        for tail in ("the Send button is covered by the keyboard", "the Send button is outside the visible viewport"):
            assert f"\\(what)): {tail}\"" in text
            assert PUBLIC_FAILURE.match(f"Phase B ({what}): {tail}"), tail


def test_the_workflow_keeps_the_probe_and_tap_lines_in_the_public_phase_b_log(tmp_path):
    probe = (
        "[health-recording] send probe: sendMatches=1 hittable=false intersectsKeyboard=false insideViewport=true "
        "sendFrame=340;700;44;44 keyboardFrame=0;520;390;324 viewportFrame=0;0;390;844"
    )
    covered = probe.replace("intersectsKeyboard=false", "intersectsKeyboard=true")
    log = tmp_path / "phase-b.log"
    log.write_text(
        f"{probe}\n[health-recording] sendTap=coordinate\n{covered}\n"
        "[health-recording] send probe: sendFrame=1,2,3,4\n"
        + _xcodebuild_log("HealthRecordedFlowUITests", "testRecordedHealthFlow"),
        encoding="utf-8",
    )
    failure_dir = tmp_path / "failure"
    failure_dir.mkdir()
    result = subprocess.run(
        [sys.executable, "-", str(log), str(tmp_path / "report.json"), str(failure_dir), "0"],
        input=_python(PHASE_B), capture_output=True, text=True,
    )
    lines = result.stdout.splitlines()
    assert probe in lines and covered in lines
    assert "[health-recording] sendTap=coordinate" in lines
    # A line with a comma is not in the alphabet and is dropped, never half printed.
    assert not any("sendFrame=1,2" in line for line in lines)


REOPEN_LINE = re.compile(r"^\[real-gate\] stage3 reopen=(true|false)$")


def _open_stage_calls(text: str) -> list[str]:
    """The argument text of every call of the open-instance stage (its own declaration is skipped)."""
    calls = []
    for match in re.finditer(r"runOpenInstanceStage\(", text):
        if text[: match.start()].rstrip().endswith("func"):
            continue
        depth, end = 0, match.end() - 1
        for end in range(match.end() - 1, len(text)):
            depth += text[end] == "("
            depth -= text[end] == ")"
            if depth == 0:
                break
        calls.append(text[match.end() : end])
    return calls


def test_open_stage_reopen_lines_default_off_and_only_the_recording_phase_a_sets_it():
    gate = GATE_TEST.read_text(encoding="utf-8")
    recording = RECORDING_TEST.read_text(encoding="utf-8")

    # The two exact lines, as literals, once each.
    for value in ("true", "false"):
        literal = f"[real-gate] stage3 reopen={value}"
        assert gate.count(f'"{literal}"') == 1
        assert REOPEN_LINE.match(literal)
    assert len(re.findall(r"\[real-gate\] stage3 reopen=", gate)) == 2
    # The wait for the list after the one Cancel is a named 30 s bound.
    assert len(re.findall(r"TimeInterval\s*=\s*30\b", gate)) == 1

    # The recovery is an extra argument of the stage call, off when absent. Counted by arguments,
    # not by spelling, so a rename keeps the test valid: the real gate's call keeps exactly its four
    # (the screen, host, deadline and the evidence flag); of the recording's two calls only phase A
    # carries a fifth.
    def argument_count(call: str) -> int:
        depth, count = 0, 1
        for char in call:
            depth += char in "([{"
            depth -= char in ")]}"
            count += char == "," and depth == 0
        return count

    gate_calls = _open_stage_calls(gate)
    assert len(gate_calls) == 1
    assert "captureEvidence: true" in gate_calls[0]
    assert argument_count(gate_calls[0]) == 4
    recording_counts = sorted(argument_count(call) for call in _open_stage_calls(recording))
    assert recording_counts == [3, 4]


SEED_RETRY_LINE = re.compile(r"^\[real-gate\] seed retry=(timeout|crash)$")
SEED_ATTEMPTS_LINE = re.compile(r"^\[real-gate\] seed attempts=(1|2)$")
CRASH_SCRIPT = ROOT / "ios/scripts/helper_crash_report.py"


def test_the_seed_retry_lines_the_recording_prints_are_the_real_gates_public_lines():
    gate = GATE_TEST.read_text(encoding="utf-8")
    # The two lines of the shared seed stage, as literals the recording's call path prints.
    for literal in ("[real-gate] seed retry=timeout", "[real-gate] seed retry=crash"):
        assert gate.count(f'"{literal}"') == 1 and SEED_RETRY_LINE.match(literal)
    for literal in ("[real-gate] seed attempts=1", "[real-gate] seed attempts=2"):
        assert gate.count(f'"{literal}"') == 1 and SEED_ATTEMPTS_LINE.match(literal)

    # Which Swift call passes the retry switch has no spelling-independent public form, so it is not
    # source-pinned; the log lines above are the contract and the Mac recording run exercises the call.


def test_the_public_phase_a_log_keeps_the_seed_retry_lines(tmp_path):
    log = tmp_path / "phase-a-seed.log"
    log.write_text(
        "[real-gate] seed retry=crash\n[real-gate] seed attempts=2\n"
        + _xcodebuild_log("HealthRecordingSetupUITests", "testRecordingSetup"),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-", str(log), str(tmp_path / "hashes.json"), "0"],
        input=_python(PHASE_A), capture_output=True, text=True,
        env={**os.environ, "TEST_RUNNER_GATE_EMAIL": "ci.owner@example.test", "TEST_RUNNER_GATE_PASSWORD": "pw"},
    )
    assert result.returncode == 0, result.stderr
    assert "[real-gate] seed retry=crash" in result.stdout.splitlines()
    assert "[real-gate] seed attempts=2" in result.stdout.splitlines()


def test_recording_workflow_prints_the_helper_crash_report_summary_from_the_shared_script():
    names = [step.get("name") for step in _steps()]
    index = names.index("Print the Health seed helper crash report summary")
    step = _steps()[index]
    # Always runs, after phase A (the only phase that runs the helper), no secret, no upload.
    assert names.index(PHASE_A) < index < names.index(PHASE_B)
    assert "always()" in step["if"] and "!cancelled()" in step["if"]
    serialized = yaml.safe_dump(step)
    assert "secrets." not in serialized and not any(name in serialized for name in SECRET_NAMES)
    assert "upload-artifact" not in serialized and "uses" not in step
    # The one shared script, read from the workflow's own revision, with the job window.
    assert 'git show "$GITHUB_SHA:ios/scripts/helper_crash_report.py"' in step["run"]
    assert "EVIDENCE_WINDOW_SECONDS" in step["run"]
    # Its charset and cut are the same public constants the real gate's step is tested against.
    script = CRASH_SCRIPT.read_text(encoding="utf-8")
    assert 'UNSAFE = re.compile(r"[^A-Za-z0-9_.:+<>$ -]")' in script and "[:160]" in script


def test_a_seed_helper_still_running_after_terminate_fails_stage_1_with_a_fixed_text():
    # The failure text is the public contract; the check itself (no second attempt, no pass over Stage 1
    # while the helper lives) has no seam a Python test can run, so the Mac run exercises it.
    gate = GATE_TEST.read_text(encoding="utf-8")
    text = "Stage 1 (health-seed): the seed helper is still running after terminate"
    assert gate.count(f'"{text}"') == 1
    assert re.fullmatch(r"Stage 1 \(health-seed\): [A-Za-z ]+", text)
