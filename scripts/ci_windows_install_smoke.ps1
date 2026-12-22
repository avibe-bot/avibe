<#
CI-only runner for the Windows installer smoke test in .github/workflows/lint.yml.

Runs install.ps1 under an 8-minute silence watchdog (default 480 s) without
modifying install.ps1. If either install attempt goes silent for the configured
window, captures a credential-scrubbed diagnostic bundle before terminating the
hung process tree and failing the step:
  - processes.txt: Win32_Process list with PID, PPID, name, timestamps, CPU, RSS, and CommandLine
  - generations.txt: sizes, file counts, and newest mtimes of install-generations, temp scratch, and uv caches
  - uv-verbose.log: scrubbed RUST_LOG=uv=debug output (from live uv tee wrapper + open temp stderr files)
  - vibe-remote-log-tail.txt: scrubbed tail of ~/.avibe/logs/vibe_remote.log if present
  - install-stdout-tail.txt: scrubbed installer output captured up to the stall
  - summary.txt: concise summary also printed to the CI log
#>

param(
    [string]$InstallerPath = ".\install.ps1",
    [string]$WheelPath = "",
    [string]$DiagDir = "windows-install-stall-diag",
    [string]$OutputLogPath = "install-output.log",
    [int]$SilenceTimeoutSeconds = 480
)

$ErrorActionPreference = "Stop"

$script:UvTeeCSharpSource = @'
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

class CiUvTeeWrapper {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr GetCommandLineW();

    static readonly Regex UrlUserPass = new Regex(
        @"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:]+):([^/\s@]+)@",
        RegexOptions.Compiled
    );
    static readonly Regex UrlUser = new Regex(
        @"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@",
        RegexOptions.Compiled
    );
    static readonly Regex AuthHeader = new Regex(
        @"(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s""']+",
        RegexOptions.Compiled
    );
    static readonly Regex SecretKv = new Regex(
        @"(?i)((?:token|access_token|password|passwd|secret|api_key|apikey)\s*[:=]\s*)([^\s&""']+)",
        RegexOptions.Compiled
    );
    static readonly Regex GhToken = new Regex(
        @"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,})\b",
        RegexOptions.Compiled
    );

    static string Redact(string text) {
        if (string.IsNullOrEmpty(text)) return text ?? "";
        string s = UrlUserPass.Replace(text, "$1<redacted>:<redacted>@");
        s = UrlUser.Replace(s, "$1<redacted>@");
        s = AuthHeader.Replace(s, "$1<redacted>");
        s = SecretKv.Replace(s, "$1<redacted>");
        s = GhToken.Replace(s, "<redacted-token>");
        return s;
    }

    static string ExtractRawArguments() {
        string cmd = Marshal.PtrToStringUni(GetCommandLineW()) ?? "";
        int i = 0;
        while (i < cmd.Length && char.IsWhiteSpace(cmd[i])) i++;
        if (i < cmd.Length && cmd[i] == '"') {
            i++;
            while (i < cmd.Length && cmd[i] != '"') i++;
            if (i < cmd.Length && cmd[i] == '"') i++;
        } else {
            while (i < cmd.Length && !char.IsWhiteSpace(cmd[i])) i++;
        }
        while (i < cmd.Length && char.IsWhiteSpace(cmd[i])) i++;
        return i < cmd.Length ? cmd.Substring(i) : "";
    }

    static int Main() {
        string realUv = Environment.GetEnvironmentVariable("AVIBE_CI_REAL_UV") ?? "";
        string logPath = Environment.GetEnvironmentVariable("AVIBE_CI_UV_LOG") ?? "";
        if (string.IsNullOrEmpty(realUv) || !File.Exists(realUv)) {
            Console.Error.WriteLine("AVIBE_CI_REAL_UV is missing");
            return 97;
        }
        string rawArgs = ExtractRawArguments();
        var psi = new ProcessStartInfo();
        psi.FileName = realUv;
        psi.Arguments = rawArgs;
        psi.UseShellExecute = false;
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        psi.EnvironmentVariables.Remove("AVIBE_CI_REAL_UV");
        psi.EnvironmentVariables.Remove("AVIBE_CI_UV_LOG");
        if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("RUST_LOG"))) {
            psi.EnvironmentVariables["RUST_LOG"] = "uv=debug";
        }

        StreamWriter logWriter = null;
        object logLock = new object();
        if (!string.IsNullOrEmpty(logPath)) {
            try {
                string parent = Path.GetDirectoryName(logPath);
                if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                var fs = new FileStream(logPath, FileMode.Append, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete);
                logWriter = new StreamWriter(fs, new UTF8Encoding(false)) { AutoFlush = true };
            } catch {
                logWriter = null;
            }
        }

        try {
            var proc = Process.Start(psi);
            if (proc == null) return 98;
            if (logWriter != null) {
                lock (logLock) {
                    logWriter.WriteLine(string.Format(
                        "[{0:O}] uv start pid={1} args={2}",
                        DateTime.UtcNow, proc.Id, Redact(rawArgs)
                    ));
                }
            }

            var outThread = new Thread(() => {
                try {
                    byte[] buf = new byte[4096];
                    Stream src = proc.StandardOutput.BaseStream;
                    Stream dst = Console.OpenStandardOutput();
                    int n;
                    while ((n = src.Read(buf, 0, buf.Length)) > 0) {
                        dst.Write(buf, 0, n);
                        dst.Flush();
                    }
                } catch {}
            }) { IsBackground = true };

            var errThread = new Thread(() => {
                try {
                    string line;
                    while ((line = proc.StandardError.ReadLine()) != null) {
                        Console.Error.WriteLine(line);
                        Console.Error.Flush();
                        if (logWriter != null) {
                            lock (logLock) {
                                logWriter.WriteLine(Redact(line));
                            }
                        }
                    }
                } catch {}
            }) { IsBackground = true };

            outThread.Start();
            errThread.Start();
            proc.WaitForExit();
            outThread.Join(5000);
            errThread.Join(5000);
            if (logWriter != null) {
                lock (logLock) {
                    logWriter.WriteLine(string.Format(
                        "[{0:O}] uv exit pid={1} code={2}",
                        DateTime.UtcNow, proc.Id, proc.ExitCode
                    ));
                }
            }
            return proc.ExitCode;
        } finally {
            if (logWriter != null) {
                try { logWriter.Dispose(); } catch {}
            }
        }
    }
}
'@

function Redact-SensitiveText {
    param([string]$Text)

    if ([string]::IsNullOrEmpty($Text)) {
        return ""
    }
    $s = $Text
    $s = [regex]::Replace($s, '([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:]+):([^/\s@]+)@', '$1<redacted>:<redacted>@')
    $s = [regex]::Replace($s, '([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@', '$1<redacted>@')
    $s = [regex]::Replace($s, '(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s"'']+', '$1<redacted>')
    $s = [regex]::Replace($s, '(?i)((?:token|access_token|password|passwd|secret|api_key|apikey)\s*[:=]\s*)([^\s&"'']+)', '$1<redacted>')
    $s = [regex]::Replace($s, '\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,})\b', '<redacted-token>')
    return $s
}

function Read-SharedTextTail {
    param(
        [string]$Path,
        [int]$MaxBytes = 1048576
    )

    if (-not [System.IO.File]::Exists($Path)) {
        return ""
    }
    try {
        $fs = New-Object System.IO.FileStream(
            $Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
        )
        try {
            if ($fs.Length -gt $MaxBytes) {
                $null = $fs.Seek(-$MaxBytes, [System.IO.SeekOrigin]::End)
            }
            $reader = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $true)
            try {
                return $reader.ReadToEnd()
            } finally {
                $reader.Dispose()
            }
        } finally {
            $fs.Dispose()
        }
    } catch {
        return "[unreadable: $($_.Exception.Message)]"
    }
}

function Get-DirectoryStatsSummary {
    param([string]$RootPath)

    if (-not $RootPath -or -not [System.IO.Directory]::Exists($RootPath)) {
        return @{ Exists = $false; Bytes = [int64]0; Files = 0; Dirs = 0; NewestUtc = "" }
    }
    [int64]$bytes = 0
    $files = 0
    $dirs = 0
    [DateTime]$newest = [DateTime]::MinValue
    $stack = New-Object System.Collections.Generic.Stack[System.IO.DirectoryInfo]
    $stack.Push((New-Object System.IO.DirectoryInfo($RootPath)))
    while ($stack.Count -gt 0) {
        $d = $stack.Pop()
        $dirs++
        try {
            foreach ($f in $d.GetFiles()) {
                $files++
                try { $bytes += $f.Length } catch {}
                try {
                    if ($f.LastWriteTimeUtc -gt $newest) { $newest = $f.LastWriteTimeUtc }
                } catch {}
            }
        } catch {}
        try {
            foreach ($sub in $d.GetDirectories()) {
                try {
                    if (($sub.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) {
                        $stack.Push($sub)
                    }
                } catch {}
            }
        } catch {}
    }
    return @{
        Exists = $true
        Bytes = $bytes
        Files = $files
        Dirs = $dirs
        NewestUtc = if ($newest -gt [DateTime]::MinValue) { $newest.ToString("O") } else { "" }
    }
}

function Build-UvTeeWrapper {
    param([string]$OutputExe)

    $csc = $null
    $cmd = Get-Command csc -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source) {
        $csc = $cmd.Source
    } else {
        $winDir = if ($env:SystemRoot) { $env:SystemRoot } else { "C:\Windows" }
        foreach ($rel in @(
            "Microsoft.NET\Framework64\v4.0.30319\csc.exe",
            "Microsoft.NET\Framework\v4.0.30319\csc.exe"
        )) {
            $cand = Join-Path $winDir $rel
            if ([System.IO.File]::Exists($cand)) {
                $csc = $cand
                break
            }
        }
    }
    if (-not $csc) {
        return $false
    }
    $outDir = Split-Path -Parent $OutputExe
    New-Item -ItemType Directory -Force -Path $outDir | Out-Null
    $csPath = Join-Path $outDir "CiUvTeeWrapper.cs"
    [System.IO.File]::WriteAllText($csPath, $script:UvTeeCSharpSource, (New-Object System.Text.UTF8Encoding($false)))
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $csc
    $psi.Arguments = "/nologo /target:exe `"/out:$OutputExe`" `"$csPath`""
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    if ($null -eq $p) {
        return $false
    }
    try {
        $null = $p.StandardOutput.ReadToEnd()
        $null = $p.StandardError.ReadToEnd()
        $null = $p.WaitForExit(60000)
        return ($p.HasExited -and $p.ExitCode -eq 0 -and [System.IO.File]::Exists($OutputExe))
    } finally {
        $p.Dispose()
    }
}

function Save-StallDiagnostics {
    param(
        [string]$AttemptDiagDir,
        [string]$Label,
        [int]$RootPid,
        [double]$ElapsedSeconds,
        [double]$SilenceSeconds,
        [string]$AvibeHome,
        [string]$AttemptTempDir,
        [string]$UvTeeLogPath,
        [string]$AttemptOutputLogPath
    )

    New-Item -ItemType Directory -Force -Path $AttemptDiagDir | Out-Null

    # 1. Process list with command lines (never dumps environment variables).
    $procLines = New-Object System.Collections.Generic.List[string]
    $interestingProcs = New-Object System.Collections.Generic.List[string]
    try {
        $procs = Get-CimInstance -ClassName Win32_Process -ErrorAction Stop | Sort-Object ProcessId
        foreach ($p in $procs) {
            $cmdLine = Redact-SensitiveText -Text ([string]$p.CommandLine)
            $created = if ($p.CreationDate) { $p.CreationDate.ToUniversalTime().ToString("O") } else { "" }
            $wsMb = [Math]::Round(([double]$p.WorkingSetSize) / 1MB, 1)
            $userSec = [Math]::Round(([double]$p.UserModeTime) / 10000000.0, 2)
            $kernSec = [Math]::Round(([double]$p.KernelModeTime) / 10000000.0, 2)
            $line = "PID=$($p.ProcessId) PPID=$($p.ParentProcessId) Name=$($p.Name) Created=$created User=${userSec}s Kern=${kernSec}s RSS=${wsMb}MB Cmd=$cmdLine"
            $procLines.Add($line)
            if ($p.ProcessId -eq $RootPid -or $p.ParentProcessId -eq $RootPid -or
                $p.Name -match '^(?i)(pwsh|powershell|uv|python|vibe|node|cmd|conhost|csc)') {
                $interestingProcs.Add($line)
            }
        }
    } catch {
        $procLines.Add("[failed to enumerate Win32_Process: $($_.Exception.Message)]")
    }
    $processesPath = Join-Path $AttemptDiagDir "processes.txt"
    [System.IO.File]::WriteAllText($processesPath, ($procLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))

    # 2. Generation directories, scratch directories, and uv cache sizes.
    $genLines = New-Object System.Collections.Generic.List[string]
    $genRoot = Join-Path $AvibeHome "runtime\install-generations"
    $rootStats = Get-DirectoryStatsSummary -RootPath $genRoot
    $genLines.Add("install-generations root: $genRoot exists=$($rootStats.Exists) bytes=$($rootStats.Bytes) files=$($rootStats.Files) dirs=$($rootStats.Dirs) newestUtc=$($rootStats.NewestUtc)")
    if ([System.IO.Directory]::Exists($genRoot)) {
        foreach ($entry in (Get-ChildItem -LiteralPath $genRoot -Force -ErrorAction SilentlyContinue | Sort-Object Name)) {
            if ($entry.PSIsContainer) {
                $st = Get-DirectoryStatsSummary -RootPath $entry.FullName
                $markerPath = Join-Path $entry.FullName ".avibe-installing"
                $markerVal = if ([System.IO.File]::Exists($markerPath)) {
                    (Read-SharedTextTail -Path $markerPath -MaxBytes 128).Trim()
                } else {
                    "<absent>"
                }
                $genLines.Add("  generation $($entry.Name): bytes=$($st.Bytes) files=$($st.Files) dirs=$($st.Dirs) newestUtc=$($st.NewestUtc) .avibe-installing=$markerVal")
            } else {
                $genLines.Add("  file $($entry.Name): bytes=$($entry.Length)")
            }
        }
    }
    $uvCacheDir = if ($env:UV_CACHE_DIR) { $env:UV_CACHE_DIR } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "uv\cache" } else { "" }
    $uvPyDir = if ($env:UV_PYTHON_INSTALL_DIR) { $env:UV_PYTHON_INSTALL_DIR } elseif ($env:APPDATA) { Join-Path $env:APPDATA "uv\python" } else { "" }
    foreach ($named in @(
        @{ Name = "attempt-temp"; Path = $AttemptTempDir },
        @{ Name = "uv-cache"; Path = $uvCacheDir },
        @{ Name = "uv-python"; Path = $uvPyDir }
    )) {
        $st = Get-DirectoryStatsSummary -RootPath $named.Path
        $genLines.Add("$($named.Name): $($named.Path) exists=$($st.Exists) bytes=$($st.Bytes) files=$($st.Files) newestUtc=$($st.NewestUtc)")
    }
    if ($AttemptTempDir -and [System.IO.Directory]::Exists($AttemptTempDir)) {
        foreach ($item in (Get-ChildItem -LiteralPath $AttemptTempDir -Force -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc)) {
            if ($item.PSIsContainer) {
                $st = Get-DirectoryStatsSummary -RootPath $item.FullName
                $genLines.Add("  temp-dir $($item.Name): bytes=$($st.Bytes) files=$($st.Files) newestUtc=$($st.NewestUtc)")
            } else {
                $genLines.Add("  temp-file $($item.Name): bytes=$($item.Length) mtimeUtc=$($item.LastWriteTimeUtc.ToString('O'))")
            }
        }
    }
    $generationsPath = Join-Path $AttemptDiagDir "generations.txt"
    [System.IO.File]::WriteAllText($generationsPath, ($genLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))

    # 3. uv verbose log (from tee wrapper and/or live open temp stderr files).
    $uvSections = New-Object System.Collections.Generic.List[string]
    if ($UvTeeLogPath -and [System.IO.File]::Exists($UvTeeLogPath)) {
        $teeText = Redact-SensitiveText -Text (Read-SharedTextTail -Path $UvTeeLogPath -MaxBytes 1572864)
        $uvSections.Add("=== uv-tee-log ($UvTeeLogPath) ===`n$teeText")
    }
    if ($AttemptTempDir -and [System.IO.Directory]::Exists($AttemptTempDir)) {
        foreach ($tmpFile in (Get-ChildItem -LiteralPath $AttemptTempDir -Filter "*.tmp" -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc)) {
            $body = Redact-SensitiveText -Text (Read-SharedTextTail -Path $tmpFile.FullName -MaxBytes 524288)
            if ($body.Trim().Length -gt 0) {
                $uvSections.Add("=== temp-file $($tmpFile.Name) (bytes=$($tmpFile.Length)) ===`n$body")
            }
        }
    }
    if ($uvSections.Count -eq 0) {
        $uvSections.Add("[no uv verbose output captured]")
    }
    $uvLogOut = Join-Path $AttemptDiagDir "uv-verbose.log"
    $uvJoined = ($uvSections -join "`n`n") + "`n"
    [System.IO.File]::WriteAllText($uvLogOut, $uvJoined, (New-Object System.Text.UTF8Encoding($false)))

    # 4. vibe_remote.log tail and installer stdout tail (both scrubbed).
    $vibeLogSrc = Join-Path $AvibeHome "logs\vibe_remote.log"
    if ([System.IO.File]::Exists($vibeLogSrc)) {
        $vibeTail = Redact-SensitiveText -Text (Read-SharedTextTail -Path $vibeLogSrc -MaxBytes 262144)
        [System.IO.File]::WriteAllText((Join-Path $AttemptDiagDir "vibe-remote-log-tail.txt"), $vibeTail, (New-Object System.Text.UTF8Encoding($false)))
    }
    if ($AttemptOutputLogPath -and [System.IO.File]::Exists($AttemptOutputLogPath)) {
        $outTail = Redact-SensitiveText -Text (Read-SharedTextTail -Path $AttemptOutputLogPath -MaxBytes 262144)
        [System.IO.File]::WriteAllText((Join-Path $AttemptDiagDir "install-stdout-tail.txt"), $outTail, (New-Object System.Text.UTF8Encoding($false)))
    }

    # 5. Summary written to disk and echoed to CI console.
    $uvTailLines = ($uvJoined -split "`r?`n") | Select-Object -Last 40
    $summaryLines = New-Object System.Collections.Generic.List[string]
    $summaryLines.Add("=== WINDOWS INSTALL SMOKE STALL DIAGNOSTICS ===")
    $summaryLines.Add("Attempt: $Label | RootPid: $RootPid | Elapsed: $([Math]::Round($ElapsedSeconds, 1))s | Silent: $([Math]::Round($SilenceSeconds, 1))s")
    $summaryLines.Add("Diagnostics dir: $AttemptDiagDir")
    $summaryLines.Add("")
    $summaryLines.Add("--- Generations & caches ---")
    foreach ($l in $genLines) { $summaryLines.Add($l) }
    $summaryLines.Add("")
    $summaryLines.Add("--- Relevant processes ---")
    foreach ($l in $interestingProcs) { $summaryLines.Add($l) }
    $summaryLines.Add("")
    $summaryLines.Add("--- uv verbose log (last 40 lines) ---")
    foreach ($l in $uvTailLines) { $summaryLines.Add($l) }
    $summaryText = ($summaryLines -join "`n") + "`n"
    [System.IO.File]::WriteAllText((Join-Path $AttemptDiagDir "summary.txt"), $summaryText, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host $summaryText
}

function Stop-ProcessTree {
    param([System.Diagnostics.Process]$Process)

    if ($null -eq $Process) {
        return
    }
    try {
        if (-not $Process.HasExited) {
            $pidToKill = $Process.Id
            $sysDir = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::System)
            $taskkillPath = if ($sysDir) { [System.IO.Path]::Combine($sysDir, "taskkill.exe") } else { "C:\Windows\System32\taskkill.exe" }
            try {
                $tk = [System.Diagnostics.ProcessStartInfo]::new()
                $tk.FileName = $taskkillPath
                $tk.Arguments = "/T /F /PID $pidToKill"
                $tk.UseShellExecute = $false
                $tk.CreateNoWindow = $true
                $tk.RedirectStandardOutput = $true
                $tk.RedirectStandardError = $true
                $tkProc = [System.Diagnostics.Process]::Start($tk)
                if ($null -ne $tkProc) {
                    $null = $tkProc.WaitForExit(10000)
                    $tkProc.Dispose()
                }
            } catch {}
            try {
                if (-not $Process.HasExited) {
                    $Process.Kill($true)
                }
            } catch {
                try {
                    if (-not $Process.HasExited) { $Process.Kill() }
                } catch {}
            }
            try { $null = $Process.WaitForExit(5000) } catch {}
        }
    } catch {}
}

function Invoke-WatchedInstallerAttempt {
    param(
        [string]$Label,
        [string]$InstallerPath,
        [string]$WheelPath,
        [string]$DiagDir,
        [string]$OutputLogPath,
        [int]$SilenceTimeoutSeconds = 480,
        [string]$AvibeHome = "",
        [string]$RealUvPath = ""
    )

    if (-not $AvibeHome) {
        $AvibeHome = if ($env:AVIBE_HOME) { $env:AVIBE_HOME } else { Join-Path $env:USERPROFILE ".avibe" }
    }
    $baseTemp = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $runId = [Guid]::NewGuid().ToString("N")
    $attemptTempDir = Join-Path $baseTemp "ci-win-install-temp-$Label-$runId"
    $teeBinDir = Join-Path $baseTemp "ci-uv-tee-$Label-$runId"
    $uvTeeLogPath = Join-Path $baseTemp "ci-uv-verbose-$Label-$runId.log"
    New-Item -ItemType Directory -Force -Path $attemptTempDir | Out-Null

    $useTee = $false
    if ($RealUvPath -and [System.IO.File]::Exists($RealUvPath)) {
        $teeExe = Join-Path $teeBinDir "uv.exe"
        if (Build-UvTeeWrapper -OutputExe $teeExe) {
            $useTee = $true
        }
    }

    $pwshExe = (Get-Process -Id $PID).Path
    if (-not $pwshExe) {
        $pwshExe = (Get-Command pwsh -ErrorAction Stop | Select-Object -First 1).Source
    }
    $resolvedInstaller = (Resolve-Path -LiteralPath $InstallerPath).ProviderPath

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $pwshExe
    $psi.Arguments = "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$resolvedInstaller`""
    $psi.WorkingDirectory = (Get-Location).ProviderPath
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true

    if ($WheelPath) {
        $psi.EnvironmentVariables["AVIBE_INSTALL_PACKAGE_SPEC"] = $WheelPath
    }
    $psi.EnvironmentVariables["RUST_LOG"] = "uv=debug"
    $psi.EnvironmentVariables["TEMP"] = $attemptTempDir
    $psi.EnvironmentVariables["TMP"] = $attemptTempDir
    $pathParts = New-Object System.Collections.Generic.List[string]
    if ($useTee) {
        $pathParts.Add($teeBinDir)
        $psi.EnvironmentVariables["AVIBE_CI_REAL_UV"] = $RealUvPath
        $psi.EnvironmentVariables["AVIBE_CI_UV_LOG"] = $uvTeeLogPath
    } elseif ($RealUvPath -and [System.IO.File]::Exists($RealUvPath)) {
        $pathParts.Add((Split-Path -Parent $RealUvPath))
    }
    $currentPath = $psi.EnvironmentVariables["PATH"]
    if ($currentPath) {
        $pathParts.Add($currentPath)
    }
    if ($pathParts.Count -gt 0) {
        $psi.EnvironmentVariables["PATH"] = ($pathParts -join ";")
    }

    $logWriter = $null
    if ($OutputLogPath) {
        $logParent = Split-Path -Parent $OutputLogPath
        if ($logParent) {
            New-Item -ItemType Directory -Force -Path $logParent | Out-Null
        }
        $logFs = New-Object System.IO.FileStream(
            $OutputLogPath,
            [System.IO.FileMode]::Create,
            [System.IO.FileAccess]::Write,
            ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
        )
        $logWriter = New-Object System.IO.StreamWriter($logFs, (New-Object System.Text.UTF8Encoding($false)))
        $logWriter.AutoFlush = $true
    }

    $proc = $null
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    $lastOutputSec = 0.0
    $exitedAtSec = -1.0
    try {
        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        if (-not $proc.Start()) {
            throw "Failed to launch installer process for attempt '$Label'"
        }
        $outTask = $proc.StandardOutput.ReadLineAsync()
        $errTask = $proc.StandardError.ReadLineAsync()
        $outDone = $false
        $errDone = $false

        while (-not ($proc.HasExited -and $outDone -and $errDone)) {
            $progressed = $false
            while (-not $outDone -and $outTask.IsCompleted) {
                $line = $null
                try { $line = $outTask.GetAwaiter().GetResult() } catch { $outDone = $true; break }
                if ($null -eq $line) {
                    $outDone = $true
                } else {
                    $progressed = $true
                    $lastOutputSec = $stopwatch.Elapsed.TotalSeconds
                    Write-Host $line
                    if ($null -ne $logWriter) { $logWriter.WriteLine($line) }
                    $outTask = $proc.StandardOutput.ReadLineAsync()
                }
            }
            while (-not $errDone -and $errTask.IsCompleted) {
                $line = $null
                try { $line = $errTask.GetAwaiter().GetResult() } catch { $errDone = $true; break }
                if ($null -eq $line) {
                    $errDone = $true
                } else {
                    $progressed = $true
                    $lastOutputSec = $stopwatch.Elapsed.TotalSeconds
                    Write-Host $line
                    if ($null -ne $logWriter) { $logWriter.WriteLine($line) }
                    $errTask = $proc.StandardError.ReadLineAsync()
                }
            }

            if ($proc.HasExited) {
                if ($exitedAtSec -lt 0.0) {
                    $exitedAtSec = $stopwatch.Elapsed.TotalSeconds
                } elseif (($stopwatch.Elapsed.TotalSeconds - $exitedAtSec) -ge 5.0) {
                    Write-Warning "Installer attempt '$Label' exited but a child kept stdout/stderr open for 5s; stopping drain."
                    break
                }
            } else {
                $silentSec = $stopwatch.Elapsed.TotalSeconds - $lastOutputSec
                if ($SilenceTimeoutSeconds -gt 0 -and $silentSec -ge $SilenceTimeoutSeconds) {
                    $attemptDiagDir = Join-Path $DiagDir $Label
                    Save-StallDiagnostics `
                        -AttemptDiagDir $attemptDiagDir `
                        -Label $Label `
                        -RootPid $proc.Id `
                        -ElapsedSeconds $stopwatch.Elapsed.TotalSeconds `
                        -SilenceSeconds $silentSec `
                        -AvibeHome $AvibeHome `
                        -AttemptTempDir $attemptTempDir `
                        -UvTeeLogPath $uvTeeLogPath `
                        -AttemptOutputLogPath $OutputLogPath
                    Stop-ProcessTree -Process $proc
                    throw "Windows installer smoke ('$Label') produced no output for $SilenceTimeoutSeconds seconds; diagnostics saved to $attemptDiagDir"
                }
            }

            if (-not $progressed) {
                Start-Sleep -Milliseconds 200
            }
        }

        $proc.WaitForExit()
        return $proc.ExitCode
    } finally {
        if ($null -ne $proc) {
            if (-not $proc.HasExited) {
                Stop-ProcessTree -Process $proc
            }
            try { $proc.Dispose() } catch {}
        }
        if ($null -ne $logWriter) {
            try { $logWriter.Dispose() } catch {}
        }
        foreach ($cleanupPath in @($attemptTempDir, $teeBinDir, $uvTeeLogPath)) {
            if ($cleanupPath -and (Test-Path -LiteralPath $cleanupPath)) {
                Remove-Item -LiteralPath $cleanupPath -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Invoke-WindowsInstallSmoke {
    param(
        [string]$InstallerPath = ".\install.ps1",
        [string]$WheelPath = "",
        [string]$DiagDir = "windows-install-stall-diag",
        [string]$OutputLogPath = "install-output.log",
        [int]$SilenceTimeoutSeconds = 480
    )

    if (-not $WheelPath) {
        $wheelItem = Get-ChildItem dist\*.whl -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $wheelItem) {
            throw "Missing wheel artifact"
        }
        $WheelPath = $wheelItem.FullName
    }

    $firstExit = Invoke-WatchedInstallerAttempt `
        -Label "initial" `
        -InstallerPath $InstallerPath `
        -WheelPath $WheelPath `
        -DiagDir $DiagDir `
        -OutputLogPath $OutputLogPath `
        -SilenceTimeoutSeconds $SilenceTimeoutSeconds
    if ($firstExit -ne 0) {
        throw "Initial installer failed with exit code $firstExit"
    }

    if (-not (Select-String -Path $OutputLogPath -Pattern 'avibe-os installed successfully \(from custom package spec\)' -Quiet)) {
        throw "Installer output missing custom package success message"
    }
    if (-not (Select-String -Path $OutputLogPath -Pattern 'install.ps1))) -Uninstall' -SimpleMatch -Quiet)) {
        throw "Installer output does not point to the uninstall owner"
    }

    # One replacement exercises retirement through the real Windows
    # hardlink/copy launcher. Wrap the installed uv.exe transparently to keep
    # RUST_LOG=uv=debug output live on disk across both current and quiet installers.
    $realUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (-not [System.IO.File]::Exists($realUv)) {
        $uvCmd = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($uvCmd -and $uvCmd.Source) { $realUv = $uvCmd.Source }
    }
    $replacementLog = Join-Path ([System.IO.Path]::GetDirectoryName((Resolve-Path -LiteralPath $OutputLogPath).ProviderPath)) "install-replacement.log"
    $secondExit = Invoke-WatchedInstallerAttempt `
        -Label "replacement" `
        -InstallerPath $InstallerPath `
        -WheelPath $WheelPath `
        -DiagDir $DiagDir `
        -OutputLogPath $replacementLog `
        -SilenceTimeoutSeconds $SilenceTimeoutSeconds `
        -RealUvPath $realUv
    if ($secondExit -ne 0) {
        throw "Replacement installer failed with exit code $secondExit"
    }

    $generations = @(Get-ChildItem "$env:USERPROFILE\.avibe\runtime\install-generations" -Directory)
    if ($generations.Count -ne 1) {
        $names = ($generations | ForEach-Object { $_.Name }) -join ", "
        $logPath = Join-Path $env:USERPROFILE ".avibe\logs\vibe_remote.log"
        if (Test-Path -LiteralPath $logPath) {
            Write-Host "Retention log tail:"
            Get-Content -LiteralPath $logPath -Tail 120
        }
        throw "Expected one selected generation, found $($generations.Count): $names"
    }
}

if ($MyInvocation.InvocationName -ne ".") {
    Invoke-WindowsInstallSmoke `
        -InstallerPath $InstallerPath `
        -WheelPath $WheelPath `
        -DiagDir $DiagDir `
        -OutputLogPath $OutputLogPath `
        -SilenceTimeoutSeconds $SilenceTimeoutSeconds
    $global:LASTEXITCODE = 0
}
