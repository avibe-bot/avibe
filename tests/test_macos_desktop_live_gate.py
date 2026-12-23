"""Focused contract tests for the standing macOS Desktop live gate."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from unittest import mock
import pytest
import yaml

from scripts import run_macos_desktop_live_gate as gate

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/macos-desktop-live-gate.yml"


@pytest.mark.parametrize(("tag", "mode", "desktop_ver", "pkg_ver"), [("v3.2.14", "stable", "3.2.14", "3.2.14"), ("v3.2.15", "stable", "3.2.15", "3.2.15"), ("gh-v3.2.15rc12", "rc", "3.2.15-rc.12", "3.2.15rc12")])
def test_parse_release_tag_derives_canonical_macos_dmg_url(tag: str, mode: str, desktop_ver: str, pkg_ver: str) -> None:
    spec = gate.parse_release_tag(tag)
    assert (spec.mode, spec.desktop_version, spec.package_version) == (mode, desktop_ver, pkg_ver)
    assert spec.dmg_url == f"https://github.com/avibe-bot/avibe/releases/download/{tag}/Avibe_{desktop_ver}_aarch64-apple-darwin.dmg"


@pytest.mark.parametrize("bad_tag", ["", "3.2.14", "v3.2.14\n", "v3.2.14rc1", "gh-v3.2.15", "gh-v3.2.15rc0", "v3.2.14;id", "../v3.2.14"])
def test_parse_release_tag_rejects_non_canonical_tags(bad_tag: str) -> None:
    with pytest.raises(gate.GateError) as exc:
        gate.parse_release_tag(bad_tag, "invalid_target_tag")
    assert exc.value.code == "invalid_target_tag"


@pytest.mark.parametrize(("prev_tag", "target_tag", "expected_action"), [("v3.2.14", "gh-v3.2.15rc12", "prerelease_opt_in"), ("gh-v3.2.15rc11", "gh-v3.2.15rc12", "rc_explicit_check"), ("gh-v3.2.15rc12", "v3.2.15", "rc_explicit_check"), ("v3.2.14", "v3.2.15", "stable_explicit_check")])
def test_plan_self_update_selects_check_action(prev_tag: str, target_tag: str, expected_action: str) -> None:
    assert gate.plan_self_update(prev_tag, target_tag)["check_action"] == expected_action


@pytest.mark.parametrize(("prev_tag", "target_tag"), [("v3.2.15", "v3.2.15"), ("v3.2.15", "gh-v3.2.15rc12"), ("gh-v3.2.15rc12", "gh-v3.2.15rc11"), ("v3.2.15", "v3.2.14")])
def test_plan_self_update_rejects_non_forward_targets(prev_tag: str, target_tag: str) -> None:
    with pytest.raises(gate.GateError) as exc:
        gate.plan_self_update(prev_tag, target_tag)
    assert exc.value.code == "target_not_forward_from_previous"


def test_evaluate_single_runtime_and_zombie_reaping() -> None:
    good = [
        {"pid": 100, "role": "desktop_app", "runtime_slot": None},
        {"pid": 200, "role": "runtime_service", "runtime_slot": "3.2.15rc12/2ad7dd16279359c1"},
        {"pid": 201, "role": "runtime_ui", "runtime_slot": "3.2.15rc12/2ad7dd16279359c1"},
    ]
    assert gate.evaluate_single_runtime(good, "3.2.15rc12/2ad7dd16", 100) == {
        "app": 100, "service": 200, "ui": 201, "slots": ["3.2.15rc12/2ad7dd16279359c1"],
    }
    with pytest.raises(gate.GateError) as exc:
        gate.evaluate_single_runtime([*good, {"pid": 199, "role": "runtime_service", "runtime_slot": "3.2.14/39ab417e"}], "3.2.15rc12/2ad7dd16", 100)
    assert exc.value.code == "process_invariant_failed"
    exited = mock.Mock(pid=100)
    exited.poll.return_value = 0
    with mock.patch.object(gate.base, "pid_alive", return_value=True):
        assert gate._is_pid_running(100, exited) is False


def test_workflow_security_boundaries() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    on_block = doc.get("on", doc.get(True))
    assert set(on_block.keys()) == {"workflow_dispatch"}
    assert set(on_block["workflow_dispatch"]["inputs"].keys()) == {"previous_tag", "target_tag"}
    assert doc["permissions"] == {"contents": "read"}
    assert set(doc["jobs"].keys()) == {"relaunch", "self-update"}
    assert not re.search(r"\bsecrets\.[A-Za-z0-9_]", raw)
    for job in doc["jobs"].values():
        assert job["runs-on"] == "macos-26"
        assert "refs/heads/master" in job["if"]
        assert "workflow_dispatch" in job["if"]


def test_cleanup_case_kills_only_recorded_runtime_pids(tmp_path: Path) -> None:
    rows = [{"pid": 101, "role": "desktop_app"}, {"pid": 202, "role": "runtime_service"}, {"pid": 303, "role": "other"}, {"pid": 404, "role": "desktop_app"}]
    killed: list[tuple[int, int]] = []
    with mock.patch.object(gate.intel_smoke, "stop_bundled_runtime") as stop_rt, mock.patch.object(gate, "_ps_case", return_value=rows), mock.patch.object(gate.os, "kill", side_effect=lambda p, s: killed.append((p, s))), mock.patch.object(gate.time, "sleep"):
        gate._cleanup_case(tmp_path, tmp_path, [{"runtime_version": "3.2.15rc12"}], {}, {101, 202, 303, 999})
    assert stop_rt.call_count == 1
    assert killed == [(101, 15), (202, 15), (101, 9), (202, 9)]


@pytest.mark.skipif(sys.platform != "darwin", reason="osacompile is macOS-only")
@pytest.mark.parametrize("name", ["_QUIT_TRIGGER_OSA", "_QUIT_CLICK_OSA", "_WINDOW_DIAG_OSA"])
def test_embedded_applescripts_compile_cleanly_on_macos(tmp_path: Path, name: str) -> None:
    out_scpt = tmp_path / f"{name}.scpt"
    cp = subprocess.run(["/usr/bin/osacompile", "-o", str(out_scpt), "-"], input=getattr(gate, name).encode("utf-8"), capture_output=True, timeout=15, check=False)
    assert cp.returncode == 0, cp.stderr.decode("utf-8", errors="replace")


def test_osascript_fails_loudly_on_nonzero_returncode() -> None:
    fake = subprocess.CompletedProcess(["/usr/bin/osascript"], 1, b"", b"syntax error (-2741)")
    with mock.patch.object(gate.subprocess, "run", return_value=fake), pytest.raises(gate.GateError) as exc:
        gate._osascript("broken", "123", step="cycle_1_trigger")
    assert exc.value.code == "cycle_1_trigger_osascript_failed"
    assert exc.value.detail == {"step": "cycle_1_trigger", "returncode": 1, "stderr": "syntax error (-2741)", "stdout": ""}


def test_main_persists_error_detail_on_gate_error_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ev_dir = tmp_path / "ev"
    env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": gate.intel_smoke.REPO, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/master", "RUNNER_TEMP": str(tmp_path), "MACOS_GATE_TARGET_TAG": "gh-v3.2.15rc13"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gate.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gate.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(sys, "argv", ["prog", "--case", "relaunch", "--evidence-dir", str(ev_dir)])
    with mock.patch.object(gate, "run_relaunch", side_effect=gate.GateError("cycle_1_keep_quit_dialog_not_found", "automation_click_failure", {"windows": "Avibe(12):[Avibe]", "processes": [{"pid": 12}]})):
        assert gate.main() == 1
    v1 = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert v1["error_detail"] == {"windows": "Avibe(12):[Avibe]", "processes": [{"pid": 12}]}
    with mock.patch.object(gate, "run_relaunch", side_effect=TimeoutError("port busy")):
        assert gate.main() == 1
    v2 = json.loads((ev_dir / "verdict.json").read_text(encoding="utf-8"))
    assert v2["error_detail"] == {"type": "TimeoutError", "message": "port busy"}
