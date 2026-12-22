"""Tests for CI-only Windows installer smoke stall diagnostics."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SMOKE_SCRIPT = ROOT / "scripts/ci_windows_install_smoke.ps1"
LINT_WORKFLOW = ROOT / ".github/workflows/lint.yml"


def _pid_is_alive_windows(pid: int) -> bool:
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


class WindowsSmokeStallDiagnosticsWorkflowTests(unittest.TestCase):
    def test_lint_workflow_wires_8_minute_silence_watchdog_and_artifact_upload(self) -> None:
        workflow_text = LINT_WORKFLOW.read_text(encoding="utf-8")
        # Keep pure-stdlib compatibility so unittest runs cleanly without PyYAML on Windows smoke.
        self.assertIn("scripts\\ci_windows_install_smoke.ps1", workflow_text)
        self.assertIn("-SilenceTimeoutSeconds 480", workflow_text)
        self.assertIn("windows-install-smoke-${{ matrix.runner }}-stall-diag", workflow_text)
        self.assertIn("path: windows-install-stall-diag", workflow_text)
        script_text = SMOKE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[int]$SilenceTimeoutSeconds = 480", script_text)
        self.assertIn("Get-CimInstance -ClassName Win32_Process", script_text)
        self.assertIn("RUST_LOG", script_text)
        self.assertIn("Redact-SensitiveText", script_text)


@unittest.skipIf(os.name != "nt", "Windows PowerShell watchdog runtime test runs on Windows runners")
class WindowsSmokeStallDiagnosticsRuntimeTests(unittest.TestCase):
    def test_silence_watchdog_saves_redacted_diagnostics_kills_tree_and_fails(self) -> None:
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh is required")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            avibe_home = tmp / "avibe-home"
            gen_dir = avibe_home / "runtime" / "install-generations" / "gen-test-001"
            gen_dir.mkdir(parents=True)
            (gen_dir / "payload.bin").write_bytes(b"B" * 32768)
            (gen_dir / ".avibe-installing").write_text("99999\n", encoding="utf-8")
            expected_gen_bytes = sum(p.stat().st_size for p in gen_dir.iterdir() if p.is_file())
            logs_dir = avibe_home / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "vibe_remote.log").write_text(
                "info: using https://loguser:logsecret@example.invalid/simple\n",
                encoding="utf-8",
            )

            # Dummy installer writes a verbose temp file with a planted credential,
            # spawns a child process with a planted credential in its command line,
            # prints one line, and then goes silent.
            pid_file = tmp / "sleeper.pid"
            dummy_installer = tmp / "stalling_installer.ps1"
            dummy_installer.write_text(
                "\n".join([
                    'Write-Host "[INFO] Preparing the selected Avibe release and its dependency constraints..."',
                    '$tmpErr = Join-Path $env:TEMP "tmp-uv-stderr.tmp"',
                    '$fs = [System.IO.File]::Open($tmpErr, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)',
                    '$sw = New-Object System.IO.StreamWriter($fs)',
                    '$sw.AutoFlush = $true',
                    '$sw.WriteLine("DEBUG uv 0.14.0 requesting https://uvuser:uvpass123@index.invalid/simple Authorization: Bearer secretbearer999")',
                    '$pwshChild = Join-Path $PSHOME "pwsh.exe"',
                    '$child = Start-Process -FilePath $pwshChild -ArgumentList @("-NoLogo", "-NoProfile", "-Command", "Start-Sleep -Seconds 120 # https://cmduser:cmdpass456@proxy.invalid:7890 token=ghp_1234567890abcdef1234567890") -PassThru -WindowStyle Hidden',
                    f'[System.IO.File]::WriteAllText("{pid_file}", [string]$child.Id)',
                    "Start-Sleep -Seconds 120",
                    "$sw.Dispose()",
                    "$fs.Dispose()",
                ]) + "\n",
                encoding="utf-8",
            )

            diag_dir = tmp / "diag"
            out_log = tmp / "attempt.log"
            driver = tmp / "invoke.ps1"
            driver.write_text(
                f'. "{SMOKE_SCRIPT}"\n'
                "Invoke-WatchedInstallerAttempt "
                '-Label "stall-test" '
                f'-InstallerPath "{dummy_installer}" '
                '-WheelPath "" '
                f'-DiagDir "{diag_dir}" '
                f'-OutputLogPath "{out_log}" '
                "-SilenceTimeoutSeconds 3 "
                f'-AvibeHome "{avibe_home}"\n',
                encoding="utf-8",
            )

            env = {
                **os.environ,
                "RUNNER_TEMP": str(tmp / "runner-temp"),
                "AVIBE_HOME": str(avibe_home),
            }
            (tmp / "runner-temp").mkdir(parents=True)

            proc = subprocess.run(
                [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            combined = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertIn("produced no output for 3 seconds", combined)

            attempt_diag = diag_dir / "stall-test"
            proc_txt = (attempt_diag / "processes.txt").read_text(encoding="utf-8")
            gen_txt = (attempt_diag / "generations.txt").read_text(encoding="utf-8")
            uv_txt = (attempt_diag / "uv-verbose.log").read_text(encoding="utf-8")
            vibe_txt = (attempt_diag / "vibe-remote-log-tail.txt").read_text(encoding="utf-8")
            summary_txt = (attempt_diag / "summary.txt").read_text(encoding="utf-8")

            self.assertIn("stalling_installer.ps1", proc_txt)
            self.assertIn("gen-test-001", gen_txt)
            self.assertIn(f"bytes={expected_gen_bytes}", gen_txt)
            self.assertIn(".avibe-installing=99999", gen_txt)
            self.assertIn("DEBUG uv 0.14.0 requesting", uv_txt)
            self.assertIn("WINDOWS INSTALL SMOKE STALL DIAGNOSTICS", summary_txt)

            # Verify zero planted credentials appear anywhere in saved files or console output.
            all_text = "\n".join([combined, proc_txt, gen_txt, uv_txt, vibe_txt, summary_txt])
            for secret in ("uvuser", "uvpass123", "secretbearer999", "cmduser", "cmdpass456", "loguser", "logsecret", "ghp_1234567890abcdef"):
                self.assertNotIn(secret, all_text, f"Leaked secret {secret!r}")

            # Verify hung child tree was killed (and force-clean on assertion failure).
            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and _pid_is_alive_windows(child_pid):
                    time.sleep(0.1)
                self.assertFalse(_pid_is_alive_windows(child_pid), f"Child pid {child_pid} survived watchdog kill")
            finally:
                if _pid_is_alive_windows(child_pid):
                    subprocess.run(
                        ["taskkill.exe", "/T", "/F", "/PID", str(child_pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )


if __name__ == "__main__":
    unittest.main()
