"""Public output and dispatch boundaries for the iOS keyboard Send proof."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/send_probe.py"
WORKFLOW = ROOT / ".github/workflows/ios-send-probe.yml"
SPEC = importlib.util.spec_from_file_location("send_probe", SCRIPT)
assert SPEC and SPEC.loader
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

DEVICES = ("iphone-17e", "iphone-18-pro-max", "ipad-a16")
PUBLIC = re.compile(r"\[send-probe\] [A-Za-z0-9_ =-]+")
PASS = (
    "[send-probe] device=iphone-17e keyboard=true send_found=true send_enabled=true send_hittable=true "
    "intersects_keyboard=false inside_viewport=true tap=hittable sent=true screen_w=390 screen_h=844 verdict=reachable"
)
PREFLIGHT_BLOCK = (
    "[send-probe] device=iphone-17e keyboard=false send_found=false send_enabled=false send_hittable=false "
    "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=390 screen_h=844 "
    "verdict=blocked stage=sign-in"
)
INVALID = PREFLIGHT_BLOCK.replace("390", "0").replace("844", "0").replace("sign-in", "invalid")


def with_records(tmp_path: Path, first: bytes | str | None = PASS) -> None:
    for d in DEVICES[1:]:
        (tmp_path / f"{d}.record").write_text(PASS.replace(DEVICES[0], d) + "\n", encoding="ascii")
    if first is not None:
        data = first if isinstance(first, bytes) else (first + "\n").encode()
        (tmp_path / f"{DEVICES[0]}.record").write_bytes(data)


def check_report(capsys, tmp_path: Path, *, expected: int) -> list[str]:
    assert probe.report(tmp_path) == expected
    capture = capsys.readouterr()
    assert capture.err == ""
    lines = capture.out.splitlines()
    assert len(lines) == 4
    assert all(PUBLIC.fullmatch(line) for line in lines)
    assert [line.split()[1] for line in lines[:3]] == [f"device={device}" for device in DEVICES]
    assert lines[3] == f"[send-probe] all_reachable={'false' if expected else 'true'}"
    return lines


def test_all_three_normal_taps_must_be_proved_and_exit_green(capsys, tmp_path):
    with_records(tmp_path)
    assert check_report(capsys, tmp_path, expected=0)[0] == PASS
    child = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)], text=True, capture_output=True, check=True)
    assert child.stdout.splitlines()[-1] == "[send-probe] all_reachable=true"


@pytest.mark.parametrize("line", [
    PASS.replace("send_hittable=true", "send_hittable=false").replace("tap=hittable", "tap=coordinate")
    .replace("verdict=reachable", "verdict=covered"),
    PASS.replace("send_hittable=true", "send_hittable=false").replace("intersects_keyboard=false", "intersects_keyboard=true")
    .replace("tap=hittable sent=true", "tap=none sent=unknown").replace("verdict=reachable", "verdict=covered"),
    PASS.replace("sent=true", "sent=false").replace("verdict=reachable", "verdict=blocked stage=confirmation"),
    PREFLIGHT_BLOCK,
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=open-instance"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=unavailable").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("keyboard=false", "keyboard=true").replace("verdict=blocked stage=sign-in", "verdict=not_found"),
])
def test_every_nonreachable_observation_is_reported_before_red(capsys, tmp_path, line):
    with_records(tmp_path, line)
    assert check_report(capsys, tmp_path, expected=1)[0] == line
    child = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)], text=True, capture_output=True)
    assert child.returncode == 1
    assert child.stdout.splitlines() == check_expected_red(line)
    assert child.stderr == ""


def check_expected_red(line: str) -> list[str]:
    return [line, *(PASS.replace(DEVICES[0], d) for d in DEVICES[1:]), "[send-probe] all_reachable=false"]


@pytest.mark.parametrize("original", [*PASS.split()[1:], "stage=sign-in"])
@pytest.mark.parametrize("poison", [
    "private@example.test", "https://demo.example.test", "/private/apple/result", "DEADBEEF-1234-4321-ABCD-0123456789AB",
    "::warning::label and credential", "SECRET", "true\r", "true\n::warning::private", "true✨",
])
def test_every_printed_field_rejects_poison(original, poison, capsys, tmp_path):
    source = PREFLIGHT_BLOCK if original.startswith("stage=") else PASS
    name = original.split("=")[0]
    with_records(tmp_path, source.replace(original, f"{name}={poison}"))
    assert check_report(capsys, tmp_path, expected=1)[0] == INVALID


@pytest.mark.parametrize("line", [
    (PASS + "\n" + PASS + "\n").encode(), b"\xff", (PASS + "\r\n").encode(), PASS + " " * 900,
    PASS.replace("keyboard=true", "keyboard=false"), PASS.replace("send_enabled=true", "send_enabled=false"),
    PASS.replace("send_hittable=true", "send_hittable=false"), PASS.replace("tap=hittable", "tap=coordinate"),
    PASS.replace("sent=true", "sent=unknown"), PASS.replace("tap=hittable", "tap=none"),
    PASS.replace("device=iphone-17e", "device=ipad-a16"), PASS + " stage=sign-in",
    PREFLIGHT_BLOCK.removesuffix(" stage=sign-in"), PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=sign-out"),
    PASS.replace("verdict=reachable", "verdict=covered"), PASS.replace("screen_w=390", "screen_w=0"),
    PASS.replace("screen_w=390 screen_h=844", "screen_w=0 screen_h=0"),
    PASS.replace("screen_h=844", "screen_h=9999"), PASS.replace("screen_h=844", "screen_h=0390"),
])
def test_rejects_duplicate_multiline_or_inconsistent_proof(capsys, tmp_path, line):
    with_records(tmp_path, line)
    assert check_report(capsys, tmp_path, expected=1)[0].endswith("verdict=blocked stage=invalid")


def test_missing_device_and_missing_work_directory_are_red(capsys, tmp_path):
    with_records(tmp_path, None)
    assert check_report(capsys, tmp_path, expected=1)[0].endswith("verdict=blocked stage=setup")
    assert all(line.endswith("verdict=blocked stage=setup") for line in check_report(
        capsys, tmp_path / "missing", expected=1,
    )[:3])


def test_dispatch_and_credential_boundary():
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert set(config["on"]) == {"workflow_dispatch"}
    inputs = config["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"source_sha", "instance_url"}
    job = config["jobs"]["send-probe"]
    assert "refs/heads/master" in job["if"]
    assert job["environment"] == "ios-real-pairing"
    steps = job["steps"]
    assert steps[0]["with"]["persist-credentials"] == "false"
    guard = steps[1]["run"]
    assert "[0-9a-f]{40}" in guard and "git merge-base --is-ancestor" in guard
    assert "GITHUB_EVENT_PATH" in guard and "inputs.instance_url" not in WORKFLOW.read_text()
    setup_node = next(step["with"] for step in steps if "actions/setup-node@" in step.get("uses", ""))
    assert "cache" not in setup_node and setup_node["package-manager-cache"] == "false"
    release = next(i for i, step in enumerate(steps) if "prove it excludes the hooks" in step.get("name", ""))
    sign_in, = (i for i, step in enumerate(steps) if "secrets." in str(step))
    assert release < sign_in < next(i for i, step in enumerate(steps) if step.get("name", "").startswith("Report"))
    assert set(steps[sign_in]["env"]) == {"TEST_RUNNER_GATE_EMAIL", "TEST_RUNNER_GATE_PASSWORD"}
    assert "upload-artifact" not in WORKFLOW.read_text()
    assert "always()" in steps[-2]["if"] and "always()" in steps[-1]["if"]


def test_allowlist_and_secret_step_regex_match_report_contract():
    assert probe.DEVICES == DEVICES
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in config["jobs"]["send-probe"]["steps"] if s.get("id") == "probe")
    body = step["run"]
    assert f"for device in {' '.join(DEVICES)}; do" in body
    assert "simctl create" not in body and "simctl erase" in body
    assert "-only-testing:AvibeRealGateUITests/SendProbeUITests/testSendWithKeyboardUp" in body
    assert "grep -aEx" in body
    fields = re.search(r"^fields='([^']+)'$", body, re.MULTILINE)[1]
    grammar = re.compile(r"\[send-probe\] device=iphone-17e " + fields)
    assert grammar.fullmatch(PASS) and grammar.fullmatch(PREFLIGHT_BLOCK)
    for field in PASS.split()[1:]:
        assert not grammar.fullmatch(PASS.replace(field, field + "PRIVATE"))
    assert not grammar.fullmatch("prefix " + PASS)
    assert not grammar.fullmatch(PASS + " trailing")
    assert not grammar.fullmatch(PREFLIGHT_BLOCK + "\nsecret")


def workflow_python(delimiter: str) -> str:
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    for step in config["jobs"]["send-probe"]["steps"]:
        body = step.get("run", "")
        match = re.search(rf"<<'{delimiter}'[^\n]*\n(?:.*?^\}}\n)?(.*?)^{delimiter}$", body, re.MULTILINE | re.DOTALL)
        if match:
            return match[1]
    raise AssertionError(f"No script for {delimiter}")


@pytest.mark.parametrize(("origin", "expected"), [
    ("https://health-demo-app.avibe.bot/", "https://health-demo-app.avibe.bot"),
    ("https://demo-app.avibe.bot", "https://demo-app.avibe.bot"),
    ("https://health-demo-app.avibe.bot:443", None),
    ("https://health-demo-app.avibe.bot.evil.example", None),
    ("https://someone@health-demo-app.avibe.bot", None),
    ("https://health-demo-app.avibe.bot/conversation", None),
    ("https://health-demo-app.avibe.bot\n::notice::secret", None),
    ("https://other.avibe.bot", None),
])
def test_demo_origin_guard_uses_exact_origin_and_never_emits_input(tmp_path, monkeypatch, origin, expected):
    event = tmp_path / "event"
    event.write_text(json.dumps({"inputs": {"instance_url": origin, "source_sha": "a" * 40}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    child = subprocess.run([sys.executable, "-c", workflow_python("VALIDATE"), str(tmp_path)], capture_output=True)
    assert (child.returncode == 0) == (expected is not None)
    assert child.stdout == child.stderr == b""
    if expected:
        assert (tmp_path / "origin").read_text() == expected
    else:
        assert not (tmp_path / "origin").exists()


def test_cleanup_removes_private_data_before_bounded_attempts_and_continues_on_timeout(tmp_path, monkeypatch, capsys):
    work = tmp_path / "private"
    work.mkdir()
    (work / "raw.log").write_text("private@example.test")
    for n, device in enumerate(DEVICES, 1):
        (work / f"{device}.sim").write_text(f"{n:08d}-1234-4321-ABCD-0123456789AB\n")
    calls = []

    def run_stub(argv, **kwargs):
        assert not work.exists()
        calls.append((argv[2], argv[3][7], kwargs["timeout"]))
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run_stub)
    monkeypatch.setattr(sys, "argv", ["cleanup", str(work)])
    with pytest.raises(SystemExit) as exit_result:
        exec(compile(workflow_python("CLEANUP"), "<workflow cleanup>", "exec"), {})
    assert exit_result.value.code == 1
    assert calls == [(action, str(n), seconds) for n in range(1, 4) for action, seconds in [("shutdown", 20), ("erase", 40)]]
    assert capsys.readouterr().out == "[send-probe-cleanup] device=iphone-17e status=erase_failed\n"


def test_existing_ipad_is_required_and_report_preserves_observed_size(tmp_path, capsys):
    with_records(tmp_path)
    ipad = tmp_path / "ipad-a16.record"
    ipad.write_text(PASS.replace("iphone-17e", "ipad-a16").replace("390", "375").replace("844", "667") + "\n")
    assert "screen_w=375 screen_h=667" in check_report(capsys, tmp_path, expected=0)[2]
    ipad.unlink()
    assert check_report(capsys, tmp_path, expected=1)[2].endswith("verdict=blocked stage=setup")
