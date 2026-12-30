from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github/workflows/windows-desktop-live-update.yml"
TARGET_TEST = REPO_ROOT / "desktop/scripts/windows-live-update/target.test.mjs"


def test_windows_live_update_workflow_security_boundaries_and_rollback_job() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in raw, "standing Windows live update/rollback gate must use zero secrets"

    doc = yaml.safe_load(raw)
    assert doc["permissions"] == {"contents": "read"}

    on_block = doc.get("on", doc.get(True))
    assert list(on_block.keys()) == ["workflow_dispatch"]
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert set(inputs.keys()) == {
        "previous_tag",
        "previous_url",
        "previous_sha256",
        "target_tag",
        "target_url",
        "target_sha256",
        "run_rollback",
    }
    assert inputs["run_rollback"]["type"] == "boolean"
    assert inputs["run_rollback"]["default"] is False

    jobs = doc["jobs"]
    assert set(jobs.keys()) == {"windows", "windows-rollback"}
    for job_name, expected_scenario, expected_artifact in (
        ("windows", "update", "windows-live-update-${{ github.run_id }}-${{ github.run_attempt }}"),
        ("windows-rollback", "rollback", "windows-live-rollback-${{ github.run_id }}-${{ github.run_attempt }}"),
    ):
        job = jobs[job_name]
        assert job["runs-on"] == "windows-latest"
        assert "github.event_name == 'workflow_dispatch'" in job["if"]
        assert "github.ref == 'refs/heads/master'" in job["if"]
        if job_name == "windows-rollback":
            assert "inputs.run_rollback == true" in job["if"]

        steps = job["steps"]
        checkout = steps[0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert len(checkout["uses"].split("@", 1)[1]) == 40
        assert checkout["with"]["persist-credentials"] is False

        run_steps = [s for s in steps if s.get("run") == "./desktop/scripts/windows-live-update/run.ps1"]
        assert len(run_steps) == 1
        assert run_steps[0]["env"]["LIVE_SCENARIO"] == expected_scenario

        upload_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
        assert len(upload_steps) == 1
        assert upload_steps[0]["with"]["name"] == expected_artifact


def test_windows_live_update_node_tests_pass() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    cp = subprocess.run([node, "--test", str(TARGET_TEST)], capture_output=True, text=True, check=False)
    assert cp.returncode == 0, f"node --test failed:\n{cp.stdout}\n{cp.stderr}"
