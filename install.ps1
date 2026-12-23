# Avibe Installation Script for Windows
# Usage: irm https://avibe.bot/install.ps1 | iex
# Uninstall, keeping your data:
#   & ([scriptblock]::Create((irm https://avibe.bot/install.ps1))) -Uninstall
# Add -Purge to also delete your data. A session that cannot prompt also needs -Yes.
# The uninstaller never deletes through a link; anything behind a link is reported for you to remove.
#
# Prerequisites: None! uv will be installed automatically and manages Python for you.

param(
    # Remove Avibe itself and keep your data.
    [switch]$Uninstall,
    # With -Uninstall, also delete your Avibe data. This cannot be undone.
    [switch]$Purge,
    # Confirm -Purge without a prompt.
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$script:IsFileInvocation = $false
try {
    $hostArgs = [System.Environment]::GetCommandLineArgs()
    $sawNoExit = $false
    $sawFile = $false
    for ($idx = 1; $idx -lt $hostArgs.Length; $idx++) {
        $arg = $hostArgs[$idx]
        if ($arg -match '^(?i)-noe(x(i(t)?)?)?$') {
            $sawNoExit = $true
            continue
        }
        if ($arg -ieq "-File" -or $arg -ieq "-f") {
            $sawFile = $true
            break
        }
        if ($arg -ieq "-Command" -or $arg -ieq "-c" -or $arg -ieq "-EncodedCommand" -or $arg -ieq "-e" -or $arg -ieq "-ec") {
            break
        }
    }
    if ($sawFile -and -not $sawNoExit) {
        $script:IsFileInvocation = $true
    }
} catch {}
$script:UvWatchCacheResolved = $false
$script:UvWatchCachePaths = @()
$script:UvWatchCacheDisabled = $false

# Configuration
$REPO = "avibe-bot/avibe"
$PACKAGE_NAME = "avibe-os"
$NODE_MINIMUM_REQUIREMENT = "20.19+ or 22.12+"
# uv 0.10.8 and later fetch managed Python from Astral's CDN and fall back to
# GitHub; earlier uv fetches it from GitHub only. Get-UvPythonInstallMirror
# gives earlier uv the CDN for the install step unless the user chose a source.
$ASTRAL_PYTHON_INSTALL_MIRROR = "https://releases.astral.sh/github/python-build-standalone/releases/download"
$PUBLIC_INSTALL_SCRIPT_URL = "https://avibe.bot/install.ps1"
# The fixed stable-launcher locations launcher discovery checks beside PATH and
# uv's configured tool bin. Keep in step with INSTALLER_LAUNCHER_DIRS in
# vibe/upgrade.py; entries without a drive do not apply on Windows.
$INSTALLER_LAUNCHER_DIRS = @("~/.local/bin", "~/bin", "/usr/local/bin", "/opt/homebrew/bin")

function Write-Banner {
    Write-Host @"
    ___          _ __
   /   | _   __ (_) /_  ___
  / /| || | / // / __ \/ _ \
 / ___ || |/ // / /_/ /  __/
/_/  |_||___//_/_.___/\___/
"@ -ForegroundColor Blue
    Write-Host "The local-first Agent OS for Web and chat" -ForegroundColor Green
    Write-Host ""
}

function Write-Info {
    param([string]$Message)
    Write-Host "[INFO] " -ForegroundColor Blue -NoNewline
    Write-Host $Message
}

function Write-Success {
    param([string]$Message)
    Write-Host "[OK] " -ForegroundColor Green -NoNewline
    Write-Host $Message
}

function Write-Warning {
    param([string]$Message)
    Write-Host "[WARN] " -ForegroundColor Yellow -NoNewline
    Write-Host $Message
}

function Write-Error {
    param([string]$Message)
    Write-Host "[ERROR] " -ForegroundColor Red -NoNewline
    Write-Host $Message
    exit 1
}

function Test-Command {
    param([string]$Command)
    $null = Get-Command $Command -ErrorAction SilentlyContinue
    return $?
}

function Resolve-InstallPath {
    param([string]$Path)

    $expanded = $Path
    if ($expanded -eq "~") {
        $expanded = $env:USERPROFILE
    } elseif ($expanded.StartsWith("~\") -or $expanded.StartsWith("~/")) {
        $expanded = Join-Path $env:USERPROFILE $expanded.Substring(2)
    }
    if (-not [System.IO.Path]::IsPathRooted($expanded)) {
        $expanded = Join-Path (Get-Location) $expanded
    }
    return [System.IO.Path]::GetFullPath($expanded)
}

function Get-StableBinDirectory {
    $configured = $env:UV_TOOL_BIN_DIR
    $directory = if ($configured) { $configured } else { Join-Path $env:USERPROFILE ".local\bin" }
    return Resolve-InstallPath $directory
}

function Test-DesktopTrampoline {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $false
    }
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($item.LinkType -or ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            return $false
        }
        $lines = Get-Content -LiteralPath $Path -TotalCount 5 -ErrorAction Stop
        return ($lines -contains "rem AVIBE_DESKTOP_TRAMPOLINE_V1")
    } catch {
        return $false
    }
}

function Get-DesktopTrampolineHash {
    param([string]$Path)

    if (-not (Test-DesktopTrampoline $Path)) {
        return $null
    }
    try {
        return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
    } catch {
        return $null
    }
}

function Get-LauncherState {
    param(
        [string]$Launcher,
        [string]$RuntimeHome
    )

    $state = @{
        Exists = Test-Path -LiteralPath $Launcher
        SourcePath = $null
        ActivationOwner = $null
    }
    if (-not $state.Exists) {
        return $state
    }

    $previousPythonPath = $env:PYTHONPATH
    $previousPythonHome = $env:PYTHONHOME
    $previousAvibeHome = $env:AVIBE_HOME
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
    $env:AVIBE_HOME = $RuntimeHome
    Push-Location $RuntimeHome
    try {
        $protocol = Invoke-NativeCommand -FilePath $Launcher -Arguments @("__activate-install", "--protocol-version")
        if ((Get-InstallProtocolVersion $protocol) -ge 2) {
            $snapshot = Invoke-NativeCommand `
                -FilePath $Launcher `
                -Arguments @("__activate-install", "--snapshot", "--launcher", $Launcher)
            if ($snapshot.Success -and $snapshot.Stdout.Trim()) {
                $state.SourcePath = $snapshot.Stdout.Trim()
                $owner = Join-Path $state.SourcePath "bin\vibe.exe"
                if (Test-Path -LiteralPath $owner) {
                    $state.ActivationOwner = $owner
                }
                return $state
            }
        }
    } catch {
        # Released pre-protocol launchers fall through to legacy link discovery.
    } finally {
        Pop-Location
        if ($null -eq $previousPythonPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $previousPythonPath }
        if ($null -eq $previousPythonHome) { Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousPythonHome }
        if ($null -eq $previousAvibeHome) { Remove-Item Env:AVIBE_HOME -ErrorAction SilentlyContinue } else { $env:AVIBE_HOME = $previousAvibeHome }
    }
    try {
        $item = Get-Item -LiteralPath $Launcher -ErrorAction Stop
        $target = @($item.Target)[0]
        if (-not $target) {
            return $state
        }
        if (-not [System.IO.Path]::IsPathRooted($target)) {
            $target = Join-Path $item.DirectoryName $target
        }
        $state.SourcePath = Resolve-InstallPath $target
        $state.ActivationOwner = $state.SourcePath
    } catch {
        return $state
    }
    return $state
}

function Invoke-WebScriptWithRetry {
    param([string]$Url)

    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            return Invoke-RestMethod -Uri $Url -TimeoutSec 30
        } catch {
            if ($attempt -eq 3) {
                throw
            }
            $delay = [Math]::Pow(2, $attempt - 1)
            Write-Warning "Dependency request failed (attempt $attempt/3); retrying in $delay second(s)."
            Start-Sleep -Seconds $delay
        }
    }
}

function Test-Node {
    if (-not (Test-Command "node")) {
        return $false
    }
    try {
        $version = (& node --version).Trim().TrimStart("v")
        $parts = $version.Split(".")
        $major = [int]$parts[0]
        $minor = [int]$parts[1]
        if ($major -eq 20) {
            return $minor -ge 19
        }
        if ($major -gt 22) {
            return $true
        }
        if ($major -eq 22) {
            return $minor -ge 12
        }
        return $false
    } catch {
        return $false
    }
}

function Install-Node {
    if ($env:VIBE_INSTALL_SKIP_NODE -eq "1") {
        Write-Warning "Skipping Node.js installation because VIBE_INSTALL_SKIP_NODE=1"
        return
    }

    if (Test-Node) {
        Write-Success "Node.js is already installed"
        return
    }

    Write-Info "Installing Node.js $NODE_MINIMUM_REQUIREMENT for Show Pages runtime..."
    if (Test-Command "winget") {
        $result = Invoke-NativeCommand -FilePath "winget" -Arguments @(
            "install",
            "OpenJS.NodeJS.LTS",
            "--accept-source-agreements",
            "--accept-package-agreements",
            "--silent"
        )
        if (-not $result.Success) {
            $message = "Failed to install Node.js with winget"
            if ($result.Output) {
                $message += ":`n$($result.Output)"
            }
            throw $message
        }

        $persistedPath = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
        $env:Path = $env:Path + ";" + $persistedPath
        if (Test-Node) {
            Write-Success "Node.js installed successfully"
            return
        }
    }

    throw "Node.js $NODE_MINIMUM_REQUIREMENT is required for Show Pages runtime. Please install Node.js LTS from https://nodejs.org/ if needed."
}

function Install-NodeOptional {
    try {
        Install-Node
    } catch {
        $message = ($_ | Out-String).Trim()
        if ($message) {
            Write-Warning $message
        }
        Write-Warning "Node.js $NODE_MINIMUM_REQUIREMENT is not available, so managed Show Pages may install/start later when first used."
        Write-Warning "Continuing with Avibe installation; install Node.js manually if Show Pages runtime reports it missing."
    }
}

function Install-Uv {
    if (Test-Command "uv") {
        Write-Success "uv is already installed"
        return
    }
    
    Write-Info "Installing uv (will also manage Python automatically)..."
    
    try {
        Invoke-WebScriptWithRetry "https://astral.sh/uv/install.ps1" | iex
        
        # Refresh PATH
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
        
        if (Test-Command "uv") {
            Write-Success "uv installed successfully"
        } else {
            # Check common locations
            $uvPath = "$env:USERPROFILE\.local\bin\uv.exe"
            if (Test-Path $uvPath) {
                $env:Path += ";$env:USERPROFILE\.local\bin"
                Write-Success "uv installed successfully"
            } else {
                throw "uv not found after installation"
            }
        }
    } catch {
        Write-Error "Failed to install uv. Please install it manually: https://docs.astral.sh/uv/"
    }
}

# The Python download mirror the install step should give uv, if any. Newer uv
# is left alone: an explicit mirror turns its GitHub fallback off.
function Get-UvPythonInstallMirror {
    if ((Test-Path Env:UV_PYTHON_INSTALL_MIRROR) -or (Test-Path Env:UV_PYTHON_DOWNLOADS_JSON_URL)) {
        return $null
    }
    $version = try { (& uv --version 2>$null) -join " " } catch { "" }
    if (-not ($version -match '^uv (\d+)\.(\d+)\.(\d+)') -or
        [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])" -ge [version]"0.10.8") {
        return $null
    }

    # uv resolves its own config files, so a Python source the user chose there
    # is kept. A config uv cannot load keeps uv's default too.
    $settings = try { (& uv tool install --show-settings $PACKAGE_NAME 2>$null) -join "`n" } catch { "" }
    if (-not $settings -or $LASTEXITCODE -ne 0 -or
        $settings -match 'python_(install_mirror|downloads_json_url): Some\(') {
        return $null
    }
    return $ASTRAL_PYTHON_INSTALL_MIRROR
}

function Invoke-NativeCommand {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )

    $stdoutPath = [System.IO.Path]::GetTempFileName()
    $stderrPath = [System.IO.Path]::GetTempFileName()

    try {
        # PowerShell's call operator preserves the argument vector. In
        # contrast, Start-Process joins ArgumentList with spaces and loses the
        # boundaries around paths containing whitespace.
        & $FilePath @Arguments 1> $stdoutPath 2> $stderrPath
        $exitCode = $LASTEXITCODE

        $stdout = if (Test-Path $stdoutPath) { [System.IO.File]::ReadAllText($stdoutPath) } else { "" }
        $stderr = if (Test-Path $stderrPath) { [System.IO.File]::ReadAllText($stderrPath) } else { "" }
        $capturedOutput = @()

        foreach ($streamOutput in @($stdout, $stderr)) {
            $trimmedOutput = $streamOutput.Trim()
            if ($trimmedOutput) {
                $capturedOutput += $trimmedOutput
            }
        }

        return @{
            Success = ($exitCode -eq 0)
            ExitCode = $exitCode
            Stdout = $stdout.Trim()
            Stderr = $stderr.Trim()
            Output = ($capturedOutput -join [System.Environment]::NewLine).Trim()
        }
    } catch {
        $capturedOutput = @()
        $stdout = ""
        $stderr = ""

        if (Test-Path $stdoutPath) {
            $stdout = [System.IO.File]::ReadAllText($stdoutPath).Trim()
            if ($stdout) { $capturedOutput += $stdout }
        }
        if (Test-Path $stderrPath) {
            $stderr = [System.IO.File]::ReadAllText($stderrPath).Trim()
            if ($stderr) { $capturedOutput += $stderr }
        }

        $errorText = ($_ | Out-String).Trim()
        if ($errorText) {
            $capturedOutput += $errorText
        }
        $capturedStderr = (($stderr, $errorText) | Where-Object { $_ }) -join [System.Environment]::NewLine

        return @{
            Success = $false
            ExitCode = 1
            Stdout = $stdout
            Stderr = $capturedStderr
            Output = ($capturedOutput -join [System.Environment]::NewLine).Trim()
        }
    } finally {
        foreach ($path in @($stdoutPath, $stderrPath)) {
            if (Test-Path $path) {
                Remove-Item $path -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Get-InstallProtocolVersion {
    param([object]$Result)

    if (-not $Result.Success) {
        return 0
    }
    [int]$version = 0
    if (-not [int]::TryParse($Result.Stdout.Trim(), [ref]$version)) {
        return 0
    }
    return $version
}

function Activate-LegacyInstallCandidate {
    param(
        [string]$Candidate,
        [string]$StableLauncher,
        [string]$StableBin,
        [string]$GenerationRoot
    )

    $probe = Invoke-MonitoredNativeCommand -FilePath $Candidate -Arguments @("--help") -StallNoticeSeconds 0 -CaptureOutput
    if (-not $probe.Success) {
        return @{
            Success = $false
            ExitCode = $probe.ExitCode
            Output = if ($probe.Output) { $probe.Output } else { "candidate vibe launcher failed its startup probe" }
        }
    }

    $replacement = Join-Path $StableBin ("vibe.exe.avibe-" + [Guid]::NewGuid().ToString("N") + ".new")
    $moved = $false
    try {
        try {
            New-Item -ItemType SymbolicLink -Path $replacement -Target $Candidate -ErrorAction Stop | Out-Null
        } catch {
            try {
                New-Item -ItemType HardLink -Path $replacement -Target $Candidate -ErrorAction Stop | Out-Null
            } catch {
                Copy-Item -LiteralPath $Candidate -Destination $replacement -Force -ErrorAction Stop
            }
        }
        # This fallback is fresh-install only. File.Move atomically refuses to
        # overwrite a launcher that appeared while the candidate was staging.
        [System.IO.File]::Move($replacement, $StableLauncher)
        $moved = $true
    } catch {
        return @{ Success = $false; ExitCode = 1; Output = (($_ | Out-String).Trim()) }
    } finally {
        if (-not $moved) {
            try {
                if ([System.IO.File]::Exists($replacement)) {
                    [System.IO.File]::Delete($replacement)
                }
            } catch {}
        }
    }

    $markerReplacement = $null
    try {
        $marker = Join-Path $StableBin ".vibe.exe.avibe-generation"
        $markerReplacement = Join-Path $StableBin (".vibe.exe.avibe-generation-" + [Guid]::NewGuid().ToString("N") + ".new")
        Set-Content -LiteralPath $markerReplacement -Value $GenerationRoot -Encoding UTF8
        Move-Item -Force -Path $markerReplacement -Destination $marker
    } catch {
        if ($markerReplacement) {
            Remove-Item -LiteralPath $markerReplacement -Force -ErrorAction SilentlyContinue
        }
        Write-Warning "Could not record the legacy install generation; retained all installed generations."
    }
    return @{ Success = $true; ExitCode = 0; Output = "" }
}

function Get-RuntimeHome {
    $defaultHome = Join-Path $env:USERPROFILE ".avibe"
    $legacyHome = Join-Path $env:USERPROFILE ".vibe_remote"
    $runtimeHome = if ($env:AVIBE_HOME) {
        $env:AVIBE_HOME
    } elseif (Test-Path $defaultHome) {
        $defaultHome
    } elseif (Test-Path $legacyHome) {
        $legacyHome
    } else {
        $defaultHome
    }
    return Resolve-InstallPath $runtimeHome
}

# Windows on Arm, whatever this PowerShell process runs as: an emulated x64
# shell can still find an arm64 uv, which would pick an arm64 Python.
function Test-WindowsOnArm {
    if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64" -or $env:PROCESSOR_ARCHITEW6432 -eq "ARM64") {
        return $true
    }
    try {
        # Win32_Processor.Architecture 12 is ARM64, reported for the hardware.
        return [bool]@(Get-CimInstance -ClassName Win32_Processor -ErrorAction Stop | Where-Object { $_.Architecture -eq 12 }).Count
    } catch {
        return $false
    }
}

function Format-NativeArgument {
    param([string]$Value)

    if ($null -eq $Value -or $Value.Length -eq 0) {
        return '""'
    }
    if ($Value -notmatch '[\s"&|<>^()]') {
        return $Value
    }
    $sb = New-Object System.Text.StringBuilder
    $null = $sb.Append('"')
    $backslashes = 0
    for ($i = 0; $i -lt $Value.Length; $i++) {
        $ch = $Value[$i]
        if ($ch -eq '\') {
            $backslashes++
        } elseif ($ch -eq '"') {
            $null = $sb.Append('\', $backslashes * 2 + 1)
            $null = $sb.Append('"')
            $backslashes = 0
        } else {
            if ($backslashes -gt 0) {
                $null = $sb.Append('\', $backslashes)
                $backslashes = 0
            }
            $null = $sb.Append($ch)
        }
    }
    if ($backslashes -gt 0) {
        $null = $sb.Append('\', $backslashes * 2)
    }
    $null = $sb.Append('"')
    return $sb.ToString()
}

function Format-NativeArgumentList {
    param([string[]]$Arguments)

    $formatted = @()
    foreach ($arg in $Arguments) {
        $formatted += (Format-NativeArgument -Value $arg)
    }
    return ($formatted -join ' ')
}

function Test-UvNoCache {
    return ($env:UV_NO_CACHE -match '^(?i)(1|true|yes|on)$')
}

function Invoke-UvPathQuery {
    param([string[]]$Arguments)

    try {
        $cmdInfo = Get-Command -Name "uv" -CommandType Application -ErrorAction Stop | Select-Object -First 1
        if (-not $cmdInfo -or -not $cmdInfo.Source) {
            return $null
        }
        $resolvedPath = $cmdInfo.Source
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $ext = [System.IO.Path]::GetExtension($resolvedPath).ToLowerInvariant()
        if ($ext -eq ".cmd" -or $ext -eq ".bat") {
            $psi.FileName = if ($env:ComSpec) { $env:ComSpec } else { "cmd.exe" }
            $cmdLine = (Format-NativeArgument -Value $resolvedPath) + " " + (Format-NativeArgumentList -Arguments $Arguments)
            $psi.Arguments = "/d /s /c `"$cmdLine`""
        } else {
            $psi.FileName = $resolvedPath
            if ($psi.PSObject.Properties["ArgumentList"]) {
                foreach ($arg in $Arguments) { $null = $psi.ArgumentList.Add($arg) }
            } else {
                $psi.Arguments = Format-NativeArgumentList -Arguments $Arguments
            }
        }
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        # uv writes UTF-8 to pipes regardless of the Windows console code page (e.g. CP936).
        $psi.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $proc = [System.Diagnostics.Process]::Start($psi)
        if ($null -eq $proc) {
            return $null
        }
        try {
            $outTask = $proc.StandardOutput.ReadToEndAsync()
            $errTask = $proc.StandardError.ReadToEndAsync()
            if (-not $proc.WaitForExit(5000)) {
                try { $proc.Kill() } catch {}
                return $null
            }
            if ($proc.ExitCode -ne 0) {
                return $null
            }
            $text = if ($outTask.Wait(2000)) { $outTask.Result } else { "" }
            $null = $errTask.Wait(500)
            $lines = @($text -split "`r?`n")
            if ($lines.Count -gt 0 -and "$($lines[0])".Trim()) {
                return "$($lines[0])".Trim()
            }
        } finally {
            try { $proc.Dispose() } catch {}
        }
    } catch {}
    return $null
}

function Get-UvProgressWatchPaths {
    if ($script:UvWatchCacheResolved) {
        return $script:UvWatchCachePaths
    }
    $script:UvWatchCacheResolved = $true
    $script:UvWatchCachePaths = @()
    if (Test-UvNoCache) {
        $script:UvWatchCacheDisabled = $true
        return $script:UvWatchCachePaths
    }
    $cacheDir = Invoke-UvPathQuery -Arguments @("--color", "never", "cache", "dir")
    if (-not $cacheDir -or -not [System.IO.Directory]::Exists($cacheDir)) {
        $cacheDir = if ($env:UV_CACHE_DIR) {
            $env:UV_CACHE_DIR
        } elseif ($env:LOCALAPPDATA) {
            Join-Path $env:LOCALAPPDATA "uv\cache"
        } else {
            $null
        }
    }
    $pythonDir = Invoke-UvPathQuery -Arguments @("--color", "never", "python", "dir")
    if (-not $pythonDir -or -not [System.IO.Directory]::Exists($pythonDir)) {
        $pythonDir = if ($env:UV_PYTHON_INSTALL_DIR) {
            $env:UV_PYTHON_INSTALL_DIR
        } elseif ($env:APPDATA) {
            Join-Path $env:APPDATA "uv\python"
        } else {
            $null
        }
    }
    $paths = @()
    foreach ($dir in @($cacheDir, $pythonDir)) {
        if ($dir -and -not ($paths -contains $dir)) {
            $paths += $dir
        }
    }
    $script:UvWatchCachePaths = $paths
    return $script:UvWatchCachePaths
}

function Measure-DirectoryBytes {
    param(
        [string[]]$Paths,
        [int]$BudgetMs = 0
    )

    [int64]$total = 0
    $timedOut = $false
    $walkSw = [System.Diagnostics.Stopwatch]::StartNew()
    $visitedDirs = 0
    foreach ($root in $Paths) {
        if ($timedOut) { break }
        if (-not $root -or -not [System.IO.Directory]::Exists($root)) {
            continue
        }
        $stack = [System.Collections.Generic.Stack[System.IO.DirectoryInfo]]::new()
        try {
            $stack.Push([System.IO.DirectoryInfo]::new($root))
        } catch {
            continue
        }
        while ($stack.Count -gt 0) {
            $visitedDirs++
            if ($BudgetMs -gt 0 -and ($visitedDirs -band 31) -eq 0 -and $walkSw.ElapsedMilliseconds -gt $BudgetMs) {
                $timedOut = $true
                break
            }
            $dir = $stack.Pop()
            try {
                foreach ($file in $dir.GetFiles()) {
                    try {
                        $total += $file.Length
                    } catch {}
                }
            } catch {}
            try {
                foreach ($sub in $dir.GetDirectories()) {
                    try {
                        if (($sub.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) {
                            $stack.Push($sub)
                        }
                    } catch {}
                }
            } catch {}
        }
    }
    if ($BudgetMs -gt 0 -and $walkSw.ElapsedMilliseconds -gt $BudgetMs) {
        $timedOut = $true
    }
    return @{
        Bytes = $total
        TimedOut = $timedOut
        ElapsedMs = $walkSw.ElapsedMilliseconds
    }
}

function Format-ProgressBytes {
    param([int64]$Bytes)

    if ($Bytes -ge 1048576) {
        return [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, "{0:F1} MB", ($Bytes / 1048576.0))
    }
    $kb = [int64][Math]::Max(1, [Math]::Ceiling($Bytes / 1024.0))
    return "$kb KB"
}

# Run a download/install or activation subprocess directly via .NET Process so:
# 1. Raw uv stdout/stderr are drained to Stream.Null without reaching the screen
#    or disk (uv diagnostics may contain proxy or index credentials).
# 2. Progress is derived from bytes written into staged/cache/Python directories
#    after starting uv, with >=10x pass backoff and a 5s cache-walk cap.
# 3. Ctrl+C (PipelineStoppedException) kills the entire child process tree in a
#    pure-.NET finally block that still runs when the PowerShell pipeline stops.
function Invoke-MonitoredNativeCommand {
    param(
        [string]$FilePath,
        [string[]]$Arguments,
        [string]$WorkingDirectory = "",
        [string]$StageLabel = "",
        [string[]]$OwnedWatchPaths = @(),
        [switch]$WatchUvCache,
        [int]$StallNoticeSeconds = 180,
        [ref]$StallNotified = ([ref]$false),
        [switch]$CaptureOutput
    )

    $resolvedPath = $FilePath
    try {
        if (-not [System.IO.Path]::IsPathRooted($FilePath) -or -not [System.IO.File]::Exists($FilePath)) {
            $cmdInfo = Get-Command -Name $FilePath -CommandType Application -ErrorAction Stop | Select-Object -First 1
            if ($cmdInfo -and $cmdInfo.Source) {
                $resolvedPath = $cmdInfo.Source
            }
        }
    } catch {
        return @{
            Success = $false
            ExitCode = 1
            Stdout = ""
            Stderr = ($_ | Out-String).Trim()
            Output = ($_ | Out-String).Trim()
        }
    }

    $workDir = if ($WorkingDirectory) { $WorkingDirectory } else { (Get-Location).ProviderPath }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $ext = [System.IO.Path]::GetExtension($resolvedPath).ToLowerInvariant()
    if ($ext -eq ".cmd" -or $ext -eq ".bat") {
        $psi.FileName = if ($env:ComSpec) { $env:ComSpec } else { "cmd.exe" }
        $cmdLine = (Format-NativeArgument -Value $resolvedPath)
        if ($Arguments -and $Arguments.Count -gt 0) {
            $cmdLine += " " + (Format-NativeArgumentList -Arguments $Arguments)
        }
        $psi.Arguments = "/d /s /c `"$cmdLine`""
    } else {
        $psi.FileName = $resolvedPath
        if ($psi.PSObject.Properties["ArgumentList"]) {
            foreach ($arg in $Arguments) {
                $null = $psi.ArgumentList.Add($arg)
            }
        } else {
            $psi.Arguments = Format-NativeArgumentList -Arguments $Arguments
        }
    }
    $psi.WorkingDirectory = $workDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true

    $watchEnabled = ($StageLabel.Length -gt 0) -or ($StallNoticeSeconds -gt 0)
    $pollIntervalSec = if ($StallNoticeSeconds -gt 0 -and $StallNoticeSeconds -lt 10) { 0.5 } else { 2.0 }
    $printIntervalSec = if ($StallNoticeSeconds -gt 0 -and $StallNoticeSeconds -lt 30) { 1.0 } else { 5.0 }
    [int64]$prevOwnedBytes = 0
    [int64]$prevCacheBytes = 0
    [int64]$progressBytes = 0
    [int64]$lastSeenProgressBytes = 0
    [int64]$lastPrintedBytes = 0
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    $lastProgressSec = 0.0
    $lastPollSec = 0.0
    $lastPrintSec = 0.0
    $nextPollDelaySec = $pollIntervalSec
    $cachePaths = @()

    $proc = $null
    $procId = 0
    $stdoutTask = $null
    $stderrTask = $null
    try {
        # Snapshot only the brand-new staging dir (1-2 files) before starting uv;
        # start uv immediately so it never waits behind a pre-existing cache walk.
        if ($watchEnabled) {
            $ownedInit = Measure-DirectoryBytes -Paths $OwnedWatchPaths -BudgetMs 2000
            $prevOwnedBytes = $ownedInit.Bytes
        }
        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        if (-not $proc.Start()) {
            return @{
                Success = $false
                ExitCode = 1
                Stdout = ""
                Stderr = "Failed to start $FilePath"
                Output = "Failed to start $FilePath"
            }
        }
        $procId = $proc.Id
        if ($CaptureOutput) {
            $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
            $stderrTask = $proc.StandardError.ReadToEndAsync()
        } else {
            $stdoutTask = $proc.StandardOutput.BaseStream.CopyToAsync([System.IO.Stream]::Null)
            $stderrTask = $proc.StandardError.BaseStream.CopyToAsync([System.IO.Stream]::Null)
        }

        if ($watchEnabled) {
            $baseWalkSec = 0.0
            if ($WatchUvCache -and -not $script:UvWatchCacheDisabled) {
                $cachePaths = @(Get-UvProgressWatchPaths)
                if (-not $script:UvWatchCacheDisabled -and $cachePaths.Count -gt 0) {
                    $cacheInit = Measure-DirectoryBytes -Paths $cachePaths -BudgetMs 5000
                    $baseWalkSec = $cacheInit.ElapsedMs / 1000.0
                    if ($cacheInit.TimedOut) {
                        $script:UvWatchCacheDisabled = $true
                    } else {
                        $prevCacheBytes = $cacheInit.Bytes
                    }
                }
            }
            $lastPollSec = $stopwatch.Elapsed.TotalSeconds
            $lastProgressSec = $lastPollSec
            $nextPollDelaySec = [Math]::Max($pollIntervalSec, $baseWalkSec * 10.0)
        }

        while (-not $proc.HasExited) {
            Start-Sleep -Milliseconds 200
            if ($proc.HasExited) {
                break
            }
            if (-not $watchEnabled) {
                continue
            }
            $nowSec = $stopwatch.Elapsed.TotalSeconds
            if (($nowSec - $lastPollSec) -ge $nextPollDelaySec) {
                $passStart = $stopwatch.Elapsed.TotalSeconds
                $ownedRes = Measure-DirectoryBytes -Paths $OwnedWatchPaths -BudgetMs 5000
                $ownedTimedOut = $ownedRes.TimedOut
                if (-not $ownedTimedOut) {
                    if ($ownedRes.Bytes -gt $prevOwnedBytes) {
                        $progressBytes += ($ownedRes.Bytes - $prevOwnedBytes)
                    }
                    $prevOwnedBytes = $ownedRes.Bytes
                }

                if ($WatchUvCache -and -not $script:UvWatchCacheDisabled -and $cachePaths.Count -gt 0) {
                    $cacheRes = Measure-DirectoryBytes -Paths $cachePaths -BudgetMs 5000
                    if ($cacheRes.TimedOut) {
                        $script:UvWatchCacheDisabled = $true
                    } else {
                        if ($cacheRes.Bytes -gt $prevCacheBytes) {
                            $progressBytes += ($cacheRes.Bytes - $prevCacheBytes)
                        }
                        $prevCacheBytes = $cacheRes.Bytes
                    }
                }

                $endSec = $stopwatch.Elapsed.TotalSeconds
                $passSec = $endSec - $passStart
                $lastPollSec = $endSec
                $nextPollDelaySec = [Math]::Max($pollIntervalSec, $passSec * 10.0)

                if ($progressBytes -gt $lastSeenProgressBytes) {
                    $lastSeenProgressBytes = $progressBytes
                    $lastProgressSec = $endSec
                }

                if ($StageLabel -and $progressBytes -gt $lastPrintedBytes -and
                    ($lastPrintedBytes -eq 0 -or ($endSec - $lastPrintSec) -ge $printIntervalSec)) {
                    Write-Info "${StageLabel}... $(Format-ProgressBytes -Bytes $progressBytes) written to disk"
                    try { [Console]::Out.Flush() } catch {}
                    $lastPrintedBytes = $progressBytes
                    $lastPrintSec = $endSec
                }

                if ($StallNoticeSeconds -gt 0 -and -not $ownedTimedOut -and -not $script:UvWatchCacheDisabled -and -not $StallNotified.Value -and
                    ($endSec - $lastProgressSec) -ge $StallNoticeSeconds) {
                    $StallNotified.Value = $true
                    Write-Warning "No progress for 3 minutes. The network may be slow or blocked. You can keep waiting, or press Ctrl+C and run the installer again."
                    Write-InstallNetworkAdvice
                    try { [Console]::Out.Flush() } catch {}
                }
            }
        }

        $proc.WaitForExit()
        $exitCode = $proc.ExitCode
        $stdout = ""
        $stderr = ""
        if ($CaptureOutput) {
            try { $stdout = $stdoutTask.GetAwaiter().GetResult() } catch {}
            try { $stderr = $stderrTask.GetAwaiter().GetResult() } catch {}
        } else {
            try { $null = $stdoutTask.Wait(2000) } catch {}
            try { $null = $stderrTask.Wait(2000) } catch {}
        }

        if ($exitCode -eq 0 -and $watchEnabled -and $StageLabel) {
            # Only check the small staging folder after exit; never re-walk uv's cache.
            $finalOwned = Measure-DirectoryBytes -Paths $OwnedWatchPaths -BudgetMs 2000
            if ($finalOwned.Bytes -gt $prevOwnedBytes) {
                $progressBytes += ($finalOwned.Bytes - $prevOwnedBytes)
            }
            if ($progressBytes -gt $lastPrintedBytes) {
                Write-Info "${StageLabel}... $(Format-ProgressBytes -Bytes $progressBytes) written to disk"
                try { [Console]::Out.Flush() } catch {}
            }
        }

        $capturedOutput = @()
        foreach ($streamOutput in @($stdout, $stderr)) {
            if ($streamOutput) {
                $trimmed = $streamOutput.Trim()
                if ($trimmed) { $capturedOutput += $trimmed }
            }
        }
        return @{
            Success = ($exitCode -eq 0)
            ExitCode = $exitCode
            Stdout = if ($stdout) { $stdout.Trim() } else { "" }
            Stderr = if ($stderr) { $stderr.Trim() } else { "" }
            Output = ($capturedOutput -join [System.Environment]::NewLine).Trim()
        }
    } finally {
        # Pure .NET only: cmdlets abort when PipelineStoppedException (Ctrl+C) runs finally.
        if ($null -ne $proc) {
            try {
                if (-not $proc.HasExited) {
                    if ($procId -gt 0) {
                        # Terminate the full descendant tree bottom-up while $procId
                        # is still alive so nested children cannot be orphaned.
                        try {
                            $sysDir = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::System)
                            $taskkillPath = if ($sysDir) {
                                [System.IO.Path]::Combine($sysDir, "taskkill.exe")
                            } else {
                                "C:\Windows\System32\taskkill.exe"
                            }
                            $tk = [System.Diagnostics.ProcessStartInfo]::new()
                            $tk.FileName = $taskkillPath
                            $tk.Arguments = "/T /F /PID $procId"
                            $tk.UseShellExecute = $false
                            $tk.CreateNoWindow = $true
                            $tk.RedirectStandardOutput = $true
                            $tk.RedirectStandardError = $true
                            $tkProc = [System.Diagnostics.Process]::Start($tk)
                            if ($null -ne $tkProc) {
                                $null = $tkProc.WaitForExit(5000)
                                $tkProc.Dispose()
                            }
                        } catch {}
                    }
                    try {
                        if (-not $proc.HasExited) {
                            $killMethod = $proc.GetType().GetMethod("Kill", [type[]]@([bool]))
                            if ($null -ne $killMethod) {
                                $null = $killMethod.Invoke($proc, [object[]]@($true))
                            } else {
                                $proc.Kill()
                            }
                        }
                    } catch {
                        try {
                            if (-not $proc.HasExited) {
                                $proc.Kill()
                            }
                        } catch {}
                    }
                    try { $null = $proc.WaitForExit(5000) } catch {}
                }
            } catch {}
            try { $proc.Dispose() } catch {}
        }
    }
}

function Invoke-UvToolInstallAttempt {
    param(
        [string[]]$Arguments,
        [string]$PythonInstallMirror,
        [int]$StallNoticeSeconds = 180,
        [ref]$StallNotified = ([ref]$false),
        [hashtable]$InterruptState = $null
    )

    $runtimeHome = Get-RuntimeHome
    $generationRoot = Join-Path (Join-Path $runtimeHome "runtime\install-generations") ([Guid]::NewGuid().ToString("N"))
    # 3.0.13 identifies uv-managed installs from the executable's /uv/tools/
    # path. Keep that released contract in every generation so the old binary
    # can hand the first upgrade to uv instead of falling through to pip.
    $generationTools = Join-Path $generationRoot "uv\tools"
    $generationBin = Join-Path $generationRoot "bin"
    $stableBin = Get-StableBinDirectory
    $stableLauncher = Join-Path $stableBin "vibe.exe"
    $candidate = Join-Path $generationBin "vibe.exe"
    New-Item -ItemType Directory -Force -Path $generationTools, $generationBin, $stableBin | Out-Null
    # Protect the source snapshot throughout staging outside the Python lock.
    # The collector ignores this marker only for its own candidate.
    $installerMarker = Join-Path $generationRoot ".avibe-installing"
    $installerMarkerTemporary = "$installerMarker.new"
    $previousToolDir = $env:UV_TOOL_DIR
    $previousToolBinDir = $env:UV_TOOL_BIN_DIR
    $previousDotNetDir = [System.Environment]::CurrentDirectory
    $activated = $false
    $activationStarted = $false
    $preLauncherExists = $false
    $preLauncherHash = $null
    try {
        try {
            Set-Content -LiteralPath $installerMarkerTemporary -Value $PID -Encoding UTF8
            [System.IO.File]::Move($installerMarkerTemporary, $installerMarker)
        } catch {
            Remove-Item -LiteralPath $generationRoot -Recurse -Force -ErrorAction SilentlyContinue
            throw
        }
        # The candidate's shared Python activation owner resolves this snapshot to
        # a generation. PowerShell must not duplicate junction/symlink identity.
        $launcherState = Get-LauncherState -Launcher $stableLauncher -RuntimeHome $runtimeHome
        $previousSourcePath = $launcherState.SourcePath
        $desktopTrampoline = Join-Path $stableBin "vibe.cmd"
        $trampolineHashAtDiscovery = Get-DesktopTrampolineHash $desktopTrampoline
        $wasDesktopTrampoline = $null -ne $trampolineHashAtDiscovery
        $env:UV_TOOL_DIR = $generationTools
        $env:UV_TOOL_BIN_DIR = $generationBin
        if ($PythonInstallMirror) {
            $env:UV_PYTHON_INSTALL_MIRROR = $PythonInstallMirror
        }
        # Windows on Arm runs Avibe on x64 Python under Windows' x64 emulation:
        # cryptography and claude-agent-sdk publish no win_arm64 wheels yet, so a
        # native arm64 interpreter cannot install it. Drop this once both do.
        # vibe upgrade carries the same rule (core/windows_arch.py).
        $pythonArguments = @("--python", ">=3.10")
        if (Test-WindowsOnArm) {
            $pythonArguments = @("--python", "cpython-3.12-windows-x86_64-none")
        }
        try {
            $result = Invoke-MonitoredNativeCommand `
                -FilePath "uv" `
                -Arguments (@("tool", "install") + $pythonArguments + $Arguments) `
                -StageLabel "Installing Avibe" `
                -OwnedWatchPaths @($generationRoot) `
                -WatchUvCache `
                -StallNoticeSeconds $StallNoticeSeconds `
                -StallNotified $StallNotified
        } finally {
            # Pure .NET restore so Ctrl+C cleanup never aborts mid-finally.
            if ($PythonInstallMirror) {
                [System.Environment]::SetEnvironmentVariable("UV_PYTHON_INSTALL_MIRROR", $null, [System.EnvironmentVariableTarget]::Process)
            }
        }
        if (-not $result.Success) {
            return $result
        }

        if (-not (Test-Path $candidate)) {
            return @{
                Success = $false
                ExitCode = 1
                Output = "uv completed but the candidate vibe launcher was not created"
            }
        }

        $previousPythonPath = $env:PYTHONPATH
        $previousPythonHome = $env:PYTHONHOME
        $previousAvibeHome = $env:AVIBE_HOME
        Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
        Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
        $env:AVIBE_HOME = $runtimeHome
        Push-Location $runtimeHome
        try {
            $protocol = Invoke-NativeCommand -FilePath $candidate -Arguments @("__activate-install", "--protocol-version")
            $activationOwner = if ((Get-InstallProtocolVersion $protocol) -ge 1) {
                $candidate
            } elseif ($launcherState.ActivationOwner) {
                $ownerProtocol = Invoke-NativeCommand `
                    -FilePath $launcherState.ActivationOwner `
                    -Arguments @("__activate-install", "--protocol-version")
                if ((Get-InstallProtocolVersion $ownerProtocol) -ge 1) {
                    $launcherState.ActivationOwner
                } else {
                    $null
                }
            } else {
                $null
            }
            # Recheck the expected Desktop trampoline (and absent vibe.exe) at
            # commit time so a concurrent replacement during uv staging is never
            # silently clobbered.
            $activation = $null
            if ($wasDesktopTrampoline) {
                $currentTrampolineHash = Get-DesktopTrampolineHash $desktopTrampoline
                if ($currentTrampolineHash -cne $trampolineHashAtDiscovery) {
                    $activation = @{
                        Success = $false
                        ExitCode = 1
                        Output = "Refusing to replace a changed vibe.cmd trampoline in $stableBin"
                    }
                    $activationOwner = $null
                } elseif (-not $launcherState.Exists -and (Test-Path -LiteralPath $stableLauncher)) {
                    $activation = @{
                        Success = $false
                        ExitCode = 1
                        Output = "Refusing to replace an unexpected vibe.exe that appeared in $stableBin during staging"
                    }
                    $activationOwner = $null
                }
            }
            $preLauncherExists = [System.IO.File]::Exists($stableLauncher)
            if ($preLauncherExists) {
                try {
                    $sha = [System.Security.Cryptography.SHA256]::Create()
                    try {
                        $preLauncherHash = [System.BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($stableLauncher)))
                    } finally {
                        $sha.Dispose()
                    }
                } catch {}
            }
            if ($activationOwner) {
                Write-Info "Finishing the installation..."
                $activationArguments = @(
                    "__activate-install",
                    "--launcher", $stableLauncher,
                    "--candidate", $candidate
                )
                if ($previousSourcePath) {
                    $activationArguments += @("--source-generation", $previousSourcePath)
                }
                $activationStarted = $true
                $activation = Invoke-MonitoredNativeCommand `
                    -FilePath $activationOwner `
                    -Arguments $activationArguments `
                    -WorkingDirectory $runtimeHome `
                    -StallNoticeSeconds 0 `
                    -CaptureOutput
            } elseif ($wasDesktopTrampoline -and $activation -and -not $activation.Success) {
                # Preserve the refusal recorded by the commit-time trampoline recheck above.
            } elseif ($launcherState.Exists) {
                $activation = @{
                    Success = $false
                    ExitCode = 1
                    Output = "legacy candidate cannot safely replace an existing Avibe installation"
                }
            } else {
                # A legacy wheel may bootstrap a fresh machine. Existing
                # installs must route through a protocol-aware current owner.
                Write-Info "Finishing the installation..."
                $activationStarted = $true
                $activation = Activate-LegacyInstallCandidate `
                    -Candidate $candidate `
                    -StableLauncher $stableLauncher `
                    -StableBin $stableBin `
                    -GenerationRoot $generationRoot
            }
        } finally {
            # Restore env vars via pure .NET first so Ctrl+C cannot skip them.
            [System.Environment]::SetEnvironmentVariable("PYTHONPATH", $previousPythonPath, [System.EnvironmentVariableTarget]::Process)
            [System.Environment]::SetEnvironmentVariable("PYTHONHOME", $previousPythonHome, [System.EnvironmentVariableTarget]::Process)
            [System.Environment]::SetEnvironmentVariable("AVIBE_HOME", $previousAvibeHome, [System.EnvironmentVariableTarget]::Process)
            try { [System.Environment]::CurrentDirectory = $previousDotNetDir } catch {}
            try { Pop-Location } catch {}
        }
        if (-not $activation.Success) {
            return @{
                Success = $false
                ExitCode = $activation.ExitCode
                Output = if ($activation.Output) { $activation.Output } else { "candidate Avibe environment could not be activated" }
            }
        }
        $activated = $true
        if ($wasDesktopTrampoline) {
            $postCommitHash = Get-DesktopTrampolineHash $desktopTrampoline
            if ($postCommitHash -ceq $trampolineHashAtDiscovery) {
                try {
                    Remove-Item -LiteralPath $desktopTrampoline -Force -ErrorAction Stop
                } catch {
                    Write-Warning "Activated $stableLauncher, but could not remove Avibe Desktop trampoline $desktopTrampoline."
                }
            }
        }
        if ($activation.Output) {
            # Retention may defer safely while activation succeeds. Do not hide
            # its ownership/visibility diagnostics in captured native output.
            Write-Host $activation.Output
        }
        return $result
    } finally {
        # Pure .NET cleanup: runs reliably even when Ctrl+C (PipelineStoppedException)
        # aborts PowerShell cmdlets during finally unwinding.
        [System.Environment]::SetEnvironmentVariable("UV_TOOL_DIR", $previousToolDir, [System.EnvironmentVariableTarget]::Process)
        [System.Environment]::SetEnvironmentVariable("UV_TOOL_BIN_DIR", $previousToolBinDir, [System.EnvironmentVariableTarget]::Process)
        try { [System.Environment]::CurrentDirectory = $previousDotNetDir } catch {}
        if ($activated) {
            if ($null -ne $InterruptState) { $InterruptState.Committed = $true }
            try {
                if ([System.IO.File]::Exists($installerMarker)) {
                    [System.IO.File]::Delete($installerMarker)
                }
            } catch {}
        } elseif ([System.IO.Directory]::Exists($generationRoot)) {
            $committedByLauncher = $false
            $committedUnknown = $false
            if ($activationStarted -and [System.IO.File]::Exists($stableLauncher) -and [System.IO.File]::Exists($candidate)) {
                try {
                    $fi = [System.IO.FileInfo]::new($stableLauncher)
                    if ($fi.PSObject.Properties["LinkTarget"] -and $fi.LinkTarget) {
                        $resolvedLink = if ([System.IO.Path]::IsPathRooted($fi.LinkTarget)) {
                            [System.IO.Path]::GetFullPath($fi.LinkTarget)
                        } else {
                            [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($fi.DirectoryName, $fi.LinkTarget))
                        }
                        if ($resolvedLink.Equals([System.IO.Path]::GetFullPath($candidate), [System.StringComparison]::OrdinalIgnoreCase)) {
                            $committedByLauncher = $true
                        }
                    }
                } catch {}
                if (-not $committedByLauncher) {
                    try {
                        $sha = [System.Security.Cryptography.SHA256]::Create()
                        try {
                            $curHash = [System.BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($stableLauncher)))
                            $candHash = [System.BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($candidate)))
                            if ($curHash -ceq $candHash -and (-not $preLauncherExists -or $curHash -cne $preLauncherHash)) {
                                $committedByLauncher = $true
                            }
                        } finally {
                            $sha.Dispose()
                        }
                    } catch {
                        # Fail closed: if the launcher or candidate cannot be read
                        # (AV lock / sharing violation), keep the generation intact
                        # and report that the installer could not confirm the state.
                        $committedUnknown = $true
                    }
                }
            }
            if ($null -ne $InterruptState) {
                if ($committedByLauncher) {
                    $InterruptState.Committed = $true
                } elseif ($committedUnknown) {
                    $InterruptState.CommittedUnknown = $true
                }
            }
            if (-not $committedByLauncher -and -not $committedUnknown) {
                for ($attempt = 0; $attempt -lt 20; $attempt++) {
                    if (-not [System.IO.Directory]::Exists($generationRoot)) {
                        break
                    }
                    try {
                        [System.IO.Directory]::Delete($generationRoot, $true)
                        break
                    } catch {
                        try {
                            $stack = [System.Collections.Generic.Stack[System.IO.DirectoryInfo]]::new()
                            $stack.Push([System.IO.DirectoryInfo]::new($generationRoot))
                            while ($stack.Count -gt 0) {
                                $d = $stack.Pop()
                                try {
                                    foreach ($f in $d.GetFiles()) {
                                        try { $f.Attributes = [System.IO.FileAttributes]::Normal } catch {}
                                    }
                                    foreach ($sd in $d.GetDirectories()) {
                                        try {
                                            if (($sd.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) {
                                                $stack.Push($sd)
                                            }
                                        } catch {}
                                    }
                                } catch {}
                            }
                        } catch {}
                        [System.Threading.Thread]::Sleep(150)
                    }
                }
            }
        }
    }
}

function Write-InstallNetworkAdvice {
    Write-Warning "Check network access to the release and locked dependencies. No alternate package source was selected automatically."
    Write-Host 'If needed, set one of these in this PowerShell session before rerunning the installer:'
    Write-Host '  $env:HTTPS_PROXY="http://127.0.0.1:7890"'
    Write-Host '  $env:UV_DEFAULT_INDEX="https://your-trusted-index.example/simple"'
    Write-Host 'Replace these examples with your actual proxy or trusted package-index address. The proxy must already be running.'
    Write-Host 'These settings apply only to this session; the installer does not write global package-manager configuration.'
}

function Prepare-ReleaseCandidate {
    param(
        [string]$PackageSpec,
        [string]$Destination,
        [string]$PythonInstallMirror,
        [int]$StallNoticeSeconds = 180,
        [ref]$StallNotified = ([ref]$false)
    )

    # Generated from the same stdlib-only resolver used by install.sh and upgrade.
    $helper = @'
# BEGIN GENERATED RELEASE DEPENDENCIES
"""Resolve the *target* wheel and its release constraints before installation.

Stdlib-only: install.sh embeds this module so bootstrap needs no installed Avibe.
No package code is imported, and no archive members are extracted to disk.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CONSTRAINT_MEMBER = "vibe/dependency_constraints.txt"
PYPI_METADATA = "https://pypi.org/pypi/avibe-os/{version}json"
RELEASE_INDEX = "https://dl.avibe.bot/index/releases.json"
MAX_WHEEL_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 8 * 1024 * 1024
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_PROGRESS_STATE = threading.local()


def _get(url: str, limit: int) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Release downloads require HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "Avibe-release-installer"})
    progress_dir = getattr(_PROGRESS_STATE, "directory", None)
    part = (progress_dir / ".release-download.part") if progress_dir is not None else None
    buf = bytearray()
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            if urllib.parse.urlsplit(response.url).scheme != "https":
                raise ValueError("Release download redirected away from HTTPS")
            part_file = part.open("wb") if part is not None else None
            try:
                while True:
                    chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > limit:
                        raise ValueError("Release download exceeds size limit")
                    if part_file is not None:
                        part_file.write(chunk)
                        part_file.flush()
            finally:
                if part_file is not None:
                    part_file.close()
    finally:
        if part is not None:
            try:
                part.unlink()
            except OSError:
                pass
    return bytes(buf)


# Keep the bootstrap's stdlib-only grammar aligned with
# scripts/release_package_version.py (contract-tested below).
_VERSION_PATTERN = re.compile(
    r"^(?P<release>[0-9]+\.[0-9]+\.[0-9]+)"
    r"(?:[.-]?(?P<phase>a|b|rc|dev)(?P<phase_number>[0-9]+))?"
    r"(?:\.post(?P<post_number>[0-9]+))?$"
)


def _public_version(value: str) -> tuple[str, tuple[int, ...], bool] | None:
    match = _VERSION_PATTERN.fullmatch(value)
    if not match or (match["phase"] == "dev" and match["post_number"] is not None):
        return None
    release = tuple(map(int, match["release"].split(".")))
    phase, number = match["phase"], int(match["phase_number"] or 0)
    post = int(match["post_number"]) if match["post_number"] is not None else -1
    canonical = ".".join(map(str, release))
    if phase:
        canonical += ("." if phase == "dev" else "") + phase + str(number)
    if post >= 0:
        canonical += f".post{post}"
    # Development < alpha < beta < RC < final; post releases follow their base.
    key = (*release, {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4}[phase], number, post)
    return canonical, key, phase is None


def _official_wheel(version: str | None) -> tuple[str, str]:
    """PyPI first; the first-party release mirror is an independent route."""
    try:
        metadata = json.loads(_get(PYPI_METADATA.format(version=f"{version}/" if version else ""), MAX_METADATA_BYTES))
        wheels = [f for f in metadata["urls"] if f["filename"].endswith("-py3-none-any.whl") and not f.get("yanked")]
        if len(wheels) != 1:
            raise ValueError("Expected one non-yanked universal Avibe wheel")
        return wheels[0]["url"], wheels[0]["digests"]["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return _mirror_wheel(version)


def _mirror_wheel(version: str | None) -> tuple[str, str]:
    metadata = json.loads(_get(RELEASE_INDEX, MAX_METADATA_BYTES))
    if metadata.get("schema_version") != 1 or metadata.get("repository") != "avibe-bot/avibe":
        raise ValueError("Unexpected release mirror index")
    candidates = []
    for release in metadata.get("releases", []):
        tag = release.get("tag", "")
        if not isinstance(tag, str) or not tag.startswith(("v", "gh-v")):
            continue
        parsed = _public_version(tag.removeprefix("gh-v").removeprefix("v"))
        if parsed is None:
            continue
        selected, key, stable = parsed
        if tag.startswith("v") and tag != f"v{selected}":
            continue
        requested = _public_version(version) if version is not None else None
        if version is not None and (requested is None or selected != requested[0]):
            continue
        if version is None and (not stable or not tag.startswith("v") or release.get("prerelease")):
            continue
        for asset in release.get("assets", []):
            if asset.get("name") == f"avibe_os-{selected}-py3-none-any.whl":
                # The index supplies digests, never an arbitrary download host.
                url = "https://dl.avibe.bot/releases/" + urllib.parse.quote(tag, safe="") + "/" + asset["name"]
                candidates.append((key or (), url, asset["sha256"]))
    if not candidates:
        raise ValueError("No matching official Avibe release wheel")
    _, url, digest = max(candidates)
    return url, digest


def prepare_release(spec: str, destination: Path) -> tuple[str, Path | None]:
    """Return a local wheel and its constraints, with explicit legacy compatibility.

    Only old published versions (<=3.2.5) may omit constraints. Source/editable
    installs are developer-owned and retain their existing package-manager path.
    """
    destination.mkdir(parents=True, exist_ok=True)
    previous_progress_dir = getattr(_PROGRESS_STATE, "directory", None)
    _PROGRESS_STATE.directory = destination
    try:
        return _prepare_release_in_dir(spec, destination)
    finally:
        _PROGRESS_STATE.directory = previous_progress_dir


def _prepare_release_in_dir(spec: str, destination: Path) -> tuple[str, Path | None]:
    direct = re.fullmatch(r"avibe[-_]os\s*@\s*(https://\S+)", spec)
    if direct:
        spec = direct[1]
    match = re.fullmatch(r"avibe[-_]os(?:==([0-9][A-Za-z0-9.+-]*))?", spec)
    parsed = urllib.parse.urlsplit(spec)
    local = Path(spec).expanduser()
    if match:
        url, digest = _official_wheel(match[1])
    elif parsed.scheme == "https" and parsed.path.endswith(".whl"):
        url = urllib.parse.urlunsplit(parsed._replace(fragment=""))
        digest = urllib.parse.parse_qs(parsed.fragment).get("sha256", [None])[0]
    elif local.is_file() and local.suffix == ".whl":
        url, digest = "", None
    else:
        # No default fallback ever enters this path. Explicit development sources
        # remain supported, and cannot be mislabeled a locked release install.
        return spec, None

    if url:
        try:
            data = _get(url, MAX_WHEEL_BYTES)
        except OSError:
            if not match or urllib.parse.urlsplit(url).hostname == "dl.avibe.bot":
                raise
            # Metadata can be reachable while the artifact CDN is not. Retry
            # only the same release, never resolve a different latest version.
            selected = Path(urllib.parse.urlsplit(url).path).name.removeprefix("avibe_os-").removesuffix("-py3-none-any.whl")
            url, digest = _mirror_wheel(selected)
            data = _get(url, MAX_WHEEL_BYTES)
        if (match or digest is not None) and (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or hashlib.sha256(data).hexdigest() != digest
        ):
            raise ValueError("Avibe wheel SHA-256 mismatch")
        name = Path(urllib.parse.urlsplit(url).path).name
        if not re.fullmatch(r"avibe_os-[A-Za-z0-9_.+!-]+-py3-none-any\.whl", name):
            raise ValueError("Expected a universal avibe-os wheel")
        wheel = destination / name
        wheel.write_bytes(data)
    else:
        wheel = local.resolve()

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata_names = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1 or archive.getinfo(metadata_names[0]).file_size > MAX_METADATA_BYTES:
            raise ValueError("Invalid Avibe wheel metadata")
        from email.parser import BytesParser
        metadata = BytesParser().parsebytes(archive.read(metadata_names[0]))
        if metadata.get("Name", "").lower().replace("_", "-") != "avibe-os":
            raise ValueError("Expected an avibe-os wheel")
        version = metadata.get("Version", "")
        if match and match[1]:
            requested = _public_version(match[1])
            if version != (requested[0] if requested else match[1]):
                raise ValueError("Avibe wheel version does not match the requested release")
        if CONSTRAINT_MEMBER not in names:
            legacy = _public_version(version)
            if legacy is not None and legacy[1] <= _public_version("3.2.5")[1]:
                return str(wheel), None
            raise ValueError("Avibe release wheel is missing dependency constraints")
        info = archive.getinfo(CONSTRAINT_MEMBER)
        if info.file_size > MAX_METADATA_BYTES or names.count(CONSTRAINT_MEMBER) != 1:
            raise ValueError("Invalid release constraints")
        content = archive.read(info).decode("utf-8")
        # Refuse pip options, URLs and includes in this installer-owned file.
        requirements = content.replace("\\\n", "").splitlines()
        count = 0
        for line in requirements:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not re.match(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9_.+!-]+(?:\s|;|$)", line):
                raise ValueError("Release constraints must contain exact registry pins")
            if re.search(r"--(?!hash=sha256:[0-9a-f]{64}(?:\s|$))", line):
                raise ValueError("Unexpected option in release constraints")
            count += 1
        if not count:
            raise ValueError("Empty release dependency constraints")
    constraints = destination / "dependency_constraints.txt"
    constraints.write_text(content, encoding="utf-8")
    return str(wheel), constraints


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("spec")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    spec, constraints = prepare_release(args.spec, args.destination)
    (args.destination / "package-spec").write_text(spec, encoding="utf-8")
    (args.destination / "constraints-path").write_text(str(constraints) if constraints else "", encoding="utf-8")


if __name__ == "__main__":
    main()
# END GENERATED RELEASE DEPENDENCIES
'@
    $helperPath = Join-Path $Destination "release_dependencies.py"
    [System.IO.File]::WriteAllText($helperPath, $helper, (New-Object System.Text.UTF8Encoding($false)))
    $python = if (Test-WindowsOnArm) { "cpython-3.12-windows-x86_64-none" } else { ">=3.10" }
    # Resolve local wheel inputs while still in the caller's directory.
    if ($PackageSpec -like '*.whl' -and $PackageSpec -notmatch '://' -and
        (Test-Path -LiteralPath $PackageSpec -PathType Leaf)) {
        $PackageSpec = (Resolve-Path -LiteralPath $PackageSpec).ProviderPath
    }
    # Keep user-level mirror settings, but stop uv's project config search here.
    [System.IO.File]::WriteAllText((Join-Path $Destination "uv.toml"), "")
    $previousDotNetDir = [System.Environment]::CurrentDirectory
    Push-Location -LiteralPath $Destination -ErrorAction Stop
    try {
        if ($PythonInstallMirror) { $env:UV_PYTHON_INSTALL_MIRROR = $PythonInstallMirror }
        return Invoke-MonitoredNativeCommand `
            -FilePath "uv" `
            -Arguments @(
                "run", "--no-project", "--isolated", "--python", $python,
                "python", "-I", $helperPath, $PackageSpec, $Destination
            ) `
            -WorkingDirectory $Destination `
            -StageLabel "Preparing release" `
            -OwnedWatchPaths @($Destination) `
            -WatchUvCache `
            -StallNoticeSeconds $StallNoticeSeconds `
            -StallNotified $StallNotified
    } finally {
        # Pure .NET restore first so Ctrl+C never leaves CWD or mirror env pinned.
        if ($PythonInstallMirror) {
            [System.Environment]::SetEnvironmentVariable("UV_PYTHON_INSTALL_MIRROR", $null, [System.EnvironmentVariableTarget]::Process)
        }
        try { [System.Environment]::CurrentDirectory = $previousDotNetDir } catch {}
        try { Pop-Location } catch {}
    }
}

function Install-Vibe {
    param([int]$StallNoticeSeconds = 180)

    $script:UvWatchCacheResolved = $false
    $script:UvWatchCachePaths = @()
    $script:UvWatchCacheDisabled = $false
    $stallNotified = $false

    Write-Info "Installing avibe-os (Python will be downloaded automatically if needed)..."

    $pythonInstallMirror = Get-UvPythonInstallMirror
    if ($pythonInstallMirror) {
        Write-Info "This uv downloads Python from GitHub; using Astral's CDN for any Python download instead"
    }

    Write-Info "Downloading and installing Avibe. This can take a few minutes. The download is smaller than the disk space used."

    $failure = Install-VibeFromSources -PythonInstallMirror $pythonInstallMirror -StallNoticeSeconds $StallNoticeSeconds -StallNotified ([ref]$stallNotified)
    if (-not $failure) {
        return
    }
    # Preserve the older uv Python-CDN retry without changing the package source.
    if ($pythonInstallMirror) {
        Write-Info "Retrying without Astral's CDN for the Python download..."
        $failure = Install-VibeFromSources -StallNoticeSeconds $StallNoticeSeconds -StallNotified ([ref]$stallNotified)
        if (-not $failure) {
            return
        }
    }

    Write-InstallNetworkAdvice
    Write-Error $failure
}

# Prepare one explicitly selected source before touching the active generation.
# Returns $null on success, otherwise a credential-free failure message.
function Install-VibeFromSources {
    param(
        [string]$PythonInstallMirror,
        [int]$StallNoticeSeconds = 180,
        [ref]$StallNotified = ([ref]$false)
    )

    $customPackageSpec = $env:AVIBE_INSTALL_PACKAGE_SPEC
    if (-not $customPackageSpec) {
        $customPackageSpec = $env:VIBE_INSTALL_PACKAGE_SPEC
    }

    $packageSpec = if ($customPackageSpec) { $customPackageSpec } else { $PACKAGE_NAME }
    $scratch = Join-Path ([System.IO.Path]::GetTempPath()) ("avibe-release-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $scratch | Out-Null
    $stableLauncherPath = Join-Path (Get-StableBinDirectory) "vibe.exe"
    $interruptState = @{
        HadExisting = [System.IO.File]::Exists($stableLauncherPath)
        Committed = $false
        CommittedUnknown = $false
    }
    $completed = $false
    try {
        Write-Info "Preparing the selected Avibe release and its dependency constraints..."
        $prepared = Prepare-ReleaseCandidate `
            -PackageSpec $packageSpec `
            -Destination $scratch `
            -PythonInstallMirror $PythonInstallMirror `
            -StallNoticeSeconds $StallNoticeSeconds `
            -StallNotified $StallNotified
        if (-not $prepared.Success) {
            # Download diagnostics may contain a user's proxy/index credentials.
            # Do not echo captured native output or the configured package spec.
            $completed = $true
            return "Could not prepare the selected Avibe release (exit code $($prepared.ExitCode)). The current installation was not changed."
        }
        $resolvedSpec = [System.IO.File]::ReadAllText((Join-Path $scratch "package-spec")).Trim()
        $constraints = [System.IO.File]::ReadAllText((Join-Path $scratch "constraints-path")).Trim()
        if (-not $resolvedSpec) {
            $completed = $true
            return "The release resolver returned no package. The current installation was not changed."
        }
        $arguments = @($resolvedSpec, "--force", "--refresh")
        if ($constraints) {
            $arguments += @("--constraints", $constraints)
        }
        $result = Invoke-UvToolInstallAttempt `
            -Arguments $arguments `
            -PythonInstallMirror $PythonInstallMirror `
            -StallNoticeSeconds $StallNoticeSeconds `
            -StallNotified $StallNotified `
            -InterruptState $interruptState
        if ($result.Success) {
            if ($customPackageSpec) {
                Write-Success "avibe-os installed successfully (from custom package spec)"
            } else {
                Write-Success "avibe-os installed successfully"
            }
            $completed = $true
            return $null
        }
        $completed = $true
        return "Failed to install or activate the selected Avibe release (exit code $($result.ExitCode)). The previous installation was retained."
    } catch {
        # Ordinary exceptions enter catch; Ctrl+C (PipelineStoppedException)
        # bypasses catch and jumps straight to finally with $completed = $false.
        $completed = $true
        throw
    } finally {
        # Pure .NET delete so Ctrl+C (PipelineStoppedException) always removes scratch.
        try {
            $tempRoot = [System.IO.Path]::GetTempPath()
            $curDir = [System.Environment]::CurrentDirectory
            if ($curDir.StartsWith($scratch, [System.StringComparison]::OrdinalIgnoreCase)) {
                [System.Environment]::CurrentDirectory = $tempRoot
            }
        } catch {}
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            if (-not [System.IO.Directory]::Exists($scratch)) {
                break
            }
            try {
                [System.IO.Directory]::Delete($scratch, $true)
                break
            } catch {
                [System.Threading.Thread]::Sleep(150)
            }
        }
        # ConsoleHost.Main returns 0 on PipelineStoppedException, overwriting
        # Environment.ExitCode. Exit 130 after all cleanup only when launched with
        # -File; interactive prompt and script-block / iex runs keep their session open.
        if (-not $completed) {
            $stoppedMsg = if ($interruptState.Committed) {
                "[INFO] Stopped. The new version is already installed."
            } elseif ($interruptState.CommittedUnknown) {
                "[INFO] Avibe couldn't check whether the new version is installed. Run the installer again to be sure."
            } elseif ($interruptState.HadExisting) {
                "[INFO] Stopped. Your installed version is unchanged."
            } else {
                "[INFO] Stopped. Nothing was installed."
            }
            try {
                [System.Console]::WriteLine($stoppedMsg)
                [System.Console]::Out.Flush()
            } catch {}
            $global:LASTEXITCODE = 130
            if ($script:IsFileInvocation) {
                [System.Environment]::Exit(130)
            }
        }
    }
}

function Test-Installation {
    Write-Info "Verifying installation..."

    $stableBin = Get-StableBinDirectory
    $stableLauncher = Join-Path $stableBin "vibe.exe"
    $persistedPath = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$stableBin;$persistedPath"

    if (Test-Path -LiteralPath $stableLauncher) {
        Write-Success "vibe command is available"
        Write-Host ""
        & $stableLauncher --help
        return $true
    }

    Write-Error "Installation verification failed. vibe command not found."
}

function Prepare-ShowRuntime {
    if ($env:VIBE_INSTALL_SKIP_SHOW_RUNTIME -eq "1") {
        Write-Warning "Skipping Show Runtime preparation because VIBE_INSTALL_SKIP_SHOW_RUNTIME=1"
        return
    }

    $stableLauncher = Join-Path (Get-StableBinDirectory) "vibe.exe"
    if (-not (Test-Path -LiteralPath $stableLauncher)) {
        Write-Warning "Show Runtime was not prepared because the vibe command is not available yet"
        return
    }

    Write-Info "Preparing Show Runtime for this platform..."
    $result = Invoke-NativeCommand -FilePath $stableLauncher -Arguments @("runtime", "prepare", "--strict")
    if ($result.Success) {
        Write-Success "Show Runtime is ready"
        return
    }

    Write-Warning "Show Runtime preparation failed; Avibe installation is still complete"
    if ($result.Output) {
        Write-Warning $result.Output
    }
    Write-Warning "Run 'vibe runtime prepare' after fixing Node.js or network access"
}

function Write-NextSteps {
    Write-Host ""
    Write-Host "Installation complete!" -ForegroundColor Green
    Write-Host ""
    Write-Host "Next steps:" -ForegroundColor Blue
    Write-Host "  1. Run 'vibe' to start the setup wizard"
    Write-Host "  2. Configure your Slack app tokens in the web UI"
    Write-Host "  3. Enable channels and start chatting with AI agents"
    Write-Host ""
    Write-Host "Quick commands:" -ForegroundColor Blue
    Write-Host "  vibe          - Start Avibe (service + web UI)"
    Write-Host "  vibe status   - Check service status"
    Write-Host "  vibe stop     - Stop all services"
    Write-Host "  vibe doctor   - Run diagnostics"
    Write-Host ""
    Write-Host "Uninstall:" -ForegroundColor Blue
    Write-Host "  $(Get-UninstallCommand)"
    Write-Host "  Add -Purge to also delete your data in $(Get-RuntimeHome). This cannot be undone."
    Write-Host ""
    Write-Host "Documentation:" -ForegroundColor Blue
    Write-Host "  https://github.com/$REPO#readme"
    Write-Host ""
}

# The one-line uninstall command for this runtime home, with any options
# appended. AVIBE_HOME is repeated when it chose the home.
function Get-UninstallCommand {
    param([string[]]$Options)

    $command = "& ([scriptblock]::Create((irm $PUBLIC_INSTALL_SCRIPT_URL))) -Uninstall"
    if ($Options) {
        $command += " " + ($Options -join " ")
    }
    if ($env:AVIBE_HOME) {
        $command = "`$env:AVIBE_HOME = '$((Get-RuntimeHome).Replace("'", "''"))'; $command"
    }
    return $command
}

# The installer owns uninstall. It runs outside Avibe, so nothing it deletes is
# in use by itself, and it cannot rely on the installed Python, which may come
# from any earlier release or be broken. It therefore carries its own copy of
# the launcher rule in vibe.upgrade.managed_stable_launchers; tests pin the
# copies to the same cases.

function Test-FullyQualifiedPath {
    param([string]$Path)
    return $Path -match '^[A-Za-z]:[\\/]' -or $Path -match '^[\\/]{2}[^\\/]'
}

# The directory entry itself, even for a link whose target is gone.
function Get-DirectoryEntry {
    param([string]$Path)

    $parent = Split-Path -Parent $Path
    $leaf = Split-Path -Leaf $Path
    if (-not $parent -or -not (Test-Path -LiteralPath $parent -PathType Container)) {
        return $null
    }
    return Get-ChildItem -LiteralPath $parent -Force -Filter $leaf -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -eq $leaf } |
        Select-Object -First 1
}

# Follow a path's chain of symbolic links and junctions at the leaf, as far as
# it goes, to the entry it finally names.
function Resolve-LinkChain {
    param([string]$Path)

    for ($depth = 0; $depth -lt 20; $depth++) {
        $entry = Get-DirectoryEntry $Path
        if (-not $entry -or $entry.LinkType -notin @("SymbolicLink", "Junction")) {
            break
        }
        $target = @($entry.Target)[0]
        if (-not $target) {
            break
        }
        $target = $target -replace '^\\(\\\?|\?\?)\\', ''
        if (-not [System.IO.Path]::IsPathRooted($target)) {
            $target = Join-Path (Split-Path -Parent $Path) $target
        }
        $Path = [System.IO.Path]::GetFullPath($target)
    }
    return $Path
}

function Test-PathInGenerationRoot {
    param([string]$Path, [string]$Root)

    $prefix = [System.IO.Path]::GetFullPath($Root).TrimEnd("\", "/") + "\"
    return [System.IO.Path]::GetFullPath($Path).StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
}

# A file's SHA-256, or $null when it cannot be read. .NET computes it, so no
# module has to load in a session whose module path came from another shell.
function Get-ContentHash {
    param([string]$Path)

    try {
        $sha256 = [System.Security.Cryptography.SHA256]::Create()
        try {
            return [System.BitConverter]::ToString($sha256.ComputeHash([System.IO.File]::ReadAllBytes($Path)))
        } finally {
            $sha256.Dispose()
        }
    } catch {
        return $null
    }
}

# Whether deleting install-generations would break this launcher: it resolves
# into the root, or it is a hard link or copy of a generation's launcher.
# vibe.upgrade._launcher_generation recognizes the same shapes, but it moves a
# launcher only into a recognized installation, and a copy only with its
# marker. A launcher missing either would still break, so it goes too.
function Test-LauncherUsesInstallGenerations {
    param([string]$Launcher, [string]$Root)

    if (Test-PathInGenerationRoot (Resolve-LinkChain $Launcher) $Root) {
        return $true
    }
    if (-not (Test-Path -LiteralPath $Launcher -PathType Leaf)) {
        return $false
    }
    $hash = Get-ContentHash $Launcher
    if (-not $hash) {
        return $false
    }
    foreach ($generation in @(Get-ChildItem -LiteralPath $Root -Directory -Force -ErrorAction SilentlyContinue)) {
        $exported = Join-Path $generation.FullName "bin\vibe.exe"
        if ((Test-Path -LiteralPath $exported -PathType Leaf) -and (Get-ContentHash $exported) -eq $hash) {
            return $true
        }
    }
    return $false
}

# Each distinct directory launcher discovery searches: PATH, uv's configured
# tool bin, then the installer's fixed locations.
function Get-LauncherSearchDirectories {
    $seen = @{}
    foreach ($directory in @($env:Path -split ";") + @($env:UV_TOOL_BIN_DIR) + $INSTALLER_LAUNCHER_DIRS) {
        if (-not $directory) {
            continue
        }
        if ($directory -eq "~" -or $directory.StartsWith("~\") -or $directory.StartsWith("~/")) {
            $directory = Resolve-InstallPath $directory
        }
        if (-not (Test-FullyQualifiedPath $directory)) {
            continue
        }
        $directory = [System.IO.Path]::GetFullPath($directory).TrimEnd("\", "/")
        $key = $directory.ToLowerInvariant()
        if ($seen.ContainsKey($key)) {
            continue
        }
        $seen[$key] = $true
        $directory
    }
}

# Each launcher this home's uninstall removes. Like the Python owner, it never
# counts one inside a uv tool environment or the generation root.
function Get-ManagedLaunchers {
    param([string]$Root)

    foreach ($directory in Get-LauncherSearchDirectories) {
        $launcher = Join-Path $directory "vibe.exe"
        if ($launcher.Replace("\", "/").ToLowerInvariant().Contains("/uv/tools/") -or
            (Test-PathInGenerationRoot $launcher $Root) -or -not (Get-DirectoryEntry $launcher)) {
            continue
        }
        if (Test-LauncherUsesInstallGenerations $launcher $Root) {
            $launcher
        }
    }
}

# Each launcher marker the uninstall leaves without a purpose: one beside a
# launcher it removes, or one naming a generation in the root it deletes.
function Get-StaleLauncherMarkers {
    param([string]$Root, [string[]]$Launchers)

    foreach ($directory in Get-LauncherSearchDirectories) {
        $marker = Join-Path $directory ".vibe.exe.avibe-generation"
        if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) {
            continue
        }
        $marked = "$(Get-Content -LiteralPath $marker -Raw -ErrorAction SilentlyContinue)".Trim([char]0xFEFF, " ", "`r", "`n", "`t")
        if (($Launchers -contains (Join-Path $directory "vibe.exe")) -or
            ((Test-FullyQualifiedPath $marked) -and (Test-PathInGenerationRoot $marked $Root))) {
            $marker
        }
    }
}

function Get-UvCommand {
    $command = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) {
        return $command.Source
    }
    $fallback = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (Test-Path -LiteralPath $fallback -PathType Leaf) {
        return $fallback
    }
    return $null
}

function Get-UvToolDirectory {
    param([string]$Uv)

    if ($Uv) {
        $result = Invoke-NativeCommand -FilePath $Uv -Arguments @("tool", "dir")
        if ($result.Success -and $result.Stdout) {
            return $result.Stdout
        }
    }
    if ($env:UV_TOOL_DIR) {
        return $env:UV_TOOL_DIR
    }
    return Join-Path $env:APPDATA "uv\tools"
}

# Whether uv's own uninstall of a tool removes only that tool's launchers. uv
# deletes every launcher path its receipt records, even one that another tool,
# such as a different vibe, has replaced since.
function Test-UvToolOwnsItsLaunchers {
    param([string]$Environment)

    $receipt = Join-Path $Environment "uv-receipt.toml"
    if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) {
        return $true
    }
    $pattern = 'install-path\s*=\s*(?:"((?:[^"\\]|\\.)*)"|''([^'']*)'')'
    foreach ($match in [regex]::Matches((Get-Content -LiteralPath $receipt -Raw), $pattern)) {
        $path = if ($match.Groups[1].Success) { [regex]::Unescape($match.Groups[1].Value) } else { $match.Groups[2].Value }
        if (-not (Get-DirectoryEntry $path)) {
            continue
        }
        if (Test-PathInGenerationRoot (Resolve-LinkChain $path) $Environment) {
            continue
        }
        $own = Join-Path $Environment ("Scripts\" + (Split-Path -Leaf $path))
        $hash = Get-ContentHash $path
        if ($hash -and (Test-Path -LiteralPath $own -PathType Leaf) -and $hash -eq (Get-ContentHash $own)) {
            continue
        }
        return $false
    }
    return $true
}

# Each live process that removal must wait for, as "pid command": one that runs
# from, or names on its command line, a path about to be deleted. The
# uninstaller's own process tree never counts.
function Get-BlockingProcesses {
    param([string[]]$Paths)

    $needles = New-Object System.Collections.Generic.List[string]
    foreach ($path in $Paths) {
        if (-not $path) {
            continue
        }
        foreach ($form in @([System.IO.Path]::GetFullPath($path).TrimEnd("\", "/"), (Resolve-LinkChain $path).TrimEnd("\", "/"))) {
            if (-not $needles.Contains($form)) {
                $needles.Add($form)
            }
        }
    }
    # CIM is the one source of command lines; without it nothing is removed.
    try {
        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop | ForEach-Object {
            [pscustomobject]@{ Id = [int]$_.ProcessId; Parent = [int]$_.ParentProcessId; Text = "$($_.ExecutablePath) $($_.CommandLine)" }
        })
    } catch {
        $processes = @()
    }
    if ($processes.Count -eq 0) {
        throw "no process list is available"
    }
    $parents = @{}
    foreach ($process in $processes) {
        $parents[$process.Id] = $process.Parent
    }
    $own = @{}
    for ($id = $PID; $id -and -not $own.ContainsKey($id); $id = $parents[$id]) {
        $own[$id] = $true
    }
    $descendants = @{ $PID = $true }
    do {
        $grew = $false
        foreach ($process in $processes) {
            if (-not $descendants.ContainsKey($process.Id) -and $descendants.ContainsKey($process.Parent)) {
                $descendants[$process.Id] = $true
                $grew = $true
            }
        }
    } while ($grew)
    foreach ($process in $processes) {
        if ($own.ContainsKey($process.Id) -or $descendants.ContainsKey($process.Id)) {
            continue
        }
        $text = $process.Text + " "
        foreach ($needle in $needles) {
            $at = $text.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase)
            $found = $false
            while ($at -ge 0 -and -not $found) {
                $found = $text[$at + $needle.Length] -in @([char]'\', [char]'/', [char]'"', [char]' ')
                $at = $text.IndexOf($needle, $at + 1, [System.StringComparison]::OrdinalIgnoreCase)
            }
            if ($found) {
                "$($process.Id) $($process.Text.Trim())"
                break
            }
        }
    }
}

# Ask an installed Avibe to stop its service; the first that succeeds is enough.
function Stop-AvibeService {
    param([string[]]$Launchers, [string]$RuntimeHome)

    foreach ($launcher in $Launchers) {
        if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
            continue
        }
        $previousPythonPath = $env:PYTHONPATH
        $previousPythonHome = $env:PYTHONHOME
        $previousAvibeHome = $env:AVIBE_HOME
        Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
        Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
        $env:AVIBE_HOME = $RuntimeHome
        Push-Location $(if (Test-Path -LiteralPath $RuntimeHome -PathType Container) { $RuntimeHome } else { [System.IO.Path]::GetTempPath() })
        try {
            $result = Invoke-NativeCommand -FilePath $launcher -Arguments @("stop")
        } finally {
            Pop-Location
            if ($null -eq $previousPythonPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $previousPythonPath }
            if ($null -eq $previousPythonHome) { Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousPythonHome }
            if ($null -eq $previousAvibeHome) { Remove-Item Env:AVIBE_HOME -ErrorAction SilentlyContinue } else { $env:AVIBE_HOME = $previousAvibeHome }
        }
        if ($result.Success) {
            return $true
        }
        Write-Warning "'$launcher stop' failed: $($result.Output)"
    }
    return $false
}

# Whether this uninstall is for the default home. Global uv tool installs and
# a legacy ~\.vibe_remote directory belong to no chosen AVIBE_HOME, so only the
# default home's uninstall removes them.
function Test-UninstallingDefaultHome {
    param([string]$RuntimeHome)

    return -not $env:AVIBE_HOME -or $RuntimeHome.TrimEnd("\", "/") -eq (Join-Path $env:USERPROFILE ".avibe")
}

# This home's data paths: for the default home both default names, and for an
# explicit AVIBE_HOME that home alone.
function Get-AvibeDataDirectories {
    param([string]$RuntimeHome)

    $candidates = if (Test-UninstallingDefaultHome $RuntimeHome) {
        @((Join-Path $env:USERPROFILE ".avibe"), (Join-Path $env:USERPROFILE ".vibe_remote"))
    } else {
        @($RuntimeHome.TrimEnd("\", "/"))
    }
    # Only a directory or a link is a home; anything else under those names is not Avibe's.
    foreach ($candidate in $candidates) {
        $entry = Get-DirectoryEntry $candidate
        if ($entry -and ($entry.PSIsContainer -or ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint))) {
            $candidate
        }
    }
}

function Test-IsLink {
    param([string]$Path)

    $entry = Get-DirectoryEntry $Path
    return [bool]($entry -and ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint))
}

# A data path for the user, naming what a link points to.
function Get-DataPathDescription {
    param([string]$Path)

    $entry = Get-DirectoryEntry $Path
    if ($entry -and ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        return "$Path -> $(@($entry.Target)[0])"
    }
    return $Path
}

# Whether an explicit AVIBE_HOME shows it is an Avibe home. The installer and
# Avibe both create its runtime directory, and uninstall keeps it until a purge.
function Test-LooksLikeAvibeHome {
    param([string]$Path)

    $entry = Get-DirectoryEntry (Join-Path $Path "runtime")
    return $entry -and $entry.PSIsContainer -and -not ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
}

# Whether deleting a directory would delete the user's profile or the root of
# a drive or share.
function Test-PathHoldsHome {
    param([string]$Path)

    $full = [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
    $root = "$([System.IO.Path]::GetPathRoot($full))".TrimEnd("\", "/")
    if (-not $root -or $root.Equals($full, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    foreach ($profile in @($env:USERPROFILE, (Resolve-LinkChain $env:USERPROFILE))) {
        $profile = [System.IO.Path]::GetFullPath($profile).TrimEnd("\", "/")
        if ($profile.Equals($full, [System.StringComparison]::OrdinalIgnoreCase) -or
            $profile.StartsWith($full + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

# Delete a file or directory tree. A link is removed itself and never followed:
# Windows PowerShell's Remove-Item -Recurse deletes what a directory link names.
function Remove-InstalledPath {
    param([string]$Path)

    $entry = Get-DirectoryEntry $Path
    if (-not $entry) {
        return
    }
    if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        if ($entry.PSIsContainer) { [System.IO.Directory]::Delete($entry.FullName, $false) } else { [System.IO.File]::Delete($entry.FullName) }
        return
    }
    if ($entry.PSIsContainer) {
        try {
            # This recursion deletes a link it meets and does not follow it.
            [System.IO.Directory]::Delete($entry.FullName, $true)
        } catch {
            # A read-only entry stops it; clear each attribute on the way down.
            foreach ($child in @(Get-ChildItem -LiteralPath $entry.FullName -Force)) {
                Remove-InstalledPath $child.FullName
            }
            [System.IO.Directory]::Delete($entry.FullName, $false)
        }
    } else {
        $entry.Attributes = [System.IO.FileAttributes]::Normal
        [System.IO.File]::Delete($entry.FullName)
    }
}

function Remove-ReportedPath {
    param([string]$Path, [string]$Verb = "Removed")

    try {
        Remove-InstalledPath $Path
    } catch {
        # Reported below from what is left on disk.
    }
    if (Get-DirectoryEntry $Path) {
        Write-Warning "Could not remove $Path"
        return $false
    }
    Write-Success "$Verb $Path"
    return $true
}

function Confirm-Purge {
    if ($Yes) {
        return $true
    }
    $answer = $null
    if ([Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
        try {
            $answer = Read-Host "Delete all of this permanently? [y/N]"
        } catch {
            # A -NonInteractive session refuses to prompt.
        }
    }
    if ($null -eq $answer) {
        Write-Warning "A purge needs confirmation, and this session cannot prompt. Nothing was removed."
        Write-Host "  To confirm without a prompt, run:"
        Write-Host "  $(Get-UninstallCommand -Options @('-Purge', '-Yes'))"
        return $false
    }
    if ($answer -match '^(y|yes)$') {
        return $true
    }
    Write-Info "Purge cancelled. Nothing was removed."
    return $false
}

# A path spelled one way: no \\?\ prefix, full, 8.3 short names expanded.
function Get-LongPathText {
    param([string]$Path)

    $text = $Path
    if ($text.StartsWith("\\?\UNC\", [System.StringComparison]::Ordinal)) {
        $text = "\\" + $text.Substring(8)
    } elseif ($text.StartsWith("\\?\", [System.StringComparison]::Ordinal)) {
        $text = $text.Substring(4)
    }
    $text = [System.IO.Path]::GetFullPath($text)
    if (-not $text.Contains("~")) {
        return $text.TrimEnd("\", "/")
    }
    $root = [System.IO.Path]::GetPathRoot($text)
    $long = $root
    foreach ($part in $text.Substring($root.Length).Split([char[]]@("\", "/"), [System.StringSplitOptions]::RemoveEmptyEntries)) {
        $match = if ($part.Contains("~")) {
            Get-ChildItem -LiteralPath $long -Filter $part -Force -ErrorAction SilentlyContinue | Select-Object -First 1
        }
        $long = Join-Path $long $(if ($match) { $match.Name } else { $part })
    }
    return $long.TrimEnd("\", "/")
}

# Process ids of everything running from the Avibe desktop app's own data
# directory, which holds the Runtime it runs a taken-over home's service from.
# A process whose executable cannot be read is never counted.
function Get-DesktopAppProcessIds {
    $base = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
    if (-not $base) {
        return
    }
    $desktop = (Get-LongPathText (Join-Path $base "bot.avibe.desktop")) + "\"
    try {
        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    } catch {
        return
    }
    foreach ($process in $processes) {
        $executable = "$($process.ExecutablePath)"
        if ($executable -and (Get-LongPathText $executable).StartsWith($desktop, [System.StringComparison]::OrdinalIgnoreCase)) {
            [int]$process.ProcessId
        }
    }
}

# Name a vibe left on PATH, other than a managed launcher that could not be
# removed, which is reported as such.
function Write-RemainingVibe {
    param([string[]]$Launchers)

    $remaining = Get-Command vibe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($remaining -and $Launchers -notcontains $remaining.Source) {
        if (Test-DesktopTrampoline $remaining.Source) {
            Write-Info "Avibe Desktop's vibe launcher remains at $($remaining.Source). It belongs to the Avibe desktop app, so this installer left it in place."
        } else {
            Write-Info "Another vibe command remains at $($remaining.Source). This installer did not install it, so it was left in place."
            Write-Host "  If it is a pip install of Avibe, remove it with that pip: pip uninstall avibe-os vibe-remote"
        }
    }
}

function Write-KeptData {
    param([string[]]$Data)

    if (-not $Data) {
        return
    }
    Write-Host ""
    Write-Host "Your data was kept in:"
    foreach ($item in $Data) { Write-Host "  $(Get-DataPathDescription $item)" }
    Write-Host "To delete it too (this cannot be undone), run:"
    Write-Host "  $(Get-UninstallCommand -Options @('-Purge'))"
}

function Uninstall-Avibe {
    # Every step reports its own failure; one failure must not hide the rest.
    $ErrorActionPreference = "Continue"
    $runtimeHome = Get-RuntimeHome
    $root = Join-Path $runtimeHome "runtime\install-generations"
    $launchers = @(Get-ManagedLaunchers $root)
    $markers = @(Get-StaleLauncherMarkers -Root $root -Launchers $launchers)
    $uv = Get-UvCommand
    $toolDirectory = Get-UvToolDirectory $uv
    $presentUvTools = @($PACKAGE_NAME, "vibe-remote" | Where-Object { Test-Path -LiteralPath (Join-Path $toolDirectory $_) -PathType Container })
    $uvTools = @(if (Test-UninstallingDefaultHome $runtimeHome) { $presentUvTools })
    $data = @(Get-AvibeDataDirectories $runtimeHome)
    $doomedData = @()
    $unlinkedData = @()
    $failed = $false

    Write-Info "Uninstalling Avibe for $runtimeHome"
    if ($uvTools.Count -eq 0) {
        foreach ($package in $presentUvTools) {
            Write-Info "Leaving the uv tool install $package in place: it belongs to no AVIBE_HOME, so only an uninstall of the default home removes it"
        }
    }
    if ($launchers.Count -eq 0 -and $markers.Count -eq 0 -and $uvTools.Count -eq 0 -and -not (Get-DirectoryEntry $root) -and
        (-not $Purge -or $data.Count -eq 0)) {
        Write-Info "No Avibe installation was found, so nothing was removed."
        Write-RemainingVibe
        Write-KeptData $data
        return 0
    }
    if ($Purge) {
        # A purge never deletes through a link. It deletes real directories
        # and removes a link itself, keeping whatever the link points to.
        foreach ($item in $data) {
            if (Test-IsLink $item) {
                $unlinkedData += $item
            } elseif (-not (Test-UninstallingDefaultHome $runtimeHome) -and -not (Test-LooksLikeAvibeHome $item)) {
                Write-Warning "Refusing to purge ${item}: it has no runtime directory, so it does not look like an Avibe home. Nothing was removed."
                return 1
            } elseif (Test-PathHoldsHome $item) {
                Write-Warning "Refusing to purge ${item}: it holds your user profile. Nothing was removed."
                return 1
            } else {
                $doomedData += $item
            }
        }
        $listing = @($launchers) + @($markers)
        if (Get-DirectoryEntry $root) { $listing += $root }
        $listing += @($uvTools | ForEach-Object { "$(Join-Path $toolDirectory $_) (uv tool $_)" })
        $listing += @($doomedData | ForEach-Object { "$_    (your Avibe data)" })
        Write-Host ""
        if ($listing.Count -gt 0) {
            Write-Host "This permanently deletes:" -ForegroundColor Yellow
            foreach ($item in $listing) { Write-Host "  $item" }
        }
        if ($unlinkedData.Count -gt 0) {
            Write-Host "It removes these links, not what they point to:" -ForegroundColor Yellow
            foreach ($item in $unlinkedData) { Write-Host "  $(Get-DataPathDescription $item)" }
        }
        Write-Host ""
        if (-not (Confirm-Purge)) {
            return 1
        }
    }

    # Nothing is removed while Avibe could still be using it: first ask it to
    # stop, then check that no process runs from or names what goes next.
    # Retained install-generations launchers are never stoppers. After a take-over
    # the Avibe desktop app runs this home's service from its own Runtime, which
    # nothing here deletes, and the vibe this home runs is its vibe.cmd: then no
    # leftover launcher is asked to stop (an older one may predate the managed-stop
    # refusal and stop the desktop app's service), and only what goes may block;
    # a purge deletes the home.
    $firstVibe = Get-Command vibe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $desktopRunsHome = (Test-UninstallingDefaultHome $runtimeHome) -and $null -ne $firstVibe -and
        (Test-DesktopTrampoline $firstVibe.Source)
    $stoppers = @()
    if (-not $desktopRunsHome) {
        $stoppers = @($launchers) + @($uvTools | ForEach-Object { Join-Path $toolDirectory "$_\Scripts\vibe.exe" })
    }
    $doomed = @($launchers) + @($root) + @($uvTools | ForEach-Object { Join-Path $toolDirectory $_ }) + @($doomedData)
    $stopped = Stop-AvibeService -Launchers $stoppers -RuntimeHome $runtimeHome
    if ($stopped) {
        Write-Success "Stopped the Avibe service"
    }
    # Without a confirmed stop anything still using the home counts too, unless
    # the desktop app runs it and nothing of it goes. A purge always checks the
    # home and each link to it, which it removes even when it keeps their target.
    if ($Purge -or (-not $stopped -and -not $desktopRunsHome)) {
        $doomed += @($runtimeHome) + @($unlinkedData)
    }
    # Children of a stopped service can take a moment to exit.
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        try {
            $running = @(Get-BlockingProcesses -Paths $doomed)
        } catch {
            Write-Warning "No process list is available here, so the uninstall cannot confirm that nothing still uses what it deletes. Nothing was removed."
            return 1
        }
        if ($running.Count -eq 0 -or $attempt -eq 6) {
            break
        }
        Start-Sleep -Seconds 1
    }
    if ($running.Count -gt 0) {
        Write-Warning "These processes still use what the uninstall would delete, so nothing was removed:"
        foreach ($item in $running) {
            Write-Host "  pid $($item.Substring(0, [Math]::Min(200, $item.Length)))"
        }
        # Only a purge refuses because of the desktop app itself; quitting it is the
        # advice only when every blocker runs its files.
        $desktopIds = @(if ($Purge -and $desktopRunsHome) { Get-DesktopAppProcessIds })
        $blockerIds = @($running | ForEach-Object { [int](("$_" -split " ", 2)[0]) })
        if ($desktopIds.Count -gt 0 -and @($blockerIds | Where-Object { $desktopIds -notcontains $_ }).Count -eq 0) {
            Write-Host "  Quit Avibe from its icon in the system tray, then run this again."
        } else {
            Write-Host "  Stop them, then run the uninstall again."
        }
        return 1
    }
    if ($desktopRunsHome -and @(Get-DesktopAppProcessIds).Count -gt 0) {
        Write-Info "Avibe Desktop runs this home's service, so the uninstall left it running."
    } elseif ($desktopRunsHome) {
        Write-Info "Avibe Desktop manages this home's service, so the uninstall did not stop anything."
    } elseif (-not $stopped) {
        if ($stoppers.Count -gt 0) {
            Write-Warning "The installed vibe could not stop the service. No process runs from or names what the uninstall deletes or this home."
        } else {
            Write-Info "No installed vibe could be asked to stop the service. No process runs from or names what the uninstall deletes or this home."
        }
        Write-Host "  Processes outside those paths, such as a managed OpenCode server, could not be confirmed stopped."
        Write-Host "  To check, run: Get-Process opencode, cloudflared -ErrorAction SilentlyContinue"
    }

    foreach ($item in $launchers + $markers) {
        if (-not (Remove-ReportedPath $item)) { $failed = $true }
    }
    if (Get-DirectoryEntry $root) {
        # The root goes only when the home and every step below it are real
        # directories: never through a link, never any other kind of entry.
        # Nor while a managed launcher it serves is still there to dangle.
        $left = $null
        $behindLink = $root
        foreach ($step in @($runtimeHome.TrimEnd("\", "/"), (Join-Path $runtimeHome "runtime"), $root)) {
            $entry = Get-DirectoryEntry $step
            if ($entry -and ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
                $left = "$(Get-DataPathDescription $step), and the uninstaller never deletes through a link"
                $behindLink = (Resolve-LinkChain $step) + $root.Substring($step.Length)
                break
            }
            if (-not $entry -or -not $entry.PSIsContainer) {
                $left = "$step is not a directory, and the uninstaller deletes only real directories"
                break
            }
        }
        foreach ($launcher in $launchers) {
            if (-not $left -and (Get-DirectoryEntry $launcher)) {
                $left = "$launcher could not be removed, and removing the root would leave it dangling"
            }
        }
        if ($left) {
            Write-Warning "Left $root in place: $left."
            Write-Host "  If it is yours, remove it with: Remove-Item -Recurse -Force -LiteralPath '$($behindLink.Replace("'", "''"))'"
            $failed = $true
        } elseif (-not (Remove-ReportedPath $root)) {
            $failed = $true
        }
    }
    foreach ($package in $uvTools) {
        $environment = Join-Path $toolDirectory $package
        if (-not $uv) {
            Write-Warning "uv was not found, so the uv tool install $package at $environment was left in place"
            $failed = $true
        } elseif (-not (Test-UvToolOwnsItsLaunchers $environment)) {
            Write-Warning "Left the uv tool install $package in place: a launcher it records now belongs to another program, which 'uv tool uninstall $package' would delete"
            $failed = $true
        } elseif ((Invoke-NativeCommand -FilePath $uv -Arguments @("tool", "uninstall", $package)).Success -or
            -not (Test-Path -LiteralPath $environment)) {
            Write-Success "Removed the uv tool install $package"
        } else {
            Write-Warning "Could not remove the uv tool install $package; run 'uv tool uninstall $package'"
            $failed = $true
        }
    }
    if ($Purge) {
        $keptTargets = @($unlinkedData | ForEach-Object { Get-DataPathDescription $_ })
        foreach ($item in $unlinkedData) {
            if (-not (Remove-ReportedPath $item -Verb "Removed the link")) { $failed = $true }
        }
        foreach ($item in $doomedData) {
            if (-not (Remove-ReportedPath $item -Verb "Deleted")) { $failed = $true }
        }
        foreach ($item in $keptTargets) {
            $link, $target = $item -split ' -> ', 2
            if (-not [System.IO.Path]::IsPathRooted($target)) {
                $target = Join-Path (Split-Path -Parent $link) $target
            }
            if (Get-DirectoryEntry $target) {
                Write-Info "Kept $target, which $link pointed to. Delete it by hand if it is yours."
            }
        }
    }

    Write-RemainingVibe -Launchers $launchers

    Write-Host ""
    if ($failed) {
        Write-Warning "Avibe was not completely removed. See the warnings above."
    } elseif ($doomedData.Count -gt 0) {
        Write-Success "Avibe and its data were removed."
    } else {
        Write-Success "Avibe was removed."
    }
    if (-not $Purge) {
        Write-KeptData $data
    }
    if ($failed) { return 1 }
    return 0
}

# Main installation flow
function Main {
    Write-Banner
    
    Write-Info "Detected OS: Windows"
    
    # Install uv (which manages Python automatically)
    Install-Uv

    # Node.js only powers the optional managed Show Page runtime. Never let it
    # block installation of the main avibe CLI/service.
    Install-NodeOptional
    # Install avibe-os
    Install-Vibe
    
    # Verify
    Test-Installation

    # Pre-download the current platform Show Runtime when possible. This is
    # intentionally warning-only so Node/network issues never break avibe.
    Prepare-ShowRuntime
    
    # Done
    Write-NextSteps
}

# Each option means one thing, so a purge is never implied by another.
$optionError = if ($Purge -and -not $Uninstall) {
    "-Purge deletes your data during an uninstall; use it with -Uninstall"
} elseif ($Yes -and -not $Purge) {
    "-Yes confirms a purge; use it with -Uninstall -Purge"
}
if ($Uninstall -or $optionError) {
    Write-Banner
    if ($optionError) {
        Write-Host "[ERROR] " -ForegroundColor Red -NoNewline
        Write-Host $optionError
        $uninstallStatus = 1
    } else {
        $uninstallStatus = Uninstall-Avibe | Select-Object -Last 1
    }
    # A script file reports its status; a script block run at the prompt must
    # not close the user's session, so it leaves the status in LASTEXITCODE.
    if ($MyInvocation.MyCommand.Path) {
        exit $uninstallStatus
    }
    $global:LASTEXITCODE = $uninstallStatus
    return
}

# Run main
Main
