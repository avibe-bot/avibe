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
DEBUG_WORKFLOW_PATH = ROOT / ".github/workflows/windows-uia-gate-debug.yml"
RELEASE_WORKFLOW_PATH = ROOT / ".github/workflows/desktop-release.yml"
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
    "desktopTakeover.dialog.failedRestoredWindows",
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


def test_windows_uia_gate_debug_workflow_reads_only_and_repeats_the_release_gate():
    """The dispatch-only twin of desktop-release.yml's windows-uia job can read, never write.

    Fails on a debug edit that adds a write scope, secret or environment, drifts an action pin
    from the release workflow's, interpolates a context into a shell step, or runs a gate
    command that differs from the release job's (the diagnosis would test something else).
    """
    raw = DEBUG_WORKFLOW_PATH.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    on_block = wf.get("on", wf.get(True))
    assert list(on_block) == ["workflow_dispatch"]
    assert set(on_block["workflow_dispatch"]["inputs"]) == {"run_id", "artifact_name", "installer_sha256"}
    assert wf["permissions"] == {"contents": "read", "actions": "read"}
    for forbidden in ("secrets.", "gh release", "git push", "--method"):
        assert forbidden not in raw, forbidden

    job = wf["jobs"]["windows-uia-debug"]
    assert job["runs-on"] == "windows-latest"
    assert job["timeout-minutes"] <= 20
    assert "permissions" not in job and "environment" not in job

    release = yaml.safe_load(RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8"))
    release_pins = {
        step["uses"].split("@")[0]: step["uses"]
        for release_job in release["jobs"].values()
        for step in release_job.get("steps", [])
        if "uses" in step
    }
    for step in job["steps"]:
        if "uses" in step:
            assert step["uses"] == release_pins[step["uses"].split("@")[0]], step["uses"]
        assert "${{" not in step.get("run", ""), "contexts reach shell steps only through env"

    def raw_runs(data: bytes, job_id: str) -> dict[str, bytes]:
        """Exact bytes (line endings kept) of each named step's `run:` block in one job.

        Fails on a duplicate step name. Only empty separator lines after a block are dropped.
        """
        lines = data.splitlines(keepends=True)
        text = [line.rstrip(b"\r\n").decode("utf-8") for line in lines]
        start = text.index(f"  {job_id}:") + 1
        end = next((i for i in range(start, len(text)) if re.match(r"  \S", text[i])), len(text))
        step_starts = [i for i in range(start, end) if text[i].startswith("      - ")] + [end]
        found: dict[str, bytes] = {}
        seen: set[str] = set()
        for begin, stop in zip(step_starts, step_starts[1:]):
            names = [m.group(1) for i in range(begin, stop) if (m := re.fullmatch(r"      [- ] name: (.+)", text[i]))]
            if not names:
                continue
            assert names[0] not in seen, f"duplicate step name {names[0]!r} in {job_id}"
            seen.add(names[0])
            first = next((i for i in range(begin, stop) if re.match(r"        run:", text[i])), None)
            if first is None:
                continue
            last = next((i for i in range(first + 1, stop) if re.match(r"        \S", text[i])), stop)
            while last > first + 1 and lines[last - 1] in (b"\n", b"\r\n"):
                last -= 1
            found[names[0]] = b"".join(lines[first:last])
        return found

    release_runs = raw_runs(RELEASE_WORKFLOW_PATH.read_bytes(), "windows-uia")
    debug_runs = raw_runs(DEBUG_WORKFLOW_PATH.read_bytes(), "windows-uia-debug")
    for name in (
        "Start Windows UIA clock",
        "Build packaged Web UI assets for wheel",
        "Bind installer before execution",
        "Install and exercise the signed Windows candidate",
        "Require all six rows and rehash the installer",
        "Record Windows UIA wall minutes",
    ):
        assert debug_runs[name] == release_runs[name], name


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed on this runner")
def test_windows_uia_gate_debug_workflow_pwsh_steps_parse():
    """A syntax error in a dispatch-only pwsh step would only surface minutes into a hosted run."""
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    job = yaml.safe_load(DEBUG_WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["windows-uia-debug"]
    scripts = [step["run"] for step in job["steps"] if step.get("shell") == "pwsh"]
    assert len(scripts) >= 4
    for script in scripts:
        proc = subprocess.run(
            [
                pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                "$tokens = $null; $errors = $null; "
                "$null = [System.Management.Automation.Language.Parser]::ParseInput($env:AVIBE_PS_TEXT, [ref]$tokens, [ref]$errors); "
                "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.Message }; exit 1 }",
            ],
            env={**os.environ, "AVIBE_PS_TEXT": script},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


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
    import venv

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _start_health_server(runtime_id: str) -> tuple[http.server.ThreadingHTTPServer, threading.Thread, str]:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/health":
                    payload = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/ready":
                    payload = json.dumps({"ready": True, "desktop_runtime_id": runtime_id}).encode("utf-8")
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

    def _write_health_proc_script(path: Path, runtime_id: str) -> None:
        path.write_text(
            "import http.server, json\n"
            f"READY_BODY = json.dumps({{'ready': True, 'desktop_runtime_id': {runtime_id!r}}}).encode('utf-8')\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/health':\n"
            "            b = b'{\"status\":\"ok\"}'\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.send_header('Content-Length', str(len(b)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(b)\n"
            "        elif self.path == '/ready':\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.send_header('Content-Length', str(len(READY_BODY)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(READY_BODY)\n"
            "        else:\n"
            "            self.send_response(404)\n"
            "            self.end_headers()\n"
            "    def log_message(self, *a): pass\n"
            "srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)\n"
            "print(srv.server_address[1], flush=True)\n"
            "srv.serve_forever(poll_interval=0.1)\n",
            encoding="utf-8",
        )

    def _spawn_sleeper() -> subprocess.Popen[bytes]:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        threading.Thread(target=p.wait, daemon=True).start()
        return p

    def _spawn_health_proc(tag: str, runtime_id: str) -> tuple[subprocess.Popen[bytes], str]:
        script = tmp_path / f"health-{tag}.py"
        _write_health_proc_script(script, runtime_id)
        p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE)
        assert p.stdout is not None
        line_box: list[bytes] = []

        def _read_port() -> None:
            assert p.stdout is not None
            try:
                line_box.append(p.stdout.readline())
            finally:
                p.stdout.close()

        reader = threading.Thread(target=_read_port, daemon=True)
        reader.start()
        reader.join(timeout=10.0)
        threading.Thread(target=p.wait, daemon=True).start()
        if reader.is_alive() or not line_box or not line_box[0].strip():
            p.kill()
            raise RuntimeError(f"health helper {tag} did not report its listening port (rc={p.poll()})")
        port = int(line_box[0].decode("utf-8").strip())
        return p, f"http://127.0.0.1:{port}"

    def _make_home_with_pids(tag: str, svc_pid: int, ui_pid: int) -> Path:
        h = tmp_path / f"home-{tag}"
        r = h / "runtime"
        r.mkdir(parents=True, exist_ok=True)
        (r / "vibe.pid").write_text(f"{svc_pid}\n", encoding="utf-8")
        (r / "vibe-ui.pid").write_text(f"{ui_pid}\n", encoding="utf-8")
        return h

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
    srv_pre, _, origin_pre = _start_health_server("rid-fail")
    try:
        svc_pre = _spawn_sleeper()
        ui_pre = _spawn_sleeper()
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=10)
        procs.extend([svc_pre, ui_pre])
        home_pre = _make_home_with_pids("pre", svc_pre.pid, ui_pre.pid)
        home_dead_ui = _make_home_with_pids("dead-ui", svc_pre.pid, dead_proc.pid)

        # Positive scenario resources (real health proc + real svc + real ui + real shell sleeper)
        health_pos, origin_pos = _spawn_health_proc("pos", "rid-pos")
        svc_pos = _spawn_sleeper()
        ui_pos = _spawn_sleeper()
        procs.extend([health_pos, svc_pos, ui_pos])
        home_pos = _make_home_with_pids("pos", svc_pos.pid, ui_pos.pid)

        # Surviving-PID scenario resources (kills health + svc, leaves ui alive)
        health_surv, origin_surv = _spawn_health_proc("surv", "rid-surv")
        svc_surv = _spawn_sleeper()
        ui_surv = _spawn_sleeper()
        procs.extend([health_surv, svc_surv, ui_surv])
        home_surv = _make_home_with_pids("surv", svc_surv.pid, ui_surv.pid)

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
        -RuntimeId 'rid-fail' -IsoHome $env:HOME_PRE -ExtractedSlot $env:TEST_DIR
} catch { $shellFailErr = $_.Exception.Message }

# 2. /health already down before stop -> fails closed before invoking stop executable.
$deadHealthErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_DEAD -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-fail' -IsoHome $env:HOME_PRE -ExtractedSlot $env:TEST_DIR
} catch { $deadHealthErr = $_.Exception.Message }

# 2b. /ready desktop_runtime_id mismatch right before stop -> fails closed before invoking stop.
$ridMismatchErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-wrong' -IsoHome $env:HOME_PRE -ExtractedSlot $env:TEST_DIR
} catch { $ridMismatchErr = $_.Exception.Message }

# 3. Managed UI PID already dead before stop -> fails closed before invoking stop executable.
$deadPidErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:DEAD_PID) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_NEVER `
        -RuntimeId 'rid-fail' -IsoHome $env:HOME_DEAD_UI -ExtractedSlot $env:TEST_DIR
} catch { $deadPidErr = $_.Exception.Message }

# 4. Authorized stop exits non-zero -> fails closed (and records exact real args/env).
$badExitErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_PRE) -LiveUiPid ([int]$env:UI_PRE) `
        -Origin $env:ORIGIN_PRE -BundledPython $env:EXE_FAIL `
        -RuntimeId 'rid-fail' -IsoHome $env:HOME_PRE -ExtractedSlot 'slot-fail'
} catch { $badExitErr = $_.Exception.Message }

# 5. Positive control: real running shell process is terminated by Stop-DesktopProcess -RequireExit,
#    live /health + matching /ready runtime_id + both PID files/processes verified,
#    stop executable kills /health + both PIDs and exits 0 -> $true.
$liveShellPsi = [Diagnostics.ProcessStartInfo]::new($env:PY_EXE)
$liveShellPsi.UseShellExecute = $false
$liveShellPsi.ArgumentList.Add('-c')
$liveShellPsi.ArgumentList.Add('import time; time.sleep(120)')
$liveShellProc = [Diagnostics.Process]::Start($liveShellPsi)
$posOk = Invoke-AuthorizedManagedStopCheck -DesktopProc $liveShellProc `
    -LiveSvcPid ([int]$env:SVC_POS) -LiveUiPid ([int]$env:UI_POS) `
    -Origin $env:ORIGIN_POS -BundledPython $env:EXE_POS `
    -RuntimeId 'rid-pos' -IsoHome $env:HOME_POS -ExtractedSlot 'slot-pos'
$liveShellProc.Refresh()
$liveShellExited = [bool]$liveShellProc.HasExited

# 6. Surviving managed PID after stop exits 0 and /health goes down -> fails closed.
$pidAliveAfterErr = ''
try {
    $null = Invoke-AuthorizedManagedStopCheck -DesktopProc $exitedProc `
        -LiveSvcPid ([int]$env:SVC_SURV) -LiveUiPid ([int]$env:UI_SURV) `
        -Origin $env:ORIGIN_SURV -BundledPython $env:EXE_SURV `
        -RuntimeId 'rid-surv' -IsoHome $env:HOME_SURV -ExtractedSlot 'slot-surv'
} catch { $pidAliveAfterErr = $_.Exception.Message }

[ordered]@{
    stuck_pipeline_count = $stuckPipelineOut.Count
    stuck_req_err = $stuckReqErr
    shell_fail_err = $shellFailErr
    dead_health_err = $deadHealthErr
    rid_mismatch_err = $ridMismatchErr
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
                "Get-ReadyJson",
                "Get-JsonProp",
                "Read-PidFile",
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
                "HOME_PRE": str(home_pre),
                "HOME_DEAD_UI": str(home_dead_ui),
                "ORIGIN_PRE": origin_pre,
                "ORIGIN_DEAD": f"http://127.0.0.1:{_free_port()}",
                "EXE_NEVER": str(exe_never),
                "EXE_FAIL": str(exe_fail),
                "SVC_POS": str(svc_pos.pid),
                "UI_POS": str(ui_pos.pid),
                "HOME_POS": str(home_pos),
                "ORIGIN_POS": origin_pos,
                "EXE_POS": str(exe_pos),
                "SVC_SURV": str(svc_surv.pid),
                "UI_SURV": str(ui_surv.pid),
                "HOME_SURV": str(home_surv),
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
        assert out["rid_mismatch_err"] == "ready_runtime_id_mismatch_before_tray_stop"
        assert out["dead_pid_err"] == "managed_pids_not_alive_before_tray_stop"
        assert not rec_never.exists()
        assert out["bad_exit_err"] == "authorized_tray_stop_failed"
        fail_call = json.loads(rec_fail.read_text(encoding="utf-8"))
        assert fail_call["isolated"] is True
        assert fail_call["dont_write_bytecode"] is True
        assert fail_call["argv"] == ["stop", "--expect-runtime-id", "rid-fail"]
        assert fail_call["env"] == {
            "AVIBE_HOME": str(home_pre),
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


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_uia_hold_window_fails_when_ask_appears_3s_after_hydration():
    """B1: sustained absence hold window must keep polling after hydration and fail closed
    if the Ask dialog appears 3 s after hydration (or if any read error occurs during hold)."""
    body = r"""
$forbidden = @('Switch to Avibe Desktop')
function New-CleanSnap {
    @{
        document_count = 1
        visible_nodes_visited = 25
        read_error_count = 0
        visible_norm_blobs = @('workbench')
        visible_joined_norm = 'workbench'
        all_norm_blobs = @('workbench')
        all_joined_norm = 'workbench'
    }
}
function New-AskSnap {
    @{
        document_count = 1
        visible_nodes_visited = 18
        read_error_count = 0
        visible_norm_blobs = @('switch to avibe desktop')
        visible_joined_norm = 'switch to avibe desktop'
        all_norm_blobs = @('switch to avibe desktop')
        all_joined_norm = 'switch to avibe desktop'
    }
}
function New-ReadErrSnap {
    @{
        document_count = 1
        visible_nodes_visited = 25
        read_error_count = 1
        visible_norm_blobs = @('workbench')
        visible_joined_norm = 'workbench'
        all_norm_blobs = @('workbench')
        all_joined_norm = 'workbench'
    }
}
function New-HoldState {
    @{
        forbidden_count = 1
        hydrated_seen = $false
        hydrated_at_sec = 0.0
        polls_since_hydrated = 0
        forbidden_hits_total = 0
        read_errors_total = 0
        failed = $false
        hold_completed = $false
        error = $null
    }
}

# 1. Ask appears at t=3s AFTER hydration at t=0s -> must FAIL closed during 15s hold.
$sLateAsk = New-HoldState
$stoppedAtSec = -1
foreach ($t in 0..16) {
    $snap = if ($t -eq 3) { New-AskSnap } else { New-CleanSnap }
    $ev = Evaluate-UiaSnapshot $snap 'check-text' @() $forbidden 15
    $sLateAsk = Step-CheckTextHoldState $sLateAsk $ev 15 ([double]$t)
    if ($sLateAsk.failed -or $sLateAsk.hold_completed) {
        $stoppedAtSec = $t
        break
    }
}

# 2. Transient read error at t=4s resets the 15s hold timer (inconclusive, not fatal):
#    must NOT complete at t=15s, and MUST complete only after a full 15s clean window (t=5..20 -> t=20).
$sTransientErr = New-HoldState
$transientAt15 = $false
$transientCompletedAt = -1
foreach ($t in 0..25) {
    $snap = if ($t -eq 4) { New-ReadErrSnap } else { New-CleanSnap }
    $ev = Evaluate-UiaSnapshot $snap 'check-text' @() $forbidden 15
    $sTransientErr = Step-CheckTextHoldState $sTransientErr $ev 15 ([double]$t)
    if ($t -eq 15) { $transientAt15 = [bool]$sTransientErr.hold_completed }
    if ($sTransientErr.failed -or $sTransientErr.hold_completed) {
        $transientCompletedAt = $t
        break
    }
}

# 2b. Persistent read errors across the entire window NEVER complete (fail closed).
$sPersistErr = New-HoldState
foreach ($t in 0..20) {
    $ev = Evaluate-UiaSnapshot (New-ReadErrSnap) 'check-text' @() $forbidden 15
    $sPersistErr = Step-CheckTextHoldState $sPersistErr $ev 15 ([double]$t)
    if ($sPersistErr.failed -or $sPersistErr.hold_completed) { break }
}

# 2c. Forbidden Ask + read error on the SAME poll still fails immediately as forbidden.
$bothSnap = @{
    document_count = 1
    visible_nodes_visited = 18
    read_error_count = 1
    visible_norm_blobs = @('switch to avibe desktop')
    visible_joined_norm = 'switch to avibe desktop'
    all_norm_blobs = @('switch to avibe desktop')
    all_joined_norm = 'switch to avibe desktop'
}
$sBoth = New-HoldState
$evBoth = Evaluate-UiaSnapshot $bothSnap 'check-text' @() $forbidden 15
$sBoth = Step-CheckTextHoldState $sBoth $evBoth 15 3.0

# 3. Clean across entire 15s hold window -> hold_completed=$true, failed=$false.
$sClean = New-HoldState
$cleanCompletedAt = -1
foreach ($t in 0..16) {
    $ev = Evaluate-UiaSnapshot (New-CleanSnap) 'check-text' @() $forbidden 15
    $sClean = Step-CheckTextHoldState $sClean $ev 15 ([double]$t)
    if ($sClean.failed -or $sClean.hold_completed) {
        $cleanCompletedAt = $t
        break
    }
}

[ordered]@{
    late_ask_failed = $sLateAsk.failed
    late_ask_completed = $sLateAsk.hold_completed
    late_ask_error = $sLateAsk.error
    late_ask_stopped_at = $stoppedAtSec
    transient_failed = $sTransientErr.failed
    transient_at_15 = $transientAt15
    transient_completed_at = $transientCompletedAt
    transient_read_errors = $sTransientErr.read_errors_total
    persist_completed = $sPersistErr.hold_completed
    persist_read_errors = $sPersistErr.read_errors_total
    both_failed = $sBoth.failed
    both_error = $sBoth.error
    clean_failed = $sClean.failed
    clean_completed = $sClean.hold_completed
    clean_completed_at = $cleanCompletedAt
} | ConvertTo-Json -Depth 4 -Compress
"""
    proc = _run_pwsh_with_functions(
        HELPER_PATH,
        (
            "Normalize-UiText",
            "Test-ContainsText",
            "Evaluate-UiaSnapshot",
            "Step-CheckTextHoldState",
        ),
        body,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["late_ask_failed"] is True
    assert out["late_ask_completed"] is False
    assert out["late_ask_error"] == "forbidden_text_seen_during_hold"
    assert out["late_ask_stopped_at"] == 3
    assert out["transient_failed"] is False
    assert out["transient_at_15"] is False
    assert out["transient_completed_at"] == 20
    assert out["transient_read_errors"] == 1
    assert out["persist_completed"] is False
    assert out["persist_read_errors"] == 21
    assert out["both_failed"] is True
    assert out["both_error"] == "forbidden_text_seen_during_hold"
    assert out["clean_failed"] is False
    assert out["clean_completed"] is True
    assert out["clean_completed_at"] == 15


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_stage2_reads_the_migration_record_where_the_desktop_writes_it(tmp_path: Path):
    """rc9 (run 50790044039) failed with offer_dismissed_state_invalid although "Not now" had persisted.

    Windows resolves the LocalApplicationData known folder from the USERPROFILE a process
    inherits, so the Desktop started inside the gate's isolated profile wrote
    desktop-migration.json under that profile while the gate read the runner's %LOCALAPPDATA%.
    The gate must take the directory from a fresh process started with the Desktop's
    environment; an answer it cannot use, and a missing record, still fail closed.
    """
    runner_local = tmp_path / "runner-local"
    iso_profile = tmp_path / "isolated-profile"
    iso_home = iso_profile / ".avibe"
    iso_home.mkdir(parents=True)
    runner_local.mkdir()
    # The LocalApplicationData known folder for a process whose profile/home is iso_profile.
    known = {
        "win32": iso_profile / "AppData" / "Local",
        "darwin": iso_profile / "Library" / "Application Support",
    }.get(sys.platform, iso_profile / ".local" / "share")
    desktop_dir = known / "bot.avibe.desktop"
    desktop_dir.mkdir(parents=True)
    record = {"schema_version": 1, "homes": {str(iso_home): {"offer_dismissed": True, "updated_at": "2026-12-21T12:44:20Z"}}}
    (desktop_dir / "desktop-migration.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    fakes: dict[str, str] = {}
    if sys.platform != "win32":
        for name, (text, code) in {
            "FAKE_RELATIVE": ("relative/dir", 0),
            "FAKE_EMPTY": ("", 0),
            "FAKE_FAILED": (str(known), 3),
        }.items():
            fake = tmp_path / name.lower()
            fake.write_text(f"#!{sys.executable}\nimport sys\nprint({text!r})\nsys.exit({code})\n", encoding="utf-8")
            fake.chmod(0o755)
            fakes[name] = str(fake)

    body = r"""
$pwshExe = (Get-Command pwsh).Source
$repoRoot = $env:TEST_DIR
$env:LOCALAPPDATA = $env:RUNNER_LOCAL
$env:USERPROFILE = $env:ISO_PROFILE
$env:HOME = $env:ISO_PROFILE
Remove-Item Env:XDG_DATA_HOME -ErrorAction SilentlyContinue
$assumed = Read-HomeMigrationRecord (Join-Path (Join-Path $env:LOCALAPPDATA 'bot.avibe.desktop') 'desktop-migration.json') $env:ISO_HOME
$dir = Resolve-DesktopAppLocalDataDir
$rec = Read-HomeMigrationRecord (Join-Path $dir 'desktop-migration.json') $env:ISO_HOME
$rejected = @()
foreach ($fake in @($env:FAKE_RELATIVE, $env:FAKE_EMPTY, $env:FAKE_FAILED)) {
    if ([string]::IsNullOrEmpty($fake)) { continue }
    $pwshExe = $fake
    try { $null = Resolve-DesktopAppLocalDataDir; $rejected += 'accepted' } catch { $rejected += $_.Exception.Message }
}
[ordered]@{
    assumed_is_null = ($null -eq $assumed)
    dir = $dir
    offer_dismissed = (Get-JsonProp $rec 'offer_dismissed')
    rejected = $rejected
} | ConvertTo-Json -Compress
"""
    proc = _run_pwsh_with_functions(
        SCRIPT_PATH,
        ("Run-Captured", "Get-JsonProp", "Read-HomeMigrationRecord", "Resolve-DesktopAppLocalDataDir"),
        body,
        extra_env={
            "TEST_DIR": str(tmp_path),
            "RUNNER_LOCAL": str(runner_local),
            "ISO_PROFILE": str(iso_profile),
            "ISO_HOME": str(iso_home),
            **fakes,
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["assumed_is_null"] is True  # where the rc9 gate looked: no record
    assert os.path.normcase(out["dir"]) == os.path.normcase(str(desktop_dir))
    assert out["offer_dismissed"] is True
    assert out["rejected"] == ["desktop_app_local_data_unresolved"] * len(fakes)


def _executable(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\nimport os, sys\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_stage2_prepares_desktop_app_data_only_inside_the_isolated_profile(tmp_path: Path):
    """The gate creates and cleans Desktop state only in the gate-owned isolated profile.

    A stable answer naming the runner's own LocalAppData, an unusable or moving answer, and a
    directory that already holds Desktop state all fail before anything is written; the
    runner's real bot.avibe.desktop (sentinels here) is never touched.
    """
    runner_local = tmp_path / "runner-local"
    iso_profile = tmp_path / "isolated-profile"
    known = {
        "win32": iso_profile / "AppData" / "Local",
        "darwin": iso_profile / "Library" / "Application Support",
    }.get(sys.platform, iso_profile / ".local" / "share")
    other_known = iso_profile / "other-local"
    for directory in (known, other_known):
        directory.mkdir(parents=True)
    sentinels = {
        runner_local / "bot.avibe.desktop" / name: f"runner {name}\n"
        for name in ("desktop-migration.json", "current-runtime.json", "update-auto.json")
    }
    sentinels[runner_local / "bot.avibe.desktop" / "trampoline-backups" / "vibe.exe"] = "runner backup\n"
    for path, text in sentinels.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    fakes: dict[str, str] = {}
    if sys.platform != "win32":
        fakes = {
            "FAKE_OUTSIDE": _executable(tmp_path / "outside", f"print({str(runner_local)!r})"),
            "FAKE_RELATIVE": _executable(tmp_path / "relative", "print('relative/dir')"),
            "FAKE_UNSTABLE": _executable(
                tmp_path / "unstable",
                "k = os.environ['KNOWN']\nprint(k if os.environ.get('LOCALAPPDATA') != k else os.environ['OTHER_KNOWN'])",
            ),
        }

    body = r"""
$repoRoot = $env:TEST_DIR
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$realPwsh = (Get-Command pwsh).Source
$env:USERPROFILE = $env:ISO_PROFILE
$env:HOME = $env:ISO_PROFILE
Remove-Item Env:XDG_DATA_HOME -ErrorAction SilentlyContinue
$out = [ordered]@{}
foreach ($case in @('FAKE_OUTSIDE', 'FAKE_RELATIVE', 'FAKE_UNSTABLE', 'REAL', 'REAL_AGAIN')) {
    $exe = if ($case -like 'REAL*') { $realPwsh } else { [Environment]::GetEnvironmentVariable($case) }
    if (-not $exe) { continue }
    $pwshExe = $exe
    $env:LOCALAPPDATA = $env:RUNNER_LOCAL
    try {
        $dir = Initialize-IsolatedDesktopAppData $env:ISO_PROFILE
        $out[$case] = [ordered]@{ dir = $dir; error = $null; local = $env:LOCALAPPDATA }
        Set-Content -LiteralPath (Join-Path $dir 'desktop-migration.json') -Value 'desktop state' -NoNewline
    } catch {
        $out[$case] = [ordered]@{ dir = $null; error = $_.Exception.Message; local = $env:LOCALAPPDATA }
    }
}
$out | ConvertTo-Json -Depth 4 -Compress
"""
    proc = _run_pwsh_with_functions(
        SCRIPT_PATH,
        (
            "Write-Utf8NoBom",
            "Run-Captured",
            "Resolve-DesktopAppLocalDataDir",
            "Get-LongPath",
            "Get-ComparablePath",
            "Test-PathInside",
            "Initialize-IsolatedDesktopAppData",
        ),
        body,
        extra_env={
            "TEST_DIR": str(tmp_path),
            "RUNNER_LOCAL": str(runner_local),
            "ISO_PROFILE": str(iso_profile),
            "KNOWN": str(known),
            "OTHER_KNOWN": str(other_known),
            **fakes,
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    desktop_dir = known / "bot.avibe.desktop"
    if fakes:
        assert out["FAKE_OUTSIDE"] == {"dir": None, "error": "desktop_app_local_data_outside_profile", "local": str(runner_local)}
        assert out["FAKE_RELATIVE"]["error"] == "desktop_app_local_data_unresolved"
        assert out["FAKE_UNSTABLE"]["error"] == "desktop_app_local_data_unstable"
    assert os.path.normcase(out["REAL"]["dir"]) == os.path.normcase(str(desktop_dir))
    assert os.path.normcase(out["REAL"]["local"]) == os.path.normcase(str(known))
    assert (desktop_dir / "update-auto.json").read_text(encoding="utf-8") == '{"enabled":false}\n'
    # A directory that already holds Desktop state is refused and left as it was.
    assert out["REAL_AGAIN"]["error"] == "desktop_app_local_data_preexisting"
    assert (desktop_dir / "desktop-migration.json").read_text(encoding="utf-8") == "desktop state"
    for path, text in sentinels.items():
        assert path.read_text(encoding="utf-8") == text
    assert sorted(p.name for p in (runner_local / "bot.avibe.desktop").iterdir()) == [
        "current-runtime.json", "desktop-migration.json", "trampoline-backups", "update-auto.json"
    ]


STAGE2_HARNESS = r"""
function Note([string]$Text) { Add-Content -LiteralPath $env:EVENTS -Value $Text }
$answers = [System.Collections.Generic.Queue[string]]::new([string[]]($env:PROBE_ANSWERS -split '\|'))
# The external boundaries of the Stage 2 section before install.ps1: copy contract, wheel,
# signed install (whose runner-side slot python exists), child processes and the shell.
function Load-I18nContract { return [ordered]@{} }
function Build-CommitWheel { return (Join-Path $env:TEST_DIR 'avibe.whl') }
function Resolve-And-Install-SignedDesktop([string]$LocalInstallerPath) {
    return [ordered]@{
        exe_path = 'staged'; source_exe_path = ''; sha256 = ('0' * 64); shell_exe = 'shell'
        manifest = [pscustomobject]@{ python_entrypoint = 'python.exe' }; slot_subdir = 'slot'
        extracted_slot = $env:RUNNER_SLOT; bundled_python = $env:RUNNER_PYTHON; runtime_id = 'rid'
    }
}
function Run-Captured([string]$File, [string[]]$Arguments, [hashtable]$EnvOverrides = @{}, [int]$TimeoutSec = 240) {
    $joined = $Arguments -join ' '
    if ($joined.Contains('LocalApplicationData')) {
        Note "probe $env:LOCALAPPDATA"
        $answer = $answers.Dequeue()
        if ($answer -eq 'fail') { return @{ exit = 1; stdout = ''; stderr = '' } }
        return @{ exit = 0; stdout = "$answer`n"; stderr = '' }
    }
    if ($joined.Contains('install.ps1')) { Note "install $env:LOCALAPPDATA"; throw 'harness_stopped_at_install' }
    Note "run $File"
    return @{ exit = 0; stdout = ''; stderr = '' }
}
function Stop-DesktopProcess($Proc, [switch]$RequireExit) { Note "finally $env:LOCALAPPDATA" }

# What the script sets before choosing a mode, as on the runner.
$ReleaseTag = 'gh-v3.2.15rc9'; $packageVer = '3.2.15rc9'; $effectiveMode = 'stage2_gate'
$InstallerPath = Join-Path $env:TEST_DIR 'installer.exe'; $ResultPath = Join-Path $env:TEST_DIR 'result.json'
$repoRoot = $env:TEST_DIR; $root = $env:TEST_DIR; $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$isoProfile = $env:ISO_PROFILE; $isoHome = Join-Path $isoProfile '.avibe'; $isoBin = Join-Path $isoProfile 'bin'
$isoAppData = Join-Path $isoProfile 'roaming'; $pwshExe = 'pwsh'; $ps51 = 'powershell'; $desktopProc = $null
$origUserProfile = $env:USERPROFILE; $origHomeDrive = $env:HOMEDRIVE; $origHomePath = $env:HOMEPATH
$env:LOCALAPPDATA = $env:RUNNER_LOCAL; $origLocalAppData = $env:RUNNER_LOCAL; $origAppData = $env:APPDATA
$origAvibeHome = $env:AVIBE_HOME; $origToolBin = $env:UV_TOOL_BIN_DIR; $origRustupHome = $env:RUSTUP_HOME
$origCargoHome = $env:CARGO_HOME; $origPath = $env:PATH; $bundledPython = $null
$appLocalDataDir = Join-Path $env:RUNNER_LOCAL 'bot.avibe.desktop'

# Run the real Stage 2 section; it ends with its closed summary and exit 1.
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:AVIBE_PS_SCRIPT, [ref]$null, [ref]$null)
$stage2 = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -match "'stage2_gate'" }, $false)
$text = $stage2.Clauses[0].Item2.Extent.Text
. ([scriptblock]::Create($text.Substring(1, $text.Length - 2)))
"""


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
@pytest.mark.parametrize(
    "answers, failure, events",
    [
        ("fail", "desktop_app_local_data_unresolved", ["probe {runner}", "finally {runner}"]),
        ("{runner}|{runner}", "desktop_app_local_data_outside_profile", ["probe {runner}", "finally {runner}"]),
        ("{known}|{known}", "harness_stopped_at_install", ["probe {runner}", "probe {known}", "install {known}", "finally {known}"]),
    ],
    ids=["probe-fails", "answer-outside-the-profile", "answer-inside-the-profile"],
)
def test_stage2_touches_no_runner_app_data_or_slot_before_the_desktop_dir_is_verified(tmp_path: Path, answers, failure, events):
    """The real Stage 2 section, run with its external boundaries stubbed.

    A failed or outside answer ends Stage 2 with LOCALAPPDATA still the runner's, nothing
    written in the runner's bot.avibe.desktop, and finally running no runner-slot python;
    a good answer sets LOCALAPPDATA only after a second matching probe and before install.ps1.
    """
    runner_local = tmp_path / "runner-local"
    runner_slot = runner_local / "bot.avibe.desktop" / "runtime" / "slot"
    runner_slot.mkdir(parents=True)
    (runner_slot / "python.exe").write_text("runner python\n", encoding="utf-8")
    (runner_local / "bot.avibe.desktop" / "update-auto.json").write_text("runner\n", encoding="utf-8")
    before = sorted(str(p.relative_to(runner_local)) for p in runner_local.rglob("*"))
    iso_profile = tmp_path / "isolated-profile"
    known = iso_profile / "local"
    known.mkdir(parents=True)
    events_file = tmp_path / "events.txt"
    names = {"runner": str(runner_local), "known": str(known)}

    proc = _run_pwsh_with_functions(
        SCRIPT_PATH,
        (
            "Remove-PreexistingResultPath",
            "Write-Utf8NoBom",
            "Get-JsonProp",
            "Resolve-DesktopAppLocalDataDir",
            "Get-LongPath",
            "Get-ComparablePath",
            "Test-PathInside",
            "Initialize-IsolatedDesktopAppData",
        ),
        STAGE2_HARNESS,
        extra_env={
            "TEST_DIR": str(tmp_path),
            "RUNNER_LOCAL": str(runner_local),
            "RUNNER_SLOT": str(runner_slot),
            "RUNNER_PYTHON": str(runner_slot / "python.exe"),
            "ISO_PROFILE": str(iso_profile),
            "EVENTS": str(events_file),
            "PROBE_ANSWERS": answers.format(**names),
        },
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["failure_reason"] == failure
    assert events_file.read_text(encoding="utf-8").splitlines() == [e.format(**names) for e in events]
    assert sorted(str(p.relative_to(runner_local)) for p in runner_local.rglob("*")) == before
    assert (runner_local / "bot.avibe.desktop" / "update-auto.json").read_text(encoding="utf-8") == "runner\n"
    created = known / "bot.avibe.desktop" / "update-auto.json"
    assert created.is_file() == (failure == "harness_stopped_at_install")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_stale_result_path_removed_before_early_validation_and_relative_path_rejected(tmp_path: Path):
    """B2 + L8: a pre-existing ResultPath is deleted BEFORE runner/tag validation fails
    (non-zero exit leaves no stale file), and a relative ResultPath is rejected."""
    pwsh = shutil.which("pwsh")
    assert pwsh is not None

    # 1. Stale file at absolute ResultPath + invalid ReleaseTag -> non-zero exit AND file removed.
    stale_tag = tmp_path / "stale-invalid-tag.json"
    stale_tag.write_text('{"tag":"stale","sha256":"00","rows":{}}\n', encoding="utf-8")
    env_hosted = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_OS": "Windows",
        "GITHUB_REPOSITORY": "avibe-bot/avibe",
    }
    res_bad_tag = subprocess.run(
        [
            pwsh,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPT_PATH),
            "-ReleaseTag",
            "not-a-valid-tag",
            "-ResultPath",
            str(stale_tag),
        ],
        env=env_hosted,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad_tag.returncode != 0
    assert not stale_tag.exists()

    # 2. Stale file at absolute ResultPath + non-hosted runner -> non-zero exit AND file removed.
    stale_runner = tmp_path / "stale-non-hosted.json"
    stale_runner.write_text('{"tag":"stale","sha256":"00","rows":{}}\n', encoding="utf-8")
    env_local = {k: v for k, v in os.environ.items() if k not in {"GITHUB_ACTIONS", "RUNNER_OS", "GITHUB_REPOSITORY"}}
    res_non_hosted = subprocess.run(
        [
            pwsh,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPT_PATH),
            "-ReleaseTag",
            "gh-v3.2.15rc8",
            "-ResultPath",
            str(stale_runner),
        ],
        env=env_local,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_non_hosted.returncode != 0
    assert not stale_runner.exists()

    # 3. Relative ResultPath -> rejected with result_path_must_be_absolute (non-zero exit).
    res_rel = subprocess.run(
        [
            pwsh,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPT_PATH),
            "-ReleaseTag",
            "gh-v3.2.15rc8",
            "-ResultPath",
            "relative-result.json",
        ],
        cwd=str(tmp_path),
        env=env_hosted,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_rel.returncode != 0
    assert "result_path_must_be_absolute" in (res_rel.stderr + res_rel.stdout)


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
