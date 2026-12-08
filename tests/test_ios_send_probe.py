"""Public output and dispatch boundaries for the iOS keyboard Send proof."""

from __future__ import annotations

import importlib.util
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
    "intersects_keyboard=false inside_viewport=true tap=hittable sent=true verdict=reachable"
)
PREFLIGHT_BLOCK = (
    "[send-probe] device=iphone-17e keyboard=false send_found=false send_enabled=false send_hittable=false "
    "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown verdict=blocked stage=sign-in"
)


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
    .replace("tap=hittable sent=true verdict=reachable", "tap=none sent=unknown verdict=covered"),
    PASS.replace("sent=true verdict=reachable", "sent=false verdict=blocked stage=confirmation"),
    PREFLIGHT_BLOCK,
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=open-instance"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=unavailable"),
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
    assert check_report(capsys, tmp_path, expected=1)[0] == PREFLIGHT_BLOCK.replace("sign-in", "invalid")


@pytest.mark.parametrize("line", [
    (PASS + "\n" + PASS + "\n").encode(), b"\xff", (PASS + "\r\n").encode(), PASS + " " * 900,
    PASS.replace("keyboard=true", "keyboard=false"), PASS.replace("send_enabled=true", "send_enabled=false"),
    PASS.replace("send_hittable=true", "send_hittable=false"), PASS.replace("tap=hittable", "tap=coordinate"),
    PASS.replace("sent=true", "sent=unknown"), PASS.replace("tap=hittable", "tap=none"),
    PASS.replace("device=iphone-17e", "device=ipad-a16"), PASS + " stage=sign-in",
    PREFLIGHT_BLOCK.removesuffix(" stage=sign-in"), PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=sign-out"),
    PASS.replace("verdict=reachable", "verdict=covered"),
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
