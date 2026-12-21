"""Contract tests for the Windows signed-exe UIA Stage 2 gate and rc8 no-ask proof."""
from __future__ import annotations

import json
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/windows-desktop-takeover-rehearsal.yml"
SCRIPT_PATH = ROOT / "scripts/smoke_windows_desktop_takeover.ps1"
HELPER_PATH = ROOT / "scripts/windows_uia_helper.ps1"
SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")

STAGE2_REQUIRED_ROWS = (
    "ask_once",
    "yes_cmd_and_powershell",
    "not_now_ends",
    "failed_completion_keeps_script_running",
    "stop_system_tray",
    "uninstall_keeps_desktop_running",
)


def test_windows_rehearsal_workflow_is_dispatch_only_minimal_and_sha_pinned():
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    on_block = wf.get("on", wf.get(True))
    assert list(on_block) == ["workflow_dispatch"]
    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    inputs = on_block["workflow_dispatch"]["inputs"]
    assert "release_tag" in inputs
    assert "mode" in inputs
    assert inputs["mode"]["default"] == "rehearsal"

    job = wf["jobs"]["windows-takeover-rehearsal"]
    assert job["runs-on"] == "windows-latest"
    assert job["if"] == "github.repository == 'avibe-bot/avibe'"
    assert "environment" not in job
    for step in job["steps"]:
        if "uses" in step:
            assert SHA_PIN_RE.fullmatch(step["uses"]), step["uses"]
        run_cmd = step.get("run", "")
        assert "inputs." not in run_cmd, "workflow inputs must pass through env, not shell interpolation"

    run_step = next(step for step in job["steps"] if "smoke_windows_desktop_takeover.ps1" in step.get("run", ""))
    assert run_step["env"] == {
        "RELEASE_TAG": "${{ inputs.release_tag }}",
        "REHEARSAL_MODE": "${{ inputs.mode }}",
    }
    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "${{ runner.temp }}/windows-takeover-rehearsal.json"
    assert upload["with"]["if-no-files-found"] == "error"


def test_smoke_script_implements_agreed_stage2_interface_and_rc8_no_ask_mode():
    text = SCRIPT_PATH.read_text(encoding="utf-8")
    # Agreed Stage 2 CLI parameters + separate rc8_no_ask mode.
    for param_name in ("$ReleaseTag", "$InstallerPath", "$ResultPath", "$Mode"):
        assert param_name in text
    for mode_name in ("'stage2_gate'", "'rc8_no_ask'", "'rehearsal'"):
        assert mode_name in text

    # Security: pops GitHub tokens, verifies Authenticode, never installs 'latest'.
    assert "Remove-Item Env:GITHUB_TOKEN, Env:GH_TOKEN" in text
    assert "Get-AuthenticodeSignature" in text
    assert "Status -ne 'Valid'" in text
    assert "releases/latest" not in text

    # Exact 6 Stage 2 row names must all appear and be gated before emitting ResultPath.
    for row_name in STAGE2_REQUIRED_ROWS:
        assert row_name in text, f"missing agreed Stage 2 row {row_name}"

    # Verify i18n keys referenced by Load-I18nContract exist in both en.json and zh.json.
    en = json.loads((ROOT / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    zh = json.loads((ROOT / "ui/src/i18n/zh.json").read_text(encoding="utf-8"))
    referenced_keys = re.findall(r"Lookup-Dotted\s+\$en\s+'([^']+)'", text)
    assert len(referenced_keys) >= 10
    for key in referenced_keys:
        for catalog in (en, zh):
            cur = catalog
            for seg in key.split("."):
                assert isinstance(cur, dict) and seg in cur, f"missing i18n key {key}"
                cur = cur[seg]
            assert isinstance(cur, str) and cur.strip()

    # Verify uninstall_keeps_desktop_running runs install.ps1 -Uninstall BEFORE any tray stop in stage2_gate.
    stage2_section = text.split("# MODE: stage2_gate", 1)[1].split("# MODE: rc8_no_ask", 1)[0]
    uninstall_pos = stage2_section.index("'-Uninstall'")
    tray_cleanup_pos = stage2_section.index("'--expect-runtime-id'")
    assert uninstall_pos < tray_cleanup_pos


def test_uia_helper_supports_semantic_text_checks_settings_and_migration_actions():
    text = HELPER_PATH.read_text(encoding="utf-8")
    for action in ("'inspect'", "'click-version-chip'", "'click-button'", "'click-migration-action'", "'check-text'", "'open-settings'"):
        assert action in text
    for mig_action in ("'accept'", "'decline'", "'retry'", "'close'"):
        assert mig_action in text
    # PowerShell 5.1 compatibility: no PS7-only null-coalescing `??`.
    assert " ?? " not in text
    # Must write UTF-8 without BOM and closed-field JSON only (no screenshot capture APIs).
    assert "UTF8Encoding($false)" in text
    assert "CopyFromScreen" not in text
