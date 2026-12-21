"""Contract and behavioral security tests for the Windows signed-exe UIA Stage 2 gate."""
from __future__ import annotations

import json
import os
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


def _run_pwsh_with_functions(
    script_path: Path,
    function_names: tuple[str, ...],
    body: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    names_literal = ",".join(f"'{n}'" for n in function_names)
    harness = (
        "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version Latest; "
        "$tokens = $null; $errors = $null; "
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:AVIBE_PS_SCRIPT, [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { throw 'parse_error' }; "
        f"$wanted = @({names_literal}); "
        "$funcs = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and ($wanted -contains $n.Name) }, $true); "
        "foreach ($f in $funcs) { Invoke-Expression $f.Extent.Text }; "
        + body
    )
    env = {**os.environ, "AVIBE_PS_SCRIPT": str(script_path), **(extra_env or {})}
    return subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", harness],
        env=env,
        capture_output=True,
        text=True,
        check=False,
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


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed on this runner")
def test_uia_evaluator_fails_closed_on_absence_read_errors_and_offscreen_elements():
    """[Findings 2 & 3] Negative + positive behavioral tests against windows_uia_helper.ps1."""
    body = r"""
$visRect = [pscustomobject]@{ IsEmpty = $false; Width = 100; Height = 30 }
$zeroRect = [pscustomobject]@{ IsEmpty = $false; Width = 0; Height = 30 }
$emptyRect = [pscustomobject]@{ IsEmpty = $true; Width = 100; Height = 30 }

$visChecks = [ordered]@{
    onscreen_nonzero = (Test-ElementVisibleOnScreen $false $visRect)
    offscreen_rejected = -not (Test-ElementVisibleOnScreen $true $visRect)
    zerosize_rejected = -not (Test-ElementVisibleOnScreen $false $zeroRect)
    emptyrect_rejected = -not (Test-ElementVisibleOnScreen $false $emptyRect)
}

# Finding 2 negative: absence check with read_error_count > 0 MUST fail closed.
$snapReadErr = [ordered]@{
    document_count = 1; visible_nodes_visited = 25; read_error_count = 1;
    visible_norm_blobs = @('language'); visible_joined_norm = 'language';
    all_norm_blobs = @('language'); all_joined_norm = 'language'
}
$absReadErr = Evaluate-UiaSnapshot $snapReadErr 'check-text' @() @('let avibe desktop manage avibe?') 15
$posReadErr = Evaluate-UiaSnapshot $snapReadErr 'check-text' @('language') @() 15

# Finding 3 negative (absence): off-screen Ask dialog STILL triggers forbidden_hit_count = 1.
$snapOffscreenAsk = [ordered]@{
    document_count = 1; visible_nodes_visited = 25; read_error_count = 0;
    visible_norm_blobs = @('language'); visible_joined_norm = 'language';
    all_norm_blobs = @('language', 'let avibe desktop manage avibe?');
    all_joined_norm = 'language let avibe desktop manage avibe?'
}
$absOffscreenAsk = Evaluate-UiaSnapshot $snapOffscreenAsk 'check-text' @() @('let avibe desktop manage avibe?') 15

# Finding 3 negative (presence): off-screen expected text is EXCLUDED from presence match.
$posOffscreenOnly = Evaluate-UiaSnapshot $snapOffscreenAsk 'check-text' @('let avibe desktop manage avibe?') @() 15

# Positive control: clean absence check with 0 read errors and 0 forbidden hits passes.
$snapClean = [ordered]@{
    document_count = 1; visible_nodes_visited = 25; read_error_count = 0;
    visible_norm_blobs = @('language'); visible_joined_norm = 'language';
    all_norm_blobs = @('language'); all_joined_norm = 'language'
}
$absClean = Evaluate-UiaSnapshot $snapClean 'check-text' @('language') @('let avibe desktop manage avibe?') 15

[ordered]@{
    vis = $visChecks
    abs_read_err = $absReadErr
    pos_read_err = $posReadErr
    abs_offscreen_ask = $absOffscreenAsk
    pos_offscreen_only = $posOffscreenOnly
    abs_clean = $absClean
} | ConvertTo-Json -Depth 6 -Compress
"""
    proc = _run_pwsh_with_functions(
        HELPER_PATH,
        ("Normalize-UiText", "Test-ContainsText", "Test-ElementVisibleOnScreen", "Evaluate-UiaSnapshot"),
        body,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert all(out["vis"].values()), out["vis"]
    # Finding 2: absence check fails closed on read errors; positive check tolerates and reports count.
    assert out["abs_read_err"]["ok"] is False
    assert out["abs_read_err"]["error"] == "uia_read_errors_during_absence_check"
    assert out["abs_read_err"]["read_error_count"] == 1
    assert out["pos_read_err"]["ok"] is True
    assert out["pos_read_err"]["read_error_count"] == 1
    # Finding 3: off-screen Ask fails absence check; off-screen expected fails presence check.
    assert out["abs_offscreen_ask"]["ok"] is False
    assert out["abs_offscreen_ask"]["forbidden_hit_count"] == 1
    assert out["pos_offscreen_only"]["ok"] is False
    assert out["pos_offscreen_only"]["expected_matched_count"] == 0
    # Positive control passes.
    assert out["abs_clean"]["ok"] is True


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed on this runner")
def test_stage2_toctou_hash_guard_and_atomic_result_verification(tmp_path: Path):
    """[Findings 1 & 4] Negative + positive behavioral tests against smoke_windows_desktop_takeover.ps1."""
    body = r"""
$dir = $env:TEST_DIR
$src = Join-Path $dir 'source.exe'
$staged = Join-Path $dir 'staged.exe'
[System.IO.File]::WriteAllText($src, 'signed-bytes-v1')
[System.IO.File]::WriteAllText($staged, 'signed-bytes-v1')
$sha = (Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash.ToLowerInvariant()

# Finding 4a: unremovable pre-existing ResultPath (non-empty directory without -Recurse) refuses to run.
$blockedDir = Join-Path $dir 'blocked-result'
New-Item -ItemType Directory -Path $blockedDir -Force | Out-Null
[System.IO.File]::WriteAllText((Join-Path $blockedDir 'keep.txt'), 'x')
$removeBlockedFailed = $false
try { Remove-PreexistingResultPath $blockedDir } catch { $removeBlockedFailed = $true }

# Finding 4b: Verify-Stage2ResultJson rejects extra top key, false row, and sha mismatch.
$extraKeyErr = $null
try { Verify-Stage2ResultJson ('{"tag":"gh-v3.2.15rc8","sha256":"' + $sha + '","extra":1,"rows":{"ask_once":true,"yes_cmd_and_powershell":true,"not_now_ends":true,"failed_completion_keeps_script_running":true,"stop_system_tray":true,"uninstall_keeps_desktop_running":true}}') 'gh-v3.2.15rc8' $sha } catch { $extraKeyErr = $_.Exception.Message }

$falseRowErr = $null
try { Verify-Stage2ResultJson ('{"tag":"gh-v3.2.15rc8","sha256":"' + $sha + '","rows":{"ask_once":false,"yes_cmd_and_powershell":true,"not_now_ends":true,"failed_completion_keeps_script_running":true,"stop_system_tray":true,"uninstall_keeps_desktop_running":true}}') 'gh-v3.2.15rc8' $sha } catch { $falseRowErr = $_.Exception.Message }

# Finding 1 negative: mutating source.exe after copy causes Write-VerifiedStage2Result to fail & emit NO file.
$resDrift = Join-Path $dir 'result-drift.json'
[System.IO.File]::WriteAllText($src, 'tampered-bytes-v2')
$driftErr = $null
try { $null = Write-VerifiedStage2Result $resDrift 'gh-v3.2.15rc8' $sha $staged $src } catch { $driftErr = $_.Exception.Message }
$driftFileAbsent = -not (Test-Path -LiteralPath $resDrift)

# Positive control: matching source & staged hashes write verified exact 3-key JSON atomically, zero leftover temps.
[System.IO.File]::WriteAllText($src, 'signed-bytes-v1')
$resOk = Join-Path $dir 'result-ok.json'
$written = Write-VerifiedStage2Result $resOk 'gh-v3.2.15rc8' $sha $staged $src
$leftoverTmp = @(Get-ChildItem -LiteralPath $dir -Force -Filter '*.tmp-*').Count

[ordered]@{
    remove_blocked_failed = $removeBlockedFailed
    extra_key_err = $extraKeyErr
    false_row_err = $falseRowErr
    drift_err = $driftErr
    drift_file_absent = $driftFileAbsent
    written_exact = ([System.IO.File]::ReadAllText($resOk, [System.Text.Encoding]::UTF8).Trim() -ceq $written)
    leftover_tmp = $leftoverTmp
} | ConvertTo-Json -Depth 4 -Compress
"""
    proc = _run_pwsh_with_functions(
        SCRIPT_PATH,
        (
            "Assert-InstallerHashesMatch",
            "Remove-PreexistingResultPath",
            "Verify-Stage2ResultJson",
            "Write-VerifiedStage2Result",
        ),
        body,
        extra_env={"TEST_DIR": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["remove_blocked_failed"] is True
    assert out["extra_key_err"] == "result_json_unexpected_top_keys"
    assert out["false_row_err"] == "result_json_row_not_true"
    assert out["drift_err"] == "source_installer_sha256_drifted"
    assert out["drift_file_absent"] is True
    assert out["written_exact"] is True
    assert out["leftover_tmp"] == 0


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_authorized_managed_stop_check_requires_shell_exit_and_live_preconditions():
    """Behavioral pwsh tests for Stop-DesktopProcess and Invoke-AuthorizedManagedStopCheck:
    fails closed if shell fails to exit, /health is already down, either PID is already dead,
    stop exits non-zero, /health stays up, or either PID survives."""
    body = r"""
# Fake process object whose CloseMainWindow/Kill fail and HasExited stays $false.
$stuckProc = New-Object PSObject
$stuckProc | Add-Member -MemberType NoteProperty -Name HasExited -Value $false
$stuckProc | Add-Member -MemberType NoteProperty -Name Id -Value $PID
$stuckProc | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }
$stuckProc | Add-Member -MemberType ScriptMethod -Name CloseMainWindow -Value { return $false }
$stuckProc | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return $false }
$stuckProc | Add-Member -MemberType ScriptMethod -Name Kill -Value { throw 'access_denied' }

$stuckPipelineOut = @(Stop-DesktopProcess $stuckProc)
$stuckReqErr = ''
try { Stop-DesktopProcess $stuckProc -RequireExit } catch { $stuckReqErr = $_.Exception.Message }

# Fake exited process handle.
$okProc = New-Object PSObject
$okProc | Add-Member -MemberType NoteProperty -Name HasExited -Value $true
$okProc | Add-Member -MemberType NoteProperty -Name Id -Value 424242
$okProc | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }

# 1. Shell fails to exit -> fails closed BEFORE RunStopFn is invoked.
$stopCalledOnStuck = $false
$shellFailErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $stuckProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $true } -PidAliveFn { param($id) $true } `
        -RunStopFn { param($a,$b,$c,$d) $script:stopCalledOnStuck = $true; @{ exit = 0 } } `
        -WaitHealthDownFn { param($u,$sec) $true } -PidWaitSec 1 -PidPollMs 10
} catch { $shellFailErr = $_.Exception.Message }

# 2. /health already down before stop -> fails closed BEFORE RunStopFn is invoked.
$stopCalledOnDeadHealth = $false
$deadHealthErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $false } -PidAliveFn { param($id) $true } `
        -RunStopFn { param($a,$b,$c,$d) $script:stopCalledOnDeadHealth = $true; @{ exit = 0 } } `
        -WaitHealthDownFn { param($u,$sec) $true } -PidWaitSec 1 -PidPollMs 10
} catch { $deadHealthErr = $_.Exception.Message }

# 3. One managed PID already dead before stop -> fails closed BEFORE RunStopFn is invoked.
$stopCalledOnDeadPid = $false
$deadPidErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $true } -PidAliveFn { param($id) $id -eq 101 } `
        -RunStopFn { param($a,$b,$c,$d) $script:stopCalledOnDeadPid = $true; @{ exit = 0 } } `
        -WaitHealthDownFn { param($u,$sec) $true } -PidWaitSec 1 -PidPollMs 10
} catch { $deadPidErr = $_.Exception.Message }

# 4. Authorized stop exits non-zero -> fails closed.
$badExitErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $true } -PidAliveFn { param($id) $true } `
        -RunStopFn { param($a,$b,$c,$d) @{ exit = 3 } } `
        -WaitHealthDownFn { param($u,$sec) $true } -PidWaitSec 1 -PidPollMs 10
} catch { $badExitErr = $_.Exception.Message }

# 5. /health stays up after stop -> fails closed.
$stillHealthyErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $true } -PidAliveFn { param($id) $true } `
        -RunStopFn { param($a,$b,$c,$d) @{ exit = 0 } } `
        -WaitHealthDownFn { param($u,$sec) $false } -PidWaitSec 1 -PidPollMs 10
} catch { $stillHealthyErr = $_.Exception.Message }

# 6. A managed PID stays alive after stop -> fails closed.
$pidAliveAfterErr = ''
$script:stoppedFlag = $false
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
        -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
        -HealthOkFn { param($u) $true } -PidAliveFn { param($id) if ($script:stoppedFlag) { $id -eq 102 } else { $true } } `
        -RunStopFn { param($a,$b,$c,$d) $script:stoppedFlag = $true; @{ exit = 0 } } `
        -WaitHealthDownFn { param($u,$sec) $true } -PidWaitSec 1 -PidPollMs 20
} catch { $pidAliveAfterErr = $_.Exception.Message }

# 7. Positive control: shell exits, live /health + both PIDs before stop, stop exits 0,
#    /health goes down + both PIDs exit -> returns $true.
$script:posStopped = $false
$posOk = Invoke-AuthorizedManagedStopCheck -DesktopProc $okProc -LiveSvcPid 101 -LiveUiPid 102 `
    -Origin 'http://127.0.0.1:1' -BundledPython 'py' -RuntimeId 'rid' -IsoHome 'h' -ExtractedSlot 's' `
    -HealthOkFn { param($u) -not $script:posStopped } `
    -PidAliveFn { param($id) -not $script:posStopped } `
    -RunStopFn { param($a,$b,$c,$d) $script:posStopped = $true; @{ exit = 0 } } `
    -WaitHealthDownFn { param($u,$sec) $script:posStopped } -PidWaitSec 1 -PidPollMs 10

[ordered]@{
    stuck_pipeline_count = $stuckPipelineOut.Count
    stuck_req_err = $stuckReqErr
    shell_fail_err = $shellFailErr
    stop_called_on_stuck = $stopCalledOnStuck
    dead_health_err = $deadHealthErr
    stop_called_on_dead_health = $stopCalledOnDeadHealth
    dead_pid_err = $deadPidErr
    stop_called_on_dead_pid = $stopCalledOnDeadPid
    bad_exit_err = $badExitErr
    still_healthy_err = $stillHealthyErr
    pid_alive_after_err = $pidAliveAfterErr
    pos_ok = $posOk
} | ConvertTo-Json -Depth 4 -Compress
"""
    proc = _run_pwsh_with_functions(
        SCRIPT_PATH,
        (
            "Test-PidAlive",
            "Stop-DesktopProcess",
            "Invoke-AuthorizedManagedStopCheck",
        ),
        body,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["stuck_pipeline_count"] == 0
    assert out["stuck_req_err"] == "desktop_shell_did_not_exit_before_tray_stop"
    assert out["shell_fail_err"] == "desktop_shell_did_not_exit_before_tray_stop"
    assert out["stop_called_on_stuck"] is False
    assert out["dead_health_err"] == "service_not_healthy_before_tray_stop"
    assert out["stop_called_on_dead_health"] is False
    assert out["dead_pid_err"] == "managed_pids_not_alive_before_tray_stop"
    assert out["stop_called_on_dead_pid"] is False
    assert out["bad_exit_err"] == "authorized_tray_stop_failed"
    assert out["still_healthy_err"] == "service_still_healthy_after_tray_stop"
    assert out["pid_alive_after_err"] == "managed_pids_still_alive_after_tray_stop"
    assert out["pos_ok"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 parser check runs on Windows only")
def test_windows_uia_helper_parses_cleanly_under_powershell_51():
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
