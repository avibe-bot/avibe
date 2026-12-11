"""Public boundary for the review rehearsal's crash-report reader."""

import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import time

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/helper_crash_report.py"


def write_ips(path, modified, process, image, *symbols, **fields):
    body = {
        "procName": process,
        "exception": {"type": "EXC_CRASH", "signal": "SIGABRT", "codes": "0x0000000000000000, 0x0000000000000000"},
        "termination": {"namespace": "SIGNAL", "indicator": "Abort trap: 6"},
        "faultingThread": 0,
        "threads": [{"frames": [{"imageIndex": 0, "symbol": symbol} for symbol in symbols]}],
        "usedImages": [{"name": image, "path": "/Users/synthetic/private"}],
        **fields,
    }
    path.write_text('{"bug_type":"309"}\n' + json.dumps(body), encoding="utf-8")
    os.utime(path, (modified, modified))


def summarize(tmp_path, receipt=b"true 134\n", window="90"):
    state = tmp_path / "state"
    if receipt is not None:
        state.write_bytes(receipt)
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "rehearsal", str(state)], capture_output=True, text=True, timeout=5,
        env={"HOME": str(tmp_path), "CRASH_REPORT_DIR": str(tmp_path), "EVIDENCE_WINDOW_SECONDS": window},
    )
    assert (result.returncode, result.stderr) == (0, "")
    return result.stdout.splitlines()


@pytest.mark.parametrize(("process", "image", "symbol"), [
    ("AvibeRealGateUITests-Runner", "XCTest", "XCTMain"),
    ("Avibe", "Avibe.debug.dylib", "main"),
    ("xctest", "xctest", "start"),
    ("testmanagerd", "libxpc.dylib", "__pthread_kill"),
])
def test_newest_exact_report_inside_the_window(tmp_path, process, image, symbol):
    now = time.time()
    for name, modified in [
        (f"{process}-2026-12-11-190000.ips", now - 10),
        (f"{process}-2026-12-11-192000-2.ips", now - 70),  # filename order isn't mtime order
        (f"{process}-2026-12-11-192500.ips", now - 200),
        (f"{process}-2026-12-11-192600.ips", now + 15),
        (f"{process}Extra-2026-12-11-192600.ips", now - 1),
        (f"{process}-2026-12-11-192600-private.ips", now - 1),
    ]:
        write_ips(tmp_path / name, modified, process, image, symbol if modified == now - 10 else "abort")
    (tmp_path / f"{process}-2026-12-11-192700.ips").symlink_to(tmp_path / f"{process}-2026-12-11-192600-private.ips")
    prefix = f"[crash-report] process={process} "
    assert summarize(tmp_path) == [
        "[crash-report] simulator_booted=true wait_signal=SIGABRT",
        prefix + "exception type: EXC_CRASH signal: SIGABRT",
        prefix + "exception codes: 0x0 0x0",
        prefix + "termination namespace: SIGNAL indicator: Abort trap: 6",
        prefix + f"frame 0 {image}+{symbol}",
    ]


def test_report_data_cannot_supply_free_text_even_if_it_uses_the_safe_charset(tmp_path):
    process = "AvibeRealGateUITests-Runner"
    prefix = f"[crash-report] process={process} "
    write_ips(
        tmp_path / f"{process}-2026-12-11-192600.ips", time.time(), process, "CanaryImage2026",
        "/Users/synthetic/private password=canary owner@example.org https://test.invalid 192.0.2.99",
        "/tmp/private", "password=canary", "owner@example.org", "https://test.invalid", "192.0.2.99",
        "CanaryPassword2026", "Bearer private opaque token", "::warning::injected\nXCTMain", {},
        "XCTMain", "XCTMain", "abort",  # the 13th frame is never printed
        exception={"type": "EXC_Canary2026", "signal": "CanarySignal", "codes": "0x1, 0x1234"},
        termination={"namespace": "CanaryNamespace", "indicator": "CanaryPassword2026"},
        asi={"secret": "never print"},
    )
    assert summarize(tmp_path)[1:] == [
        prefix + "exception type: - signal: -", prefix + "exception codes: 0x1 0x-",
        prefix + "termination namespace: - indicator: -",
        *(prefix + f"frame {index} -+-" for index in range(10)),
        prefix + "frame 10 -+XCTMain", prefix + "frame 11 -+XCTMain",
    ]


@pytest.mark.parametrize(("receipt", "simulator_line"), [
    (None, "unknown xcodebuild=not_observed"),
    (b"false 65\n", "false exit=65"),
    (b"true 255\n", "true exit=255"),
    (b"true -\n", "true xcodebuild=not_observed"),
    (b"false 256\n", "false xcodebuild=not_observed"),
    (b"true 65\n::error::secret\n", "unknown xcodebuild=not_observed"),
])
def test_no_in_window_reports_and_only_closed_simulator_and_exit_status(tmp_path, receipt, simulator_line):
    write_ips(tmp_path / "Avibe-2026-12-11-192600.ips", time.time() - 91, "Avibe", "Avibe", "main")
    assert summarize(tmp_path, receipt) == [f"[crash-report] simulator_booted={simulator_line}", "[crash-report] none"]


@pytest.mark.parametrize(("state", "expected"), [("Booted", "true"), ("Shutdown", "false"), ("private token", "unknown")])
def test_simulator_snapshot_projects_only_the_selected_device_state(monkeypatch, state, expected):
    helper = runpy.run_path(str(SCRIPT))

    def simctl(args, *, stdout, stderr, stdin, timeout, check):
        assert args == ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"]
        assert (stdout, stderr, stdin, timeout, check) == (subprocess.PIPE, subprocess.DEVNULL, subprocess.DEVNULL, 5, True)
        inventory = {"devices": {"private-runtime": [
            {"udid": "another-device", "state": "Booted"},
            {"udid": "selected-device", "state": state, "name": "private name"},
        ]}}
        return subprocess.CompletedProcess(args, 0, json.dumps(inventory).encode())

    monkeypatch.setattr(subprocess, "run", simctl)
    assert helper["simulator_booted"]("selected-device") == expected
    assert helper["simulator_booted"]("missing-device") == "unknown"


def test_failure_step_uses_the_workflow_revision_and_only_reads_the_diagnostic_receipt(tmp_path):
    workflow = yaml.load((ROOT / ".github/workflows/ios-review-rehearsal.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["rehearsal"]["steps"]
    publish, diagnose, sweep = (next(i for i, step in enumerate(steps) if step.get(key) == value) for key, value in (
        ("id", "signin"), ("name", "Print closed crash evidence after a failed rehearsal"), ("id", "final-cleanup"),
    ))
    assert publish < diagnose < sweep
    step = steps[diagnose]
    assert "env" not in step and "uses" not in step
    assert all(token in step["if"] for token in ("always()", "failure()"))
    # Only the diagnostic receipt exists: no raw log, result bundle, or App output can help it.
    (tmp_path / "xctest-state").write_text("false 65\n")
    git = tmp_path / "git"
    git.write_text('#!/bin/bash\n[[ "$*" == "show trusted-sha:ios/scripts/helper_crash_report.py" ]] || exit 1\n'
                   f'exec /bin/cat {shlex.quote(str(SCRIPT))}\n')
    git.chmod(0o700)
    shell = step["run"].replace("/usr/bin/python3", shlex.quote(sys.executable))
    env = {"PRIVATE_DIR": str(tmp_path), "HOME": str(tmp_path), "GITHUB_SHA": "trusted-sha",
           "REHEARSAL_EVIDENCE_START": str(int(time.time()) - 100), "PATH": str(tmp_path)}
    result = subprocess.run(["/bin/bash", "-ec", shell], env=env, capture_output=True, text=True, timeout=5)
    assert (result.returncode, result.stdout.splitlines(), result.stderr) == (
        0, ["[crash-report] simulator_booted=false exit=65", "[crash-report] none"], "",
    )
    result = subprocess.run(["/bin/bash", "-ec", shell], env={**env, "GITHUB_SHA": "other-sha"},
                            capture_output=True, text=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (0, "[crash-report] unavailable\n", "")


def test_unreadable_newest_is_not_report_absence_or_a_reason_to_print_an_older_report(tmp_path):
    write_ips(tmp_path / "Avibe-2026-12-11-192500.ips", time.time() - 20, "Avibe", "Avibe", "main")
    (tmp_path / "Avibe-2026-12-11-192600.ips").write_text("not JSON: password=secret", encoding="utf-8")
    assert summarize(tmp_path)[1:] == ["[crash-report] process=Avibe unreadable"]
    assert summarize(tmp_path, window="bad")[1:] == ["[crash-report] window unavailable"]
