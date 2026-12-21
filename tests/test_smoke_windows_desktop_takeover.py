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
def test_authorized_managed_stop_check_requires_shell_exit_and_live_preconditions(tmp_path: Path):
    """Real-boundary pwsh behavioral tests for Stop-DesktopProcess and Invoke-AuthorizedManagedStopCheck
    using test-owned processes, loopback /health server, and executable stop helper (zero test-only hooks)."""
    import http.server
    import socket
    import threading
    import time
    import venv

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _start_health_server() -> tuple[http.server.ThreadingHTTPServer, threading.Thread, str]:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/health":
                    payload = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"

    def _write_health_proc_script(path: Path, port_file: Path) -> None:
        path.write_text(
            "import http.server, json, sys\n"
            "from pathlib import Path\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/health':\n"
            "            b = b'{\"status\":\"ok\"}'\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.send_header('Content-Length', str(len(b)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(b)\n"
            "        else:\n"
            "            self.send_response(404)\n"
            "            self.end_headers()\n"
            "    def log_message(self, *a): pass\n"
            "srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)\n"
            f"Path({str(port_file)!r}).write_text(str(srv.server_address[1]), encoding='utf-8')\n"
            "srv.serve_forever(poll_interval=0.1)\n",
            encoding="utf-8",
        )

    def _spawn_sleeper() -> subprocess.Popen[bytes]:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        threading.Thread(target=p.wait, daemon=True).start()
        return p

    def _spawn_health_proc(tag: str) -> tuple[subprocess.Popen[bytes], str]:
        port_file = tmp_path / f"port-{tag}.txt"
        script = tmp_path / f"health-{tag}.py"
        _write_health_proc_script(script, port_file)
        p = subprocess.Popen([sys.executable, str(script)])
        threading.Thread(target=p.wait, daemon=True).start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not port_file.is_file():
            time.sleep(0.05)
        port = int(port_file.read_text(encoding="utf-8").strip())
        return p, f"http://127.0.0.1:{port}"

    def _write_stop_exe(name: str, *, exit_code: int, kill_pids: list[int], record_file: Path) -> Path:
        venv_dir = tmp_path / f"{name}-venv"
        venv.EnvBuilder(symlinks=(sys.platform != "win32"), with_pip=False).create(str(venv_dir))
        site_packages = next(venv_dir.rglob("site-packages"))
        pkg_dir = site_packages / "vibe"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "__main__.py").write_text(
            "import json, os, signal, sys\n"
            f"rec = {str(record_file)!r}\n"
            "with open(rec, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({\n"
            "        'isolated': bool(sys.flags.isolated),\n"
            "        'dont_write_bytecode': bool(sys.flags.dont_write_bytecode),\n"
            "        'argv': sys.argv[1:],\n"
            "        'env': {k: os.environ.get(k) for k in (\n"
            "            'AVIBE_HOME', 'AVIBE_DESKTOP_SHELL', 'AVIBE_DESKTOP_MANAGED_RUNTIME',\n"
            "            'AVIBE_DESKTOP_RUNTIME_ID', 'AVIBE_DESKTOP_RUNTIME_ROOT'\n"
            "        )},\n"
            "    }, fh)\n"
            "sig = signal.SIGTERM if sys.platform == 'win32' else signal.SIGKILL\n"
            f"for pid in {kill_pids!r}:\n"
            "    try: os.kill(pid, sig)\n"
            "    except (ProcessLookupError, OSError): pass\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        return venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

    procs: list[subprocess.Popen[bytes]] = []
    srv_pre, _, origin_pre = _start_health_server()
    try:
        svc_pre = _spawn_sleeper()
        ui_pre = _spawn_sleeper()
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=10)
        procs.extend([svc_pre, ui_pre])

        # Positive scenario resources (real health proc + real svc + real ui + real shell sleeper)
        health_pos, origin_pos = _spawn_health_proc("pos")
        svc_pos = _spawn_sleeper()
        ui_pos = _spawn_sleeper()
        procs.extend([health_pos, svc_pos, ui_pos])

        # Surviving-PID scenario resources (kills health + svc, leaves ui alive)
        health_surv, origin_surv = _spawn_health_proc("surv")
        svc_surv = _spawn_sleeper()
        ui_surv = _spawn_sleeper()
        procs.extend([health_surv, svc_surv, ui_surv])

        rec_never = tmp_path / "rec-never.json"
        rec_fail = tmp_path / "rec-fail.json"
        rec_pos = tmp_path / "rec-pos.json"
        rec_surv = tmp_path / "rec-surv.json"

        exe_never = _write_stop_exe("stop-never", exit_code=0, kill_pids=[], record_file=rec_never)
        exe_fail = _write_stop_exe("stop-fail", exit_code=3, kill_pids=[], record_file=rec_fail)
        exe_pos = _write_stop_exe(
            "stop-pos", exit_code=0, kill_pids=[health_pos.pid, svc_pos.pid, ui_pos.pid], record_file=rec_pos
        )
        exe_surv = _write_stop_exe(
            "stop-surv", exit_code=0, kill_pids=[health_surv.pid, svc_surv.pid], record_file=rec_surv
        )

        body = r"""
$repoRoot = $env:TEST_DIR

# Non-exiting process handle (fails CloseMainWindow/Kill and stays HasExited=$false).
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

# Real exited process handle.
$exitedPsi = [Diagnostics.ProcessStartInfo]::new($env:PY_EXE)
$exitedPsi.UseShellExecute = $false
$exitedPsi.ArgumentList.Add('-c')
$exitedPsi.ArgumentList.Add('pass')
$exitedProc = [Diagnostics.Process]::Start($exitedPsi)
$exitedProc.WaitForExit(10000) | Out-Null

# 1. Shell fails to exit -> fails closed before invoking stop executable.
$shellFailErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $stuckProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-test' -IsoHome $env:TEST_DIR -ExtractedSlot $env:TEST_DIR
} catch { $shellFailErr = $_.Exception.Message }

# 2. /health already down before stop -> fails closed before invoking stop executable.
$deadHealthErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_DEAD -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-test' -IsoHome $env:TEST_DIR -ExtractedSlot $env:TEST_DIR
} catch { $deadHealthErr = $_.Exception.Message }

# 3. Managed UI PID already dead before stop -> fails closed before invoking stop executable.
$deadPidErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:DEAD_PID) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-test' -IsoHome $env:TEST_DIR -ExtractedSlot $env:TEST_DIR
} catch { $deadPidErr = $_.Exception.Message }

# 4. Authorized stop exits non-zero -> fails closed (and records exact real args/env).
$badExitErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_FAIL `
        -RuntimeId 'rid-fail' -IsoHome $env:TEST_DIR -ExtractedSlot 'slot-fail'
} catch { $badExitErr = $_.Exception.Message }

# 5. Positive control: real running shell process is terminated by Stop-DesktopProcess -RequireExit,
#    live /health + both PIDs verified, stop executable kills /health + both PIDs and exits 0 -> $true.
$liveShellPsi = [Diagnostics.ProcessStartInfo]::new($env:PY_EXE)
$liveShellPsi.UseShellExecute = $false
$liveShellPsi.ArgumentList.Add('-c')
$liveShellPsi.ArgumentList.Add('import time; time.sleep(120)')
$liveShellProc = [Diagnostics.Process]::Start($liveShellPsi)
$posOk = Invoke-AuthorizedManagedStopCheck -DesktopProc $liveShellProc `
    -LiveSvcPid ([int]$env:SVC_POS) -LiveUiPid ([int]$env:UI_POS) `
    -Origin $env:ORIGIN_POS -BundledPython $env:EXE_POS `
    -RuntimeId 'rid-pos' -IsoHome $env:TEST_DIR -ExtractedSlot 'slot-pos'
$liveShellProc.Refresh()
$liveShellExited = [bool]$liveShellProc.HasExited

# 6. Surviving managed PID after stop exits 0 and /health goes down -> fails closed.
$pidAliveAfterErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_SURV) -LiveUiPid ([int]$env:UI_SURV) `
        -Origin $env:ORIGIN_SURV -BundledPython $env:EXE_SURV `
        -RuntimeId 'rid-surv' -IsoHome $env:TEST_DIR -ExtractedSlot 'slot-surv'
} catch { $pidAliveAfterErr = $_.Exception.Message }

[ordered]@{
    stuck_pipeline_count = $stuckPipelineOut.Count
    stuck_req_err = $stuckReqErr
    shell_fail_err = $shellFailErr
    dead_health_err = $deadHealthErr
    dead_pid_err = $deadPidErr
    bad_exit_err = $badExitErr
    pos_ok = $posOk
    live_shell_exited = $liveShellExited
    pid_alive_after_err = $pidAliveAfterErr
} | ConvertTo-Json -Depth 4 -Compress
"""
        proc = _run_pwsh_with_functions(
            SCRIPT_PATH,
            (
                "Test-HealthOk",
                "Wait-HealthDown",
                "Test-PidAlive",
                "Run-Captured",
                "Stop-DesktopProcess",
                "Invoke-AuthorizedManagedStopCheck",
            ),
            body,
            extra_env={
                "TEST_DIR": str(tmp_path),
                "PY_EXE": sys.executable,
                "SVC_PRE": str(svc_pre.pid),
                "UI_PRE": str(ui_pre.pid),
                "DEAD_PID": str(dead_proc.pid),
                "ORIGIN_PRE": origin_pre,
                "ORIGIN_DEAD": f"http://127.0.0.1:{_free_port()}",
                "EXE_NEVER": str(exe_never),
                "EXE_FAIL": str(exe_fail),
                "SVC_POS": str(svc_pos.pid),
                "UI_POS": str(ui_pos.pid),
                "ORIGIN_POS": origin_pos,
                "EXE_POS": str(exe_pos),
                "SVC_SURV": str(svc_surv.pid),
                "UI_SURV": str(ui_surv.pid),
                "ORIGIN_SURV": origin_surv,
                "EXE_SURV": str(exe_surv),
            },
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["stuck_pipeline_count"] == 0
        assert out["stuck_req_err"] == "desktop_shell_did_not_exit_before_tray_stop"
        assert out["shell_fail_err"] == "desktop_shell_did_not_exit_before_tray_stop"
        assert out["dead_health_err"] == "service_not_healthy_before_tray_stop"
        assert out["dead_pid_err"] == "managed_pids_not_alive_before_tray_stop"
        assert not rec_never.exists()
        assert out["bad_exit_err"] == "authorized_tray_stop_failed"
        fail_call = json.loads(rec_fail.read_text(encoding="utf-8"))
        assert fail_call["isolated"] is True
        assert fail_call["dont_write_bytecode"] is True
        assert fail_call["argv"] == ["stop", "--expect-runtime-id", "rid-fail"]
        assert fail_call["env"] == {
            "AVIBE_HOME": str(tmp_path),
            "AVIBE_DESKTOP_SHELL": "1",
            "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
            "AVIBE_DESKTOP_RUNTIME_ID": "rid-fail",
            "AVIBE_DESKTOP_RUNTIME_ROOT": "slot-fail",
        }
        assert out["pos_ok"] is True
        assert out["live_shell_exited"] is True
        pos_call = json.loads(rec_pos.read_text(encoding="utf-8"))
        assert pos_call["isolated"] is True
        assert pos_call["dont_write_bytecode"] is True
        assert pos_call["argv"] == ["stop", "--expect-runtime-id", "rid-pos"]
        assert out["pid_alive_after_err"] == "managed_pids_still_alive_after_tray_stop"
    finally:
        srv_pre.shutdown()
        srv_pre.server_close()
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass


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
