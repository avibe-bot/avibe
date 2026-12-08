"""Public output and dispatch boundaries for the iOS keyboard Send proof."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/send_probe.py"
WORKFLOW = ROOT / ".github/workflows/ios-send-probe.yml"
SWIFT_TEST = ROOT / "ios/AvibeRealGateUITests/SendProbeUITests.swift"
SPEC = importlib.util.spec_from_file_location("send_probe", SCRIPT)
assert SPEC and SPEC.loader
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

DEVICES = ("iphone-17e", "iphone-18-pro-max", "ipad-a16")
PUBLIC = re.compile(r"\[send-probe\] [A-Za-z0-9_ ,=-]+")
PASS = (
    "[send-probe] device=iphone-17e keyboard=true send_found=true send_enabled=true send_hittable=true "
    "intersects_keyboard=false inside_viewport=true tap=hittable sent=true screen_w=390 screen_h=844 verdict=reachable"
)
PASS_SOFT = PASS.replace("verdict=reachable", "conversation_marker=false verdict=reachable")
PREFLIGHT_BLOCK = (
    "[send-probe] device=iphone-17e keyboard=false send_found=false send_enabled=false send_hittable=false "
    "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=390 screen_h=844 "
    "verdict=blocked stage=sign-in"
)
CONVERSATION_BLOCK = PREFLIGHT_BLOCK.replace(
    "stage=sign-in", "stage=main_bot_tab main_bot_buttons=1 bar_buttons=12"
)
MARKER_DIAG_BLOCK = PREFLIGHT_BLOCK.replace(
    "verdict=blocked stage=sign-in",
    "conversation_marker=false verdict=blocked stage=conversation_marker main_bot_buttons=0 bar_buttons=4 "
    "bar_kinds=back,actions,attach,voice composer_exists=false keyboard_up=false",
)
COMPOSER_DIAG_BLOCK = PREFLIGHT_BLOCK.replace(
    "verdict=blocked stage=sign-in",
    "conversation_marker=true verdict=blocked stage=composer "
    "bar_kinds=back,switch-bot,attach,voice composer_exists=false keyboard_up=false",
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
    for line in (PASS_SOFT, PASS_SOFT.replace("conversation_marker=false", "conversation_marker=true")):
        with_records(tmp_path, line)
        assert check_report(capsys, tmp_path, expected=0)[0] == line


@pytest.mark.parametrize("line", [
    PASS.replace("send_hittable=true", "send_hittable=false").replace("tap=hittable", "tap=coordinate")
    .replace("verdict=reachable", "verdict=covered"),
    PASS.replace("send_hittable=true", "send_hittable=false").replace("intersects_keyboard=false", "intersects_keyboard=true")
    .replace("tap=hittable sent=true", "tap=none sent=unknown").replace("verdict=reachable", "verdict=covered"),
    PASS.replace("sent=true", "sent=false").replace("verdict=reachable", "verdict=blocked stage=confirmation"),
    PREFLIGHT_BLOCK,
    PREFLIGHT_BLOCK.replace("verdict=blocked", "conversation_marker=false verdict=blocked"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=open-instance"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=unavailable").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator_target").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator_erase").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator_boot").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator_boot_timeout").replace("390", "0").replace("844", "0"),
    CONVERSATION_BLOCK,
    CONVERSATION_BLOCK.replace("main_bot_buttons=1 bar_buttons=12", "main_bot_buttons=0 bar_buttons=0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=main_bot_tab"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=conversation_marker"),
    MARKER_DIAG_BLOCK,
    MARKER_DIAG_BLOCK.replace("bar_buttons=4 bar_kinds=back,actions,attach,voice", "bar_buttons=0 bar_kinds=none"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=none"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,attach"),
    MARKER_DIAG_BLOCK.replace(
        "main_bot_buttons=0 bar_buttons=4 bar_kinds=back,actions,attach,voice",
        "main_bot_buttons=9 bar_buttons=99 bar_kinds=" + ",".join(probe.BAR_KINDS[:9]),
    ),
    COMPOSER_DIAG_BLOCK,
    COMPOSER_DIAG_BLOCK.replace("conversation_marker=true", "conversation_marker=false")
    .replace("bar_kinds=back,switch-bot,attach,voice composer_exists=false keyboard_up=false",
             "bar_kinds=none composer_exists=true keyboard_up=true"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=composer"),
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


@pytest.mark.parametrize("original", [
    *PASS.split()[1:],
    "conversation_marker=false",
    "stage=sign-in",
    "stage=main_bot_tab",
    "main_bot_buttons=0",
    "bar_buttons=4",
    "bar_kinds=back,actions,attach,voice",
    "composer_exists=false",
    "keyboard_up=false",
])
@pytest.mark.parametrize("poison", [
    "private@example.test", "https://demo.example.test", "/private/apple/result", "DEADBEEF-1234-4321-ABCD-0123456789AB",
    "::warning::label and credential", "SECRET", "true\r", "true\n::warning::private", "true✨",
    "back,evil", "unknown_token",
])
def test_every_printed_field_rejects_poison(original, poison, capsys, tmp_path):
    if original in {
        "conversation_marker=false", "main_bot_buttons=0", "bar_buttons=4",
        "bar_kinds=back,actions,attach,voice", "composer_exists=false", "keyboard_up=false",
    }:
        source = MARKER_DIAG_BLOCK
    elif original == "stage=main_bot_tab":
        source = CONVERSATION_BLOCK
    elif original.startswith("stage="):
        source = PREFLIGHT_BLOCK
    else:
        source = PASS
    name = original.split("=")[0]
    with_records(tmp_path, source.replace(original, f"{name}={poison}"))
    assert check_report(capsys, tmp_path, expected=1)[0] == INVALID


@pytest.mark.parametrize("line", [
    (PASS + "\n" + PASS + "\n").encode(), b"\xff", (PASS + "\r\n").encode(), PASS + " " * 900,
    PASS.replace("keyboard=true", "keyboard=false"), PASS.replace("send_enabled=true", "send_enabled=false"),
    PASS.replace("send_hittable=true", "send_hittable=false"), PASS.replace("tap=hittable", "tap=coordinate"),
    PASS.replace("sent=true", "sent=unknown"), PASS.replace("tap=hittable", "tap=none"),
    PASS.replace("device=iphone-17e", "device=ipad-a16"), PASS + " stage=sign-in",
    PASS + " main_bot_buttons=0 bar_buttons=0",
    PASS + " bar_kinds=none composer_exists=false keyboard_up=false",
    PASS_SOFT.replace("conversation_marker=false", "conversation_marker=unknown"),
    PREFLIGHT_BLOCK.removesuffix(" stage=sign-in"), PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=sign-out"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=conversation"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=conversation main_bot_buttons=0 bar_buttons=0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=main_bot_tab").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=conversation_marker").replace("390", "0").replace("844", "0"),
    PREFLIGHT_BLOCK + " main_bot_buttons=0 bar_buttons=0",
    PREFLIGHT_BLOCK + " bar_kinds=none composer_exists=false keyboard_up=false",
    CONVERSATION_BLOCK.replace("390", "0").replace("844", "0"),
    CONVERSATION_BLOCK + " bar_kinds=other composer_exists=false keyboard_up=false",
    CONVERSATION_BLOCK.replace("main_bot_buttons=1", "main_bot_buttons=10"),
    CONVERSATION_BLOCK.replace("main_bot_buttons=1", "main_bot_buttons=-1"),
    CONVERSATION_BLOCK.replace("main_bot_buttons=1", "main_bot_buttons=01"),
    CONVERSATION_BLOCK.replace("bar_buttons=12", "bar_buttons=100"),
    CONVERSATION_BLOCK.replace("bar_buttons=12", "bar_buttons=-1"),
    CONVERSATION_BLOCK.replace("bar_buttons=12", "bar_buttons=05"),
    CONVERSATION_BLOCK.removesuffix(" bar_buttons=12"),
    CONVERSATION_BLOCK.replace(" main_bot_buttons=1", ""),
    MARKER_DIAG_BLOCK.replace("conversation_marker=false", "conversation_marker=true"),
    MARKER_DIAG_BLOCK.replace(" bar_kinds=back,actions,attach,voice composer_exists=false keyboard_up=false", ""),
    MARKER_DIAG_BLOCK.replace(" main_bot_buttons=0 bar_buttons=4", ""),
    MARKER_DIAG_BLOCK.replace("bar_buttons=4", "bar_buttons=0"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=attach,back"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,back"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,other"),
    MARKER_DIAG_BLOCK.replace("bar_buttons=4 bar_kinds=back,actions,attach,voice",
                              "bar_buttons=10 bar_kinds=" + ",".join(probe.BAR_KINDS[:10])),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=none,back,attach,voice"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,unknown,attach,voice"),
    MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=Back,actions,attach,voice"),
    MARKER_DIAG_BLOCK.removesuffix(" keyboard_up=false"),
    COMPOSER_DIAG_BLOCK.replace("stage=composer", "stage=composer main_bot_buttons=0 bar_buttons=4"),
    COMPOSER_DIAG_BLOCK.replace("bar_kinds=back,switch-bot,attach,voice", "bar_kinds=voice,back"),
    COMPOSER_DIAG_BLOCK.replace("bar_kinds=back,switch-bot,attach,voice", "bar_kinds=back,not-allowed"),
    COMPOSER_DIAG_BLOCK.replace("bar_kinds=back,switch-bot,attach,voice", "bar_kinds=" + ",".join(probe.BAR_KINDS[:10])),
    COMPOSER_DIAG_BLOCK.removesuffix(" keyboard_up=false"),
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
    for token in (
        "testSendWithKeyboardUp", "main_bot_tab", "conversation_marker",
        "main_bot_buttons=", "bar_buttons=", "conversation_marker=",
        "bar_kinds=", "composer_exists=", "keyboard_up=", "SEND_PROBE_HEARTBEAT",
    ):
        assert token in guard
    assert "source_sha predates the Send-button probe diagnostic contract." in guard
    setup_node = next(step["with"] for step in steps if "actions/setup-node@" in step.get("uses", ""))
    assert "cache" not in setup_node and setup_node["package-manager-cache"] == "false"
    release = next(i for i, step in enumerate(steps) if "prove it excludes the hooks" in step.get("name", ""))
    sign_in, = (i for i, step in enumerate(steps) if "secrets." in str(step))
    assert release < sign_in < next(i for i, step in enumerate(steps) if step.get("name", "").startswith("Report"))
    assert set(steps[sign_in]["env"]) == {"TEST_RUNNER_GATE_EMAIL", "TEST_RUNNER_GATE_PASSWORD"}
    assert "upload-artifact" not in WORKFLOW.read_text()
    assert "always()" in steps[-2]["if"] and "always()" in steps[-1]["if"]


def test_source_sha_contract_guard_rejects_pre_diagnostic_ui_test(tmp_path):
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    guard = config["jobs"]["send-probe"]["steps"][1]["run"]
    match = re.search(r"(for token in testSendWithKeyboardUp.*?done)", guard, re.DOTALL)
    assert match
    snippet = "set -euo pipefail\n" + match[1] + "\n"

    ok = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", snippet],
        cwd=ROOT, text=True, capture_output=True,
    )
    assert ok.returncode == 0 and ok.stdout == "" and ok.stderr == ""

    old_tree = tmp_path / "old"
    old_swift = old_tree / "ios/AvibeRealGateUITests/SendProbeUITests.swift"
    old_swift.parent.mkdir(parents=True)
    for content in (
        "func testSendWithKeyboardUp() { stage = .conversation }\n",
        "func testSendWithKeyboardUp() { main_bot_tab conversation_marker main_bot_buttons= bar_buttons= }\n",
    ):
        old_swift.write_text(content, encoding="utf-8")
        rejected = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", snippet],
            cwd=old_tree, text=True, capture_output=True,
        )
        assert rejected.returncode == 1
        assert rejected.stdout == "::error::source_sha predates the Send-button probe diagnostic contract.\n"
        assert rejected.stderr == ""


def test_allowlist_and_secret_step_regex_match_report_contract():
    assert probe.DEVICES == DEVICES
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in config["jobs"]["send-probe"]["steps"] if s.get("id") == "probe")
    body = step["run"]
    assert f"for device in {' '.join(DEVICES)}; do" in body
    assert "simctl create" not in body and "simctl erase" in body
    assert "-only-testing:AvibeRealGateUITests/SendProbeUITests/testSendWithKeyboardUp" in body
    assert "grep -aEx" in body
    fields_block = re.search(r"^(bar_kind=.*?\nfields=\"[^\"]+\")$", body, re.MULTILINE | re.DOTALL)[1]
    bar_kind_match = re.search(r"^bar_kind='\(([^']+)\)'$", fields_block, re.MULTILINE)
    assert bar_kind_match and tuple(bar_kind_match[1].split("|")) == probe.BAR_KINDS
    fields = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", fields_block + '\nprintf "%s" "$fields"'],
        text=True, capture_output=True, check=True,
    ).stdout
    pattern = r"\[send-probe\] device=iphone-17e " + fields
    grammar = re.compile(pattern)
    valid_lines = [
        PASS,
        PASS_SOFT,
        PASS_SOFT.replace("conversation_marker=false", "conversation_marker=true"),
        PREFLIGHT_BLOCK,
        PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=main_bot_tab"),
        PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=conversation_marker"),
        CONVERSATION_BLOCK,
        CONVERSATION_BLOCK.replace("main_bot_buttons=1 bar_buttons=12", "main_bot_buttons=0 bar_buttons=0"),
        MARKER_DIAG_BLOCK,
        MARKER_DIAG_BLOCK.replace("bar_buttons=4 bar_kinds=back,actions,attach,voice", "bar_buttons=0 bar_kinds=none"),
        MARKER_DIAG_BLOCK.replace(
            "main_bot_buttons=0 bar_buttons=4 bar_kinds=back,actions,attach,voice",
            "main_bot_buttons=9 bar_buttons=99 bar_kinds=" + ",".join(probe.BAR_KINDS[:9]),
        ),
        COMPOSER_DIAG_BLOCK,
        PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=composer"),
    ]
    invalid_lines = [
        *(PASS.replace(field, field + "PRIVATE") for field in PASS.split()[1:]),
        PASS_SOFT.replace("conversation_marker=false", "conversation_marker=unknown"),
        CONVERSATION_BLOCK.replace("main_bot_buttons=1", "main_bot_buttons=10"),
        CONVERSATION_BLOCK.replace("main_bot_buttons=1", "main_bot_buttons=00"),
        CONVERSATION_BLOCK.replace("bar_buttons=12", "bar_buttons=100"),
        CONVERSATION_BLOCK.replace("bar_buttons=12", "bar_buttons=05"),
        CONVERSATION_BLOCK.removesuffix(" bar_buttons=12"),
        CONVERSATION_BLOCK.replace("stage=main_bot_tab", "stage=conversation"),
        CONVERSATION_BLOCK + " bar_kinds=none composer_exists=false keyboard_up=false",
        MARKER_DIAG_BLOCK.replace("conversation_marker=false", "conversation_marker=true"),
        MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,evil,attach,voice"),
        MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=back,other"),
        MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=none,back"),
        MARKER_DIAG_BLOCK.replace("bar_kinds=back,actions,attach,voice", "bar_kinds=" + ",".join(probe.BAR_KINDS[:10])),
        MARKER_DIAG_BLOCK.replace(" bar_kinds=back,actions,attach,voice composer_exists=false keyboard_up=false", ""),
        MARKER_DIAG_BLOCK.removesuffix(" keyboard_up=false"),
        COMPOSER_DIAG_BLOCK.replace("bar_kinds=back,switch-bot,attach,voice", "bar_kinds=secret"),
        COMPOSER_DIAG_BLOCK.replace("stage=composer", "stage=composer main_bot_buttons=0 bar_buttons=4"),
        PREFLIGHT_BLOCK.replace("stage=sign-in", "stage=simulator_boot"),
        PREFLIGHT_BLOCK + " main_bot_buttons=0 bar_buttons=0",
        PREFLIGHT_BLOCK + " bar_kinds=none composer_exists=false keyboard_up=false",
        "prefix " + PASS,
        PASS + " trailing",
    ]
    for line in valid_lines:
        assert grammar.fullmatch(line), line
        grep = subprocess.run(
            ["grep", "-aEx", pattern], input=line + "\n", text=True, capture_output=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        assert grep.returncode == 0 and grep.stdout == line + "\n", line
    for line in invalid_lines:
        assert not grammar.fullmatch(line), line
        grep = subprocess.run(
            ["grep", "-aEx", pattern], input=line + "\n", text=True, capture_output=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        assert grep.returncode != 0 and grep.stdout == "", line
    assert not grammar.fullmatch(PREFLIGHT_BLOCK + "\nsecret")
    multiline_grep = subprocess.run(
        ["grep", "-aEx", pattern], input=PREFLIGHT_BLOCK + "\nsecret\n", text=True, capture_output=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert multiline_grep.returncode == 0 and multiline_grep.stdout == PREFLIGHT_BLOCK + "\n"
    swift_source = SWIFT_TEST.read_text(encoding="utf-8")
    for token in (
        "main_bot_tab", "conversation_marker", "main_bot_buttons=", "bar_buttons=",
        "conversation_marker=", "bar_kinds=", "composer_exists=", "keyboard_up=",
        "6 * 60", "SEND_PROBE_HEARTBEAT", "isOnConversationPage", "knownBarControls",
    ):
        assert token in swift_source
    # Existence predicates only: never read raw button.label in SendProbeUITests.
    assert ".label." not in swift_source and "button.label" not in swift_source


def workflow_python(delimiter: str) -> str:
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    for step in config["jobs"]["send-probe"]["steps"]:
        body = step.get("run", "")
        match = re.search(rf"<<'{delimiter}'[^\n]*\n(.*?)^{delimiter}$", body, re.MULTILINE | re.DOTALL)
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
    sleeps = []

    def run_stub(argv, **kwargs):
        assert not work.exists()
        calls.append((argv[2], argv[3][7], kwargs["timeout"]))
        # Device 1: both erases fail (first times out, retry exits 1) -> erase_failed.
        if argv[2] == "erase" and argv[3][7] == "1":
            if sum(1 for action, dev, _ in calls if action == "erase" and dev == "1") == 1:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 1)
        # Device 2: first erase fails, retry after 10s succeeds -> no erase_failed.
        if argv[2] == "erase" and argv[3][7] == "2":
            if sum(1 for action, dev, _ in calls if action == "erase" and dev == "2") == 1:
                return subprocess.CompletedProcess(argv, 1)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run_stub)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(sys, "argv", ["cleanup", str(work)])
    with pytest.raises(SystemExit) as exit_result:
        exec(compile(workflow_python("CLEANUP"), "<workflow cleanup>", "exec"), {})
    assert exit_result.value.code == 1
    assert calls == [
        ("shutdown", "1", 60), ("shutdown", "1", 60), ("erase", "1", 60), ("erase", "1", 60),
        ("shutdown", "2", 60), ("shutdown", "2", 60), ("erase", "2", 60), ("erase", "2", 60),
        ("shutdown", "3", 60), ("shutdown", "3", 60), ("erase", "3", 60),
    ]
    assert sleeps == [10, 10]
    assert capsys.readouterr().out == "[send-probe-cleanup] device=iphone-17e status=erase_failed\n"


def test_wait_simulator_settled_polls_silently_until_shutdown_or_deadline(monkeypatch, capsys):
    target = "00000001-1234-4321-ABCD-0123456789AB"
    script = compile(workflow_python("SETTLE"), "<workflow settle>", "exec")

    def run_settle(responses, *, budget=60):
        idx = 0
        now = [0.0]
        killed = []
        drain_timeouts = []
        closed = []
        wait_timeouts = []

        class FakePipe:
            def close(self):
                closed.append(True)

        class FakePopen:
            def __init__(self, argv, **kwargs):
                assert argv == ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"]
                assert kwargs["start_new_session"] is True
                self.pid = 4242
                self.returncode = 0
                self.stdout = FakePipe()
                self._response = responses[min(idx, len(responses) - 1)]
                self._timed_out = False

            def communicate(self, timeout=None):
                nonlocal idx
                assert timeout is not None
                if not self._timed_out:
                    idx += 1
                    if self._response in ("timeout", "hung_drain"):
                        self._timed_out = True
                        now[0] += timeout
                        raise subprocess.TimeoutExpired(["simctl"], timeout)
                else:
                    drain_timeouts.append(timeout)
                    if self._response == "hung_drain":
                        now[0] += timeout
                        raise subprocess.TimeoutExpired(["simctl"], timeout)
                    return b"", b""
                if isinstance(self._response, tuple):
                    self.returncode, payload = self._response
                    return payload, b""
                return b"", b""

            def wait(self, timeout=None):
                wait_timeouts.append(timeout)
                return 0

        def fake_sleep(seconds):
            now[0] += seconds

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        monkeypatch.setattr(time, "sleep", fake_sleep)
        monkeypatch.setattr(sys, "argv", ["settle", target.lower(), str(budget)])
        with pytest.raises(SystemExit) as exit_result:
            exec(script, {})
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""
        return exit_result.value.code, killed, drain_timeouts, closed, wait_timeouts

    def payload(state: str) -> bytes:
        return json.dumps({
            "devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [{"udid": target, "state": state}]}
        }).encode("utf-8")

    # Polls across Booted -> Shutting Down -> transient failure/malformed JSON -> Shutdown and exits 0.
    code, killed, drain_timeouts, _, _ = run_settle([
        (0, payload("Booted")),
        (0, payload("Shutting Down")),
        (0, b"[]"),
        (1, b""),
        (0, payload("Shutdown")),
    ])
    assert code == 0 and killed == [] and drain_timeouts == []

    # Never leaves Booted/timeout within budget -> kills process group, bounds drain, and exits 1.
    code, killed, drain_timeouts, closed, _ = run_settle(["timeout", (0, payload("Booted"))], budget=20)
    assert code == 1 and killed and killed[0][0] == 4242
    assert drain_timeouts and all(0 < t <= 5.0 for t in drain_timeouts)
    assert closed

    # Descendant holding stdout open after SIGKILL: bounded drain times out, closes stdout, exits 1 promptly.
    code, killed, drain_timeouts, closed, wait_timeouts = run_settle(["hung_drain"], budget=60)
    assert code == 1 and killed == [(4242, 9)]
    assert drain_timeouts == [5.0]
    assert closed and wait_timeouts == [1.0]


def _make_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run_probe_shell_scenario(tmp_path: Path, targets: dict[str, str], xcrun_body: str, xcodebuild_body: str):
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in config["jobs"]["send-probe"]["steps"] if s.get("id") == "probe")
    work = tmp_path / "ios-send-probe"
    work.mkdir()
    (work / "origin").write_text("https://health-demo-app.avibe.bot", encoding="ascii")
    (work / "spec").write_text(str(work / "fake.xctestrun"), encoding="ascii")
    (work / "send_probe.py").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    for device, udid in targets.items():
        (work / f"{device}.target").write_text(udid, encoding="ascii")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_xcrun = bin_dir / "xcrun"
    fake_xcodebuild = bin_dir / "xcodebuild"
    fake_sleep = bin_dir / "sleep"
    _make_executable(fake_xcrun, xcrun_body)
    _make_executable(fake_xcodebuild, xcodebuild_body)
    _make_executable(fake_sleep, "#!/bin/sh\nexit 0\n")

    script = (
        step["run"]
        .replace("/usr/bin/xcrun", str(fake_xcrun))
        .replace("/usr/bin/xcodebuild", str(fake_xcodebuild))
        .replace("/usr/bin/python3", sys.executable)
        .replace("sleep 10", f"{fake_sleep} 10")
        .replace('wait_simulator_settled "$prev_sim" 60', 'wait_simulator_settled "$prev_sim" 1')
        .replace("time.sleep(sleep_for)", "time.sleep(min(0.05, sleep_for))")
    )
    env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "TEST_RUNNER_GATE_EMAIL": "ci@example.test",
        "TEST_RUNNER_GATE_PASSWORD": "secret",
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env, text=True, capture_output=True, check=False,
    )
    return work, result


def test_probe_shell_splits_simulator_stages_and_retries_cleanup(tmp_path, capsys):
    sim1 = "00000001-1234-4321-ABCD-0123456789AB"
    sim2 = "00000002-1234-4321-ABCD-0123456789AB"
    sim3 = "00000003-1234-4321-ABCD-0123456789AB"
    log = tmp_path / "xcrun.log"
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"sim1_erases": 0, "sim1_lists": 0}), encoding="utf-8")

    xcrun_body = f"""#!{sys.executable}
import json, sys
from pathlib import Path
log = Path({str(log)!r})
state_path = Path({str(state)!r})
state = json.loads(state_path.read_text())
args = sys.argv[1:]
with log.open("a") as f:
    f.write(" ".join(args) + "\\n")
if args[:4] == ["simctl", "list", "devices", "--json"]:
    state["sim1_lists"] += 1
    state_path.write_text(json.dumps(state))
    sim1_state = "Booted" if state["sim1_lists"] == 1 else ("Shutting Down" if state["sim1_lists"] == 2 else "Shutdown")
    print(json.dumps({{"devices": {{"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
        {{"udid": {sim1!r}, "state": sim1_state}},
        {{"udid": {sim2!r}, "state": "Shutdown"}},
        {{"udid": {sim3!r}, "state": "Shutdown"}},
    ]}}}}))
    sys.exit(0)
if args[:2] == ["simctl", "erase"]:
    if args[2] == {sim1!r}:
        state["sim1_erases"] += 1
        state_path.write_text(json.dumps(state))
        # Pre-test erase (#1) succeeds; first clean_device erase (#2) fails; retry (#3) succeeds.
        sys.exit(1 if state["sim1_erases"] == 2 else 0)
    if args[2] == {sim2!r}:
        sys.exit(1)
if args[:2] == ["simctl", "bootstatus"] and args[2] == {sim3!r}:
    sys.exit(124)
sys.exit(0)
"""
    xcodebuild_body = f"""#!{sys.executable}
import os, sys
dev = os.environ["TEST_RUNNER_SEND_PROBE_DEVICE"]
print(f"[send-probe] device={{dev}} keyboard=false send_found=false send_enabled=false send_hittable=false "
      f"intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=390 screen_h=844 "
      f"conversation_marker=false verdict=blocked stage=conversation_marker main_bot_buttons=0 bar_buttons=4 "
      f"bar_kinds=back,actions,attach,voice composer_exists=false keyboard_up=false")
sys.exit(0)
"""
    work, result = _run_probe_shell_scenario(
        tmp_path,
        {"iphone-17e": sim1, "iphone-18-pro-max": sim2, "ipad-a16": sim3},
        xcrun_body,
        xcodebuild_body,
    )
    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert not (work / "iphone-17e.sim").exists()
    lines = check_report(capsys, work, expected=1)
    assert lines[0].endswith(
        "screen_w=390 screen_h=844 conversation_marker=false verdict=blocked stage=conversation_marker "
        "main_bot_buttons=0 bar_buttons=4 bar_kinds=back,actions,attach,voice composer_exists=false keyboard_up=false"
    )
    assert lines[1].endswith("screen_w=0 screen_h=0 verdict=blocked stage=simulator_erase")
    assert lines[2].endswith("screen_w=0 screen_h=0 verdict=blocked stage=simulator_boot_timeout")
    xcrun_calls = log.read_text(encoding="utf-8").splitlines()
    # sim1 clean_device ran two shutdowns and retried erase after failure.
    assert xcrun_calls.count(f"simctl shutdown {sim1}") == 3
    assert xcrun_calls.count(f"simctl erase {sim1}") == 3


def test_probe_shell_blocks_bad_target_boot_failure_and_unsettled_previous_sim(tmp_path, capsys):
    sim2 = "00000002-1234-4321-ABCD-0123456789AB"
    sim3 = "00000003-1234-4321-ABCD-0123456789AB"
    log = tmp_path / "xcrun.log"
    xcrun_body = f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(log)!r}).open("a") as f:
    f.write(" ".join(args) + "\\n")
if args[:4] == ["simctl", "list", "devices", "--json"]:
    print(json.dumps({{"devices": {{"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
        {{"udid": {sim2!r}, "state": "Booted"}},
        {{"udid": {sim3!r}, "state": "Shutdown"}},
    ]}}}}))
    sys.exit(0)
if args[:2] == ["simctl", "bootstatus"] and args[2] == {sim2!r}:
    sys.exit(1)
sys.exit(0)
"""
    xcodebuild_body = "#!/bin/sh\nexit 1\n"
    work, result = _run_probe_shell_scenario(
        tmp_path,
        {"iphone-17e": "not-a-uuid", "iphone-18-pro-max": sim2, "ipad-a16": sim3},
        xcrun_body,
        xcodebuild_body,
    )
    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    lines = check_report(capsys, work, expected=1)
    assert lines[0].endswith("screen_w=0 screen_h=0 verdict=blocked stage=simulator_target")
    assert lines[1].endswith("screen_w=0 screen_h=0 verdict=blocked stage=simulator_boot")
    assert lines[2].endswith("screen_w=0 screen_h=0 verdict=blocked stage=simulator_boot")
    xcrun_calls = log.read_text(encoding="utf-8").splitlines()
    # sim3 was never erased or booted because sim2 never settled.
    assert not any(sim3 in call for call in xcrun_calls)


def test_probe_shell_sigterm_during_settle_does_not_erase_untouched_next_simulator(tmp_path):
    sim1 = "00000001-1234-4321-ABCD-0123456789AB"
    sim2 = "00000002-1234-4321-ABCD-0123456789AB"
    sim3 = "00000003-1234-4321-ABCD-0123456789AB"
    log = tmp_path / "xcrun.log"
    waiting_flag = tmp_path / "waiting-settle"

    xcrun_body = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
args = sys.argv[1:]
with Path({str(log)!r}).open("a") as f:
    f.write(" ".join(args) + "\\n")
if args[:4] == ["simctl", "list", "devices", "--json"]:
    Path({str(waiting_flag)!r}).write_text("1")
    print(json.dumps({{"devices": {{"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
        {{"udid": {sim1!r}, "state": "Booted"}},
        {{"udid": {sim2!r}, "state": "Shutdown"}},
        {{"udid": {sim3!r}, "state": "Shutdown"}},
    ]}}}}))
    sys.exit(0)
sys.exit(0)
"""
    xcodebuild_body = f"""#!{sys.executable}
import os, sys
dev = os.environ["TEST_RUNNER_SEND_PROBE_DEVICE"]
print(f"[send-probe] device={{dev}} keyboard=false send_found=false send_enabled=false send_hittable=false "
      f"intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=390 screen_h=844 "
      f"verdict=blocked stage=main_bot_tab")
sys.exit(0)
"""
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in config["jobs"]["send-probe"]["steps"] if s.get("id") == "probe")
    work = tmp_path / "ios-send-probe"
    work.mkdir()
    (work / "origin").write_text("https://health-demo-app.avibe.bot", encoding="ascii")
    (work / "spec").write_text(str(work / "fake.xctestrun"), encoding="ascii")
    (work / "send_probe.py").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    for device, udid in {"iphone-17e": sim1, "iphone-18-pro-max": sim2, "ipad-a16": sim3}.items():
        (work / f"{device}.target").write_text(udid, encoding="ascii")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_xcrun = bin_dir / "xcrun"
    fake_xcodebuild = bin_dir / "xcodebuild"
    fake_sleep = bin_dir / "sleep"
    _make_executable(fake_xcrun, xcrun_body)
    _make_executable(fake_xcodebuild, xcodebuild_body)
    _make_executable(fake_sleep, "#!/bin/sh\nexit 0\n")

    script = (
        step["run"]
        .replace("/usr/bin/xcrun", str(fake_xcrun))
        .replace("/usr/bin/xcodebuild", str(fake_xcodebuild))
        .replace("/usr/bin/python3", sys.executable)
        .replace("sleep 10", f"{fake_sleep} 10")
        .replace("time.sleep(sleep_for)", "time.sleep(min(0.1, sleep_for))")
    )
    env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "TEST_RUNNER_GATE_EMAIL": "ci@example.test",
        "TEST_RUNNER_GATE_PASSWORD": "secret",
    }
    proc = subprocess.Popen(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not waiting_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert waiting_flag.exists(), "probe shell never reached wait_simulator_settled"
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
    assert proc.returncode != 0
    assert stdout == ""
    assert not any(secret in stderr for secret in (sim1, sim2, sim3, "ci@example.test", "secret"))
    assert not (work / "iphone-18-pro-max.sim").exists()
    xcrun_calls = log.read_text(encoding="utf-8").splitlines()
    assert not any(sim2 in call for call in xcrun_calls)
    assert not any(sim3 in call for call in xcrun_calls)


def test_probe_shell_timeout_preserves_flushed_line_or_heartbeat_and_rejects_poison(tmp_path, capsys):
    sim1 = "00000001-1234-4321-ABCD-0123456789AB"
    sim2 = "00000002-1234-4321-ABCD-0123456789AB"
    sim3 = "00000003-1234-4321-ABCD-0123456789AB"
    xcrun_body = f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if args[:4] == ["simctl", "list", "devices", "--json"]:
    print(json.dumps({{"devices": {{"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
        {{"udid": {sim1!r}, "state": "Shutdown"}},
        {{"udid": {sim2!r}, "state": "Shutdown"}},
        {{"udid": {sim3!r}, "state": "Shutdown"}},
    ]}}}}))
sys.exit(0)
"""
    # All three xcodebuild invocations exit 124 (simulated 540s timeout):
    # - iphone-17e already flushed a valid blocked line to stdout (raw.log) -> preserved over timeout.
    # - iphone-18-pro-max flushed a semantically malformed blocked line (bar_kinds=attach,back out of canonical order)
    #   plus a valid 480s heartbeat -> send_probe.py rejects the raw line and preserves the heartbeat.
    # - ipad-a16 printed a reachable line (not trusted on 124) and wrote poisoned data to heartbeat -> stage=timeout.
    xcodebuild_body = f"""#!{sys.executable}
import os, sys
from pathlib import Path
dev = os.environ["TEST_RUNNER_SEND_PROBE_DEVICE"]
hb = Path(os.environ["TEST_RUNNER_SEND_PROBE_HEARTBEAT"])
if dev == "iphone-17e":
    print("[send-probe] device=iphone-17e keyboard=false send_found=false send_enabled=false send_hittable=false "
          "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=390 screen_h=844 "
          "conversation_marker=false verdict=blocked stage=open-instance")
elif dev == "iphone-18-pro-max":
    print("[send-probe] device=iphone-18-pro-max keyboard=false send_found=false send_enabled=false send_hittable=false "
          "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=440 screen_h=956 "
          "conversation_marker=false verdict=blocked stage=conversation_marker main_bot_buttons=0 bar_buttons=4 "
          "bar_kinds=attach,back composer_exists=false keyboard_up=false")
    hb.write_text(
        "[send-probe] device=iphone-18-pro-max keyboard=false send_found=false send_enabled=false send_hittable=false "
        "intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown screen_w=440 screen_h=956 "
        "conversation_marker=false verdict=blocked stage=sign-in\\n",
        encoding="utf-8",
    )
elif dev == "ipad-a16":
    print("[send-probe] device=ipad-a16 keyboard=true send_found=true send_enabled=true send_hittable=true "
          "intersects_keyboard=false inside_viewport=true tap=hittable sent=true screen_w=375 screen_h=667 "
          "conversation_marker=false verdict=reachable")
    hb.write_text("::error::private@example.test\\n", encoding="utf-8")
sys.exit(124)
"""
    work, result = _run_probe_shell_scenario(
        tmp_path,
        {"iphone-17e": sim1, "iphone-18-pro-max": sim2, "ipad-a16": sim3},
        xcrun_body,
        xcodebuild_body,
    )
    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert not (work / "heartbeat.record").exists()
    lines = check_report(capsys, work, expected=1)
    assert lines[0].endswith("screen_w=390 screen_h=844 conversation_marker=false verdict=blocked stage=open-instance")
    assert lines[1].endswith("screen_w=440 screen_h=956 conversation_marker=false verdict=blocked stage=sign-in")
    assert lines[2].endswith("screen_w=0 screen_h=0 verdict=blocked stage=timeout")


def test_existing_ipad_is_required_and_report_preserves_observed_size(tmp_path, capsys):
    with_records(tmp_path)
    ipad = tmp_path / "ipad-a16.record"
    ipad.write_text(PASS.replace("iphone-17e", "ipad-a16").replace("390", "375").replace("844", "667") + "\n")
    assert "screen_w=375 screen_h=667" in check_report(capsys, tmp_path, expected=0)[2]
    ipad.unlink()
    assert check_report(capsys, tmp_path, expected=1)[2].endswith("verdict=blocked stage=setup")
