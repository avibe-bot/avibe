"""Contract tests for the Windows signed-exe UIA Stage 2 gate and rc8 no-ask proof."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/windows-desktop-takeover-rehearsal.yml"
SCRIPT_PATH = ROOT / "scripts/smoke_windows_desktop_takeover.ps1"
HELPER_PATH = ROOT / "scripts/windows_uia_helper.ps1"
SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")

# Required user-facing i18n keys read at runtime by scripts/smoke_windows_desktop_takeover.ps1.
WINDOWS_TAKEOVER_I18N_KEYS = (
    "desktopTakeover.dialog.title",
    "desktopTakeover.dialog.accept",
    "desktopTakeover.dialog.decline",
    "desktopTakeover.dialog.close",
    "desktopTakeover.dialog.bodyFirst",
    "desktopTakeover.dialog.failedRestored",
    "desktopTakeover.settings.title",
    "desktopTakeover.settings.action",
    "desktopTakeover.settings.managedDescription",
    "settings.general.languageTitle",
    "settings.general.appearanceTitle",
    "settings.general.autosaved",
    "appShell.openControlPanel",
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


def test_windows_takeover_i18n_contract_keys_exist_in_en_and_zh_catalogs():
    en = json.loads((ROOT / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    zh = json.loads((ROOT / "ui/src/i18n/zh.json").read_text(encoding="utf-8"))
    for key in WINDOWS_TAKEOVER_I18N_KEYS:
        for catalog in (en, zh):
            cur = catalog
            for seg in key.split("."):
                assert isinstance(cur, dict) and seg in cur, f"missing i18n key {key}"
                cur = cur[seg]
            assert isinstance(cur, str) and cur.strip()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed on this runner")
def test_windows_takeover_powershell_scripts_parse_cleanly_and_expose_stage2_cli_params():
    import os

    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    inspect_script = (
        "$tokens = $null; $errors = $null; "
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:AVIBE_PS_SCRIPT, [ref]$tokens, [ref]$errors); "
        "$names = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath }); "
        "@{ errors = @($errors | ForEach-Object { $_.Message }); params = $names } | ConvertTo-Json -Compress"
    )
    for script_path, required_params in (
        (SCRIPT_PATH, {"ReleaseTag", "InstallerPath", "ResultPath", "Mode"}),
        (HELPER_PATH, {"TargetPid", "Action", "MigrationAction", "OutputPath"}),
    ):
        proc = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", inspect_script],
            env={**os.environ, "AVIBE_PS_SCRIPT": str(script_path)},
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(proc.stdout)
        assert parsed["errors"] == [], (script_path.name, parsed["errors"])
        assert required_params.issubset(set(parsed["params"])), (script_path.name, parsed["params"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 parser check runs on Windows only")
def test_windows_uia_helper_parses_cleanly_under_powershell_51():
    import os

    ps51 = shutil.which("powershell.exe")
    assert ps51 is not None
    cmd = (
        "$tokens = $null; $errors = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile($env:AVIBE_PS_SCRIPT, [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    subprocess.run(
        [ps51, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", cmd],
        env={**os.environ, "AVIBE_PS_SCRIPT": str(HELPER_PATH)},
        check=True,
    )
