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

# Configuration
$REPO = "avibe-bot/avibe"
$PACKAGE_NAME = "avibe-os"
# uv 0.10.8 and later fetch managed Python from Astral's CDN and fall back to
# GitHub; earlier uv fetches it from GitHub only. Get-UvPythonInstallMirror
# gives earlier uv the CDN for the install step unless the user chose a source.
$ASTRAL_PYTHON_INSTALL_MIRROR = "https://releases.astral.sh/github/python-build-standalone/releases/download"
$PUBLIC_INSTALL_SCRIPT_URL = "https://avibe.bot/install.ps1"
# The fixed stable-launcher locations launcher discovery checks beside PATH and
# uv's configured tool bin. Keep in step with INSTALLER_LAUNCHER_DIRS in
# vibe/upgrade.py; entries without a drive do not apply on Windows.
$INSTALLER_LAUNCHER_DIRS = @("~/.local/bin", "~/bin", "/usr/local/bin", "/opt/homebrew/bin")
$script:ActivatedLauncher = $null
$script:ActivatedCandidate = $null
# Capture command resolution before the installer prepends its own directory.
$script:OriginalVibe = Get-Command vibe -ListImported -ErrorAction SilentlyContinue | Select-Object -First 1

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
    $version = Invoke-NativeCommand -FilePath "uv" -Arguments @("--version")
    if (-not $version.Success -or -not ($version.Stdout -match '^uv (\d+)\.(\d+)\.(\d+)') -or
        [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])" -ge [version]"0.10.8") {
        return $null
    }

    # uv resolves its own config files, so a Python source the user chose there
    # is kept. A config uv cannot load keeps uv's default too.
    $settings = Invoke-NativeCommand -FilePath "uv" -Arguments @("tool", "install", "--show-settings", $PACKAGE_NAME)
    if (-not $settings.Success -or -not $settings.Stdout -or
        $settings.Stdout -match 'python_(install_mirror|downloads_json_url): Some\(') {
        return $null
    }
    return $ASTRAL_PYTHON_INSTALL_MIRROR
}

function Format-InstallElapsed {
    param([int]$TotalSeconds)
    $mins = [int][Math]::Floor($TotalSeconds / 60)
    $secs = $TotalSeconds % 60
    if ($mins -eq 0) { return "$secs s" }
    if ($secs -eq 0) { return "$mins min" }
    return "$mins min $secs s"
}

function Format-NativeArgument {
    param([string]$Value)
    if ($null -eq $Value -or $Value -eq "") { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    return '"' + ([regex]::Replace($Value, '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Invoke-NativeCommand {
    param(
        [string]$FilePath,
        [string[]]$Arguments,
        [switch]$Heartbeat
    )

    if ($Heartbeat) {
        $interval = 30
        $slowAfter = 300
        $resolved = (Get-Command $FilePath -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
        $psi = [System.Diagnostics.ProcessStartInfo]::new()
        $psi.WorkingDirectory = $PWD.ProviderPath
        $argString = (($Arguments | ForEach-Object { Format-NativeArgument $_ }) -join " ")
        if ($resolved -match '\.(cmd|bat)$') {
            $psi.FileName = if ($env:ComSpec) { $env:ComSpec } else { "cmd.exe" }
            $psi.Arguments = "/d /c " + (Format-NativeArgument $resolved) + $(if ($argString) { " $argString" } else { "" })
        } else {
            $psi.FileName = $resolved
            $psi.Arguments = $argString
        }
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        try {
            $drainOut = $proc.StandardOutput.BaseStream.CopyToAsync([System.IO.Stream]::Null)
            $drainErr = $proc.StandardError.BaseStream.CopyToAsync([System.IO.Stream]::Null)
            $sw = if ($script:InstallHeartbeatSw) { $script:InstallHeartbeatSw } else { [System.Diagnostics.Stopwatch]::StartNew() }
            $nextTick = if ($null -ne $script:InstallHeartbeatNextTick) { $script:InstallHeartbeatNextTick } else { $interval }
            while (-not $proc.WaitForExit(1000)) {
                $elapsed = [int][Math]::Floor($sw.Elapsed.TotalSeconds)
                if ($elapsed -ge $nextTick) {
                    Write-Info "Still installing... ($(Format-InstallElapsed $elapsed))"
                    while ($nextTick -le $elapsed) { $nextTick += $interval }
                    if ($script:InstallHeartbeatSw) { $script:InstallHeartbeatNextTick = $nextTick }
                }
                if (-not $script:SlowNoticeShown -and $elapsed -ge $slowAfter) {
                    $script:SlowNoticeShown = $true
                    Write-Warning "This is taking longer than usual. If your network is slow or blocked, you can keep waiting, or press Ctrl+C and run the installer again."
                    Write-InstallNetworkAdvice
                }
            }
            $proc.WaitForExit()
            $null = $drainOut.Wait(2000)
            $null = $drainErr.Wait(2000)
            $global:LASTEXITCODE = $proc.ExitCode
            return @{ Success = ($proc.ExitCode -eq 0); ExitCode = $proc.ExitCode; Stdout = ""; Stderr = ""; Output = "" }
        } finally {
            if (-not $proc.HasExited) { try { $proc.Kill() } catch {} }
            $proc.Dispose()
        }
    }

    # Windows PowerShell 5.1 turns redirected native stderr into ErrorRecords.
    # Under Stop even a retention notice aborts an otherwise successful activation.
    # Keep the call operator's argument boundaries and separate protocol stdout
    # from diagnostics. Only the child exit code decides success.
    $stdout = [System.Text.StringBuilder]::new()
    $stderr = [System.Text.StringBuilder]::new()
    $PSNativeCommandUseErrorActionPreference = $false
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = 1  # A failed start must not reuse a previous zero.
    try {
        & $FilePath @Arguments 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) {
                [void]$stderr.AppendLine($_.ToString())
            } else {
                [void]$stdout.AppendLine([string]$_)
            }
        }
        $exitCode = $LASTEXITCODE
    } catch {
        [void]$stderr.AppendLine($_.ToString())
        $exitCode = 1
    }
    $stdout = $stdout.ToString()
    $stderr = $stderr.ToString()
    return @{
        Success = ($exitCode -eq 0)
        ExitCode = $exitCode
        Stdout = $stdout.Trim()
        Stderr = $stderr.Trim()
        Output = ($stdout + $stderr).Trim()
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

    $probe = Invoke-NativeCommand -FilePath $Candidate -Arguments @("--help")
    if (-not $probe.Success) {
        return @{
            Success = $false
            ExitCode = $probe.ExitCode
            Output = if ($probe.Output) { $probe.Output } else { "candidate vibe launcher failed its startup probe" }
        }
    }

    $replacement = Join-Path $StableBin ("vibe.exe.avibe-" + [Guid]::NewGuid().ToString("N") + ".new")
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
    } catch {
        Remove-Item -LiteralPath $replacement -Force -ErrorAction SilentlyContinue
        return @{ Success = $false; ExitCode = 1; Output = (($_ | Out-String).Trim()) }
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

function Invoke-UvToolInstallAttempt {
    param([string[]]$Arguments, [string]$PythonInstallMirror)

    $runtimeHome = Get-RuntimeHome
    $script:ActivatedLauncher = $null
    $script:ActivatedCandidate = $null
    $generationRoot = Join-Path (Join-Path $runtimeHome "runtime\install-generations") ([Guid]::NewGuid().ToString("N"))
    # 3.0.13 identifies uv-managed installs from the executable's /uv/tools/
    # path. Keep that released contract in every generation so the old binary
    # can hand the first upgrade to uv instead of falling through to pip.
    $generationTools = Join-Path $generationRoot "uv\tools"
    $generationBin = Join-Path $generationRoot "bin"
    $stableBin = Get-StableBinDirectory
    $stableLauncher = Join-Path $stableBin "vibe.exe"
    New-Item -ItemType Directory -Force -Path $generationTools, $generationBin, $stableBin | Out-Null
    # Protect the source snapshot throughout staging outside the Python lock.
    # The collector ignores this marker only for its own candidate.
    $installerMarker = Join-Path $generationRoot ".avibe-installing"
    $installerMarkerTemporary = "$installerMarker.new"
    $previousToolDir = $env:UV_TOOL_DIR
    $previousToolBinDir = $env:UV_TOOL_BIN_DIR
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
            $result = Invoke-NativeCommand -FilePath "uv" -Arguments (@("tool", "install") + $pythonArguments + $Arguments) -Heartbeat
        } finally {
            # Only an unset variable is ever given the mirror, so unset restores it.
            if ($PythonInstallMirror) { Remove-Item Env:UV_PYTHON_INSTALL_MIRROR -ErrorAction SilentlyContinue }
        }
        if (-not $result.Success) {
            Remove-Item -LiteralPath $generationRoot -Recurse -Force -ErrorAction SilentlyContinue
            return $result
        }

        Write-Info "Finishing the installation..."
        $candidate = Join-Path $generationBin "vibe.exe"
        if (-not (Test-Path $candidate)) {
            Remove-Item -LiteralPath $generationRoot -Recurse -Force -ErrorAction SilentlyContinue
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
            if ($activationOwner) {
                $activationArguments = @(
                    "__activate-install",
                    "--launcher", $stableLauncher,
                    "--candidate", $candidate
                )
                if ($previousSourcePath) {
                    $activationArguments += @("--source-generation", $previousSourcePath)
                }
                $activation = Invoke-NativeCommand -FilePath $activationOwner -Arguments $activationArguments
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
                $activation = Activate-LegacyInstallCandidate `
                    -Candidate $candidate `
                    -StableLauncher $stableLauncher `
                    -StableBin $stableBin `
                    -GenerationRoot $generationRoot
            }
        } finally {
            Pop-Location
            if ($null -eq $previousPythonPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $previousPythonPath }
            if ($null -eq $previousPythonHome) { Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousPythonHome }
            if ($null -eq $previousAvibeHome) { Remove-Item Env:AVIBE_HOME -ErrorAction SilentlyContinue } else { $env:AVIBE_HOME = $previousAvibeHome }
        }
        if (-not $activation.Success) {
            Remove-Item -LiteralPath $generationRoot -Recurse -Force -ErrorAction SilentlyContinue
            return @{
                Success = $false
                ExitCode = $activation.ExitCode
                Output = if ($activation.Output) { $activation.Output } else { "candidate Avibe environment could not be activated" }
            }
        }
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
        $script:ActivatedLauncher = $stableLauncher
        $script:ActivatedCandidate = $candidate
        if ($activation.Output) {
            # Retention may defer safely while activation succeeds. Do not hide
            # its ownership/visibility diagnostics in captured native output.
            Write-Host $activation.Output
        }
        return $result
    } finally {
        Remove-Item -LiteralPath $installerMarker -Force -ErrorAction SilentlyContinue
        if ($null -eq $previousToolDir) { Remove-Item Env:UV_TOOL_DIR -ErrorAction SilentlyContinue } else { $env:UV_TOOL_DIR = $previousToolDir }
        if ($null -eq $previousToolBinDir) { Remove-Item Env:UV_TOOL_BIN_DIR -ErrorAction SilentlyContinue } else { $env:UV_TOOL_BIN_DIR = $previousToolBinDir }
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
    param([string]$PackageSpec, [string]$Destination, [string]$PythonInstallMirror)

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
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CONSTRAINT_MEMBER = "vibe/dependency_constraints.txt"
PYPI_METADATA = "https://pypi.org/pypi/avibe-os/{version}json"
#: The release list the layer key signed. index/releases.json beside it lists the
#: same without a signature, for Avibes that read no other; nothing here trusts it.
RELEASE_LIST = "https://dl.avibe.bot/index/releases.signed.json"
#: Without a version named and with PyPI silent, the signed list's newest release is
#: taken, and none below this one or the running one: an old list has a true
#: signature too. Raised with each stable (docs/release.md).
OLDEST_FIRST_INSTALL = "3.3.0"
MAX_WHEEL_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 8 * 1024 * 1024


def _get(url: str, limit: int) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Release downloads require HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "Avibe-release-installer"})
    with urllib.request.urlopen(request, timeout=120) as response:
        if urllib.parse.urlsplit(response.url).scheme != "https":
            raise ValueError("Release download redirected away from HTTPS")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release download exceeds size limit")
    return data


class Refused(Exception):
    """A signed document that must not be used; the message is for the log."""


class WrongFile(ValueError):
    """A downloaded wheel is not the one its release names. Another proxy or index does not help."""


# BEGIN GENERATED SIGNATURE CHECK
ROOTS = {
    "program-layer-root-1": "038c1aac0604aa08334105f9ab2b4f15c1c1409d6a94a207309e300f86b73c2662",
}

_P = 2**256 - 2**32 - 977
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
    1,
)


def _double(point):
    x, y, z = point
    if not y or not z:
        return 0, 1, 0
    ysq = y * y % _P
    s = 4 * x * ysq % _P
    m = 3 * x * x % _P
    x3 = (m * m - 2 * s) % _P
    return x3, (m * (s - x3) - 8 * ysq * ysq) % _P, 2 * y * z % _P


def _add(left, right):
    if not left[2]:
        return right
    if not right[2]:
        return left
    x1, y1, z1 = left
    x2, y2, z2 = right
    z1sq, z2sq = z1 * z1 % _P, z2 * z2 % _P
    u1, u2 = x1 * z2sq % _P, x2 * z1sq % _P
    s1, s2 = y1 * z2sq * z2 % _P, y2 * z1sq * z1 % _P
    if u1 == u2:
        return _double(left) if s1 == s2 else (0, 1, 0)
    h, r = u2 - u1, s2 - s1
    hsq = h * h % _P
    hcu = h * hsq % _P
    v = u1 * hsq % _P
    x3 = (r * r - hcu - 2 * v) % _P
    return x3, (r * (v - x3) - s1 * hcu) % _P, h * z1 * z2 % _P


def _der_integers(signature):
    """The two integers of a strict DER `SEQUENCE { r, s }`."""
    if len(signature) < 8 or signature[0] != 0x30 or signature[1] != len(signature) - 2:
        raise ValueError("signature is not DER")
    values, rest = [], signature[2:]
    for _ in range(2):
        size = rest[1] if len(rest) > 2 and rest[0] == 2 else 0
        body = rest[2 : 2 + size]
        if not size or size > 33 or len(body) != size or body[0] & 0x80 or (size > 1 and not body[0] and not body[1] & 0x80):
            raise ValueError("signature is not DER")
        values.append(int.from_bytes(body, "big"))
        rest = rest[2 + size :]
    if rest:
        raise ValueError("signature is not DER")
    return values


def signature_valid(public_key, digest, signature):
    """Whether `signature` (DER) over the 32-byte `digest` is by this compressed secp256k1 key."""
    if len(public_key) != 33 or public_key[0] not in (2, 3) or len(digest) != 32:
        raise ValueError("not a compressed public key")
    x = int.from_bytes(public_key[1:], "big")
    ysq = (x * x * x + 7) % _P
    y = pow(ysq, (_P + 1) // 4, _P)
    if x >= _P or y * y % _P != ysq:
        raise ValueError("public key is not on the curve")
    key = (x, y if y & 1 == public_key[0] & 1 else _P - y, 1)
    r, s = _der_integers(signature)
    if not 0 < r < _N or not 0 < s < _N:
        return False
    inverse = pow(s, -1, _N)
    a, b = int.from_bytes(digest, "big") * inverse % _N, r * inverse % _N
    both, total = _add(_G, key), (0, 1, 0)
    for bit in range(255, -1, -1):
        total = _double(total)
        pick = (a >> bit & 1) + 2 * (b >> bit & 1)
        if pick:
            total = _add(total, (_G, key, both)[pick - 1])
    if not total[2]:
        return False
    return total[0] * pow(total[2], -2, _P) % _P % _N == r


def digest_to_sign(kind, payload):
    """What avault signs for a `keys`, `layer` or `index` payload: one kind never passes as another."""
    return hashlib.sha256(b"avibe:program-layer:" + kind.encode("ascii") + b":v1\n" + payload).digest()


def opened(kind, raw, keys):
    """The payload of a signed envelope, or `Refused` unless one of `keys` signed exactly these bytes."""
    import base64
    import json

    try:
        envelope = json.loads(raw)
        payload = base64.b64decode(envelope["payload"], validate=True)
        key = keys.get(envelope["key_id"])
        signature = bytes.fromhex(envelope["signature"])
        if envelope["schema_version"] != 1 or key is None:
            raise Refused("the %s is signed by a key this Avibe does not accept" % kind)
        if not signature_valid(bytes.fromhex(key), digest_to_sign(kind, payload), signature):
            raise Refused("the signature of the %s does not match" % kind)
        value = json.loads(payload)
        if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("kind") != kind:
            raise ValueError("unexpected payload")
        return value
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Refused("the %s cannot be read (%s)" % (kind, type(exc).__name__)) from None


def _key_map(entries):
    return {entry["key_id"]: entry["public_key"] for entry in entries}
# END GENERATED SIGNATURE CHECK


def signed_releases(raw: bytes) -> dict:
    """The release list, or `ValueError` unless a key named by our root signed exactly these bytes.

    The mirror only carries it: which wheels are ours is decided by the signature.
    `keys_version` and `sequence` say how new it is, for a caller that remembers
    the last one it read.
    """
    try:
        statement = opened("keys", json.dumps(json.loads(raw)["keys"]), ROOTS)
        value = opened("releases", raw, _key_map(statement["keys"]))
        age = [statement["version"], value["sequence"]]
        if value["repository"] != "avibe-bot/avibe" or not isinstance(value["releases"], list):
            raise Refused("the release list is not Avibe's")
        if not all(type(number) is int and number > 0 for number in age):
            raise Refused("the release list does not say how new it is")
    except Refused as exc:
        raise ValueError(str(exc)) from None
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"the release list cannot be read ({type(exc).__name__})") from None
    return {**value, "keys_version": age[0]}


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


def _official_wheel(version: str | None, running: str = "") -> tuple[str, str]:
    """PyPI first; the signed release list on our mirror is an independent route.

    Without a version named, neither leads below the ``running`` one.
    """
    try:
        metadata = json.loads(_get(PYPI_METADATA.format(version=f"{version}/" if version else ""), MAX_METADATA_BYTES))
        wheels = [f for f in metadata["urls"] if f["filename"].endswith("-py3-none-any.whl") and not f.get("yanked")]
        if len(wheels) != 1:
            raise ValueError("Expected one non-yanked universal Avibe wheel")
        newest, known = (_public_version(name) for name in (wheels[0]["filename"].split("-")[1], running))
        if version is None and newest and known and newest[1] < known[1]:
            raise ValueError("PyPI names no release as new as the running one")
        return wheels[0]["url"], wheels[0]["digests"]["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return _mirror_wheel(version, running)


def _mirror_wheel(version: str | None, running: str = "") -> tuple[str, str]:
    metadata = signed_releases(_get(RELEASE_LIST, MAX_METADATA_BYTES))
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
                # The list supplies digests, never an arbitrary download host.
                url = "https://dl.avibe.bot/releases/" + urllib.parse.quote(tag, safe="") + "/" + asset["name"]
                candidates.append((key, url, asset["sha256"]))
    if not candidates:
        raise ValueError("No matching official Avibe release wheel")
    key, url, digest = max(candidates)
    oldest = [known[1] for known in map(_public_version, (OLDEST_FIRST_INSTALL, running)) if known]
    if version is None and key < max(oldest):
        raise ValueError("The release list names no release as new as this Avibe or its installer")
    return url, digest


def prepare_release(spec: str, destination: Path, running: str = "") -> tuple[str, Path | None]:
    """Return a local wheel and its constraints, with explicit legacy compatibility.

    ``running`` is the version an upgrade starts from; the mirror never leads below it.

    Only old published versions (<=3.2.5) may omit constraints. Source/editable
    installs are developer-owned and retain their existing package-manager path.
    """
    destination.mkdir(parents=True, exist_ok=True)
    direct = re.fullmatch(r"avibe[-_]os\s*@\s*(https://\S+)", spec)
    if direct:
        spec = direct[1]
    match = re.fullmatch(r"avibe[-_]os(?:==([0-9][A-Za-z0-9.+-]*))?", spec)
    parsed = urllib.parse.urlsplit(spec)
    local = Path(spec).expanduser()
    if match:
        url, digest = _official_wheel(match[1], running)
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
            # Metadata can be reachable while the artifact CDN is not. Our mirror then
            # carries the same file, and the digest stays the one PyPI gave.
            name = Path(urllib.parse.urlsplit(url).path).name
            selected = name.removeprefix("avibe_os-").removesuffix("-py3-none-any.whl")
            url = f"https://dl.avibe.bot/releases/v{selected}/{name}"
            data = _get(url, MAX_WHEEL_BYTES)
        if (match or digest is not None) and (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or hashlib.sha256(data).hexdigest() != digest
        ):
            raise WrongFile("Avibe wheel SHA-256 mismatch")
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
    Push-Location -LiteralPath $Destination -ErrorAction Stop
    try {
        if ($PythonInstallMirror) { $env:UV_PYTHON_INSTALL_MIRROR = $PythonInstallMirror }
        return Invoke-NativeCommand -FilePath "uv" -Arguments @(
            "run", "--no-project", "--isolated", "--python", $python,
            "python", "-I", $helperPath, $PackageSpec, $Destination
        ) -Heartbeat
    } finally {
        Pop-Location
        if ($PythonInstallMirror) { Remove-Item Env:UV_PYTHON_INSTALL_MIRROR -ErrorAction SilentlyContinue }
    }
}

function Install-Vibe {
    Write-Info "Installing avibe-os (Python will be downloaded automatically if needed)..."

    $pythonInstallMirror = Get-UvPythonInstallMirror
    if ($pythonInstallMirror) {
        Write-Info "This uv downloads Python from GitHub; using Astral's CDN for any Python download instead"
    }

    Write-Info "Downloading and installing Avibe. This can take a few minutes."
    $script:InstallHeartbeatSw = [System.Diagnostics.Stopwatch]::StartNew()
    $script:InstallHeartbeatNextTick = $null
    $script:SlowNoticeShown = $false
    try {
        $failure = Install-VibeFromSources -PythonInstallMirror $pythonInstallMirror
        if (-not $failure) {
            return
        }
        # Preserve the older uv Python-CDN retry without changing the package source.
        if ($pythonInstallMirror) {
            Write-Info "Retrying without Astral's CDN for the Python download..."
            $failure = Install-VibeFromSources
            if (-not $failure) {
                return
            }
        }
    } finally {
        $script:InstallHeartbeatSw = $null
        $script:InstallHeartbeatNextTick = $null
    }

    Write-InstallNetworkAdvice
    Write-Error $failure
}

# Prepare one explicitly selected source before touching the active generation.
# Returns $null on success, otherwise a credential-free failure message.
function Install-VibeFromSources {
    param([string]$PythonInstallMirror)

    $customPackageSpec = $env:AVIBE_INSTALL_PACKAGE_SPEC
    if (-not $customPackageSpec) {
        $customPackageSpec = $env:VIBE_INSTALL_PACKAGE_SPEC
    }

    $packageSpec = if ($customPackageSpec) { $customPackageSpec } else { $PACKAGE_NAME }
    $scratch = Join-Path ([System.IO.Path]::GetTempPath()) ("avibe-release-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $scratch | Out-Null
    try {
        Write-Info "Preparing the selected Avibe release and its dependency constraints..."
        $prepared = Prepare-ReleaseCandidate -PackageSpec $packageSpec -Destination $scratch -PythonInstallMirror $PythonInstallMirror
        if (-not $prepared.Success) {
            # Download diagnostics may contain a user's proxy/index credentials.
            # Do not echo captured native output or the configured package spec.
            return "Could not prepare the selected Avibe release (exit code $($prepared.ExitCode)). The current installation was not changed."
        }
        $resolvedSpec = [System.IO.File]::ReadAllText((Join-Path $scratch "package-spec")).Trim()
        $constraints = [System.IO.File]::ReadAllText((Join-Path $scratch "constraints-path")).Trim()
        if (-not $resolvedSpec) {
            return "The release resolver returned no package. The current installation was not changed."
        }
        $arguments = @($resolvedSpec, "--force", "--refresh")
        if ($constraints) {
            $arguments += @("--constraints", $constraints)
        }
        $result = Invoke-UvToolInstallAttempt -Arguments $arguments -PythonInstallMirror $PythonInstallMirror
        if ($result.Success) {
            if ($customPackageSpec) {
                Write-Success "avibe-os installed successfully (from custom package spec)"
            } else {
                Write-Success "avibe-os installed successfully"
            }
            return $null
        }
        return "Failed to install or activate the selected Avibe release (exit code $($result.ExitCode)). The previous installation was retained."
    } finally {
        Remove-Item -LiteralPath $scratch -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Test-PathModificationOptOut {
    $raw = $env:UV_NO_MODIFY_PATH
    if ([string]::IsNullOrWhiteSpace($raw)) {
        return $false
    }
    return $raw.Trim().ToLowerInvariant() -notin @("0", "false", "no", "off")
}

function Get-NormalizedPathDirectory {
    param(
        [string]$Path,
        [bool]$ExpandEnvironment = $false
    )

    if ([string]::IsNullOrWhiteSpace($Path)) {
        return $null
    }
    $candidate = $Path.Trim()
    if ($candidate.Length -ge 2 -and $candidate.StartsWith('"') -and $candidate.EndsWith('"')) {
        $candidate = $candidate.Substring(1, $candidate.Length - 2).Trim()
    }
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        return $null
    }
    if ($ExpandEnvironment) {
        $realProfile = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::UserProfile)
        if (-not [string]::IsNullOrWhiteSpace($realProfile)) {
            $candidate = [regex]::Replace(
                $candidate,
                '%USERPROFILE%',
                [System.Text.RegularExpressions.MatchEvaluator]{ param($m) $realProfile },
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
        }
        $candidate = [System.Environment]::ExpandEnvironmentVariables($candidate)
    }
    if (-not (Test-FullyQualifiedPath $candidate)) {
        return $null
    }
    try {
        $full = [System.IO.Path]::GetFullPath($candidate)
    } catch {
        return $null
    }
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($root -and $full.Length -gt $root.Length) {
        $full = $full.TrimEnd("\", "/")
    }
    return $full
}

function Test-RawPathContainsDirectory {
    param(
        [string]$RawPath,
        [string]$TargetDirectory,
        [bool]$ExpandEnvironment = $false
    )

    $normalizedTarget = Get-NormalizedPathDirectory -Path $TargetDirectory -ExpandEnvironment:$false
    if (-not $normalizedTarget -or [string]::IsNullOrEmpty($RawPath)) {
        return $false
    }
    foreach ($segment in ($RawPath -split ";")) {
        $entry = Get-NormalizedPathDirectory -Path $segment -ExpandEnvironment:$ExpandEnvironment
        if ($entry -and $entry.Equals($normalizedTarget, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Add-DirectoryToRawPath {
    param(
        [string]$RawPath,
        [string]$Directory
    )

    if ([string]::IsNullOrWhiteSpace($RawPath) -or [string]::IsNullOrWhiteSpace($RawPath.Trim(";"))) {
        return $Directory
    }
    if ($RawPath.EndsWith(";")) {
        return "$RawPath$Directory"
    }
    return "$RawPath;$Directory"
}

function Read-RegistryPathEntry {
    param(
        [ValidateSet("Machine", "User")]
        [string]$Scope
    )

    $key = $null
    try {
        if ($Scope -eq "Machine") {
            $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey(
                "SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
                $false
            )
        } else {
            $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $false)
        }
        if ($null -eq $key) {
            return @{
                Exists = $false
                ValueName = "Path"
                RawValue = $null
                Kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
                Readable = $true
                Error = $null
            }
        }
        $valueName = $key.GetValueNames() | Where-Object { $_ -ieq "Path" } | Select-Object -First 1
        if (-not $valueName) {
            return @{
                Exists = $false
                ValueName = "Path"
                RawValue = $null
                Kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
                Readable = $true
                Error = $null
            }
        }
        $kind = $key.GetValueKind($valueName)
        if ($kind -notin @([Microsoft.Win32.RegistryValueKind]::String, [Microsoft.Win32.RegistryValueKind]::ExpandString)) {
            return @{
                Exists = $true
                ValueName = $valueName
                RawValue = $null
                Kind = $kind
                Readable = $false
                Error = "registry Path value has unexpected type $kind"
            }
        }
        $raw = $key.GetValue($valueName, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        return @{
            Exists = $true
            ValueName = $valueName
            RawValue = if ($null -eq $raw) { "" } else { [string]$raw }
            Kind = $kind
            Readable = $true
            Error = $null
        }
    } catch {
        return @{
            Exists = $false
            ValueName = "Path"
            RawValue = $null
            Kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
            Readable = $false
            Error = $_.Exception.Message
        }
    } finally {
        if ($null -ne $key) {
            $key.Dispose()
        }
    }
}

function Send-EnvironmentSettingChange {
    try {
        if (-not ("AvibeInstaller.NativeMethods" -as [type])) {
            Add-Type -Namespace AvibeInstaller -Name NativeMethods -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true, CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
private static extern System.IntPtr SendMessageTimeoutW(
    System.IntPtr hWnd,
    uint Msg,
    System.UIntPtr wParam,
    string lParam,
    uint fuFlags,
    uint uTimeout,
    out System.UIntPtr lpdwResult
);

public static bool BroadcastEnvironmentChange() {
    System.UIntPtr result;
    return SendMessageTimeoutW(
        new System.IntPtr(0xffff),
        0x001Au,
        System.UIntPtr.Zero,
        "Environment",
        0x0002u,
        5000u,
        out result
    ) != System.IntPtr.Zero;
}
'@
        }
        $null = [AvibeInstaller.NativeMethods]::BroadcastEnvironmentChange()
    } catch {
        # Best-effort notification to Explorer/shell windows; the registry write
        # itself is already persisted and verified.
    }
}

function Write-UserPathRegistryValue {
    param(
        [string]$ValueName,
        [string]$RawValue,
        [Microsoft.Win32.RegistryValueKind]$Kind
    )

    $key = $null
    try {
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
        if ($null -eq $key) {
            return @{ Success = $false; Error = "could not open HKCU\Environment for writing" }
        }
        $key.SetValue($ValueName, $RawValue, $Kind)
        $readback = $key.GetValue($ValueName, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $readbackKind = $key.GetValueKind($ValueName)
        if ([string]$readback -cne $RawValue -or $readbackKind -ne $Kind) {
            return @{ Success = $false; Error = "Windows did not keep the new value" }
        }
    } catch {
        return @{ Success = $false; Error = $_.Exception.Message }
    } finally {
        if ($null -ne $key) {
            $key.Dispose()
        }
    }

    Send-EnvironmentSettingChange
    return @{ Success = $true; Error = $null }
}

function Get-UserPathPersistencePolicy {
    param([string]$StableBin)

    if (Test-PathModificationOptOut) {
        return @{ ShouldModify = $false; Reason = "UV_NO_MODIFY_PATH is set" }
    }
    if (-not [string]::IsNullOrWhiteSpace($env:UV_TOOL_BIN_DIR)) {
        return @{ ShouldModify = $false; Reason = "UV_TOOL_BIN_DIR is set" }
    }
    $realProfile = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::UserProfile)
    $normalizedRealProfile = Get-NormalizedPathDirectory -Path $realProfile -ExpandEnvironment:$false
    $normalizedEnvProfile = Get-NormalizedPathDirectory -Path $env:USERPROFILE -ExpandEnvironment:$false
    if (-not $normalizedRealProfile -or -not $normalizedEnvProfile -or
        -not $normalizedEnvProfile.Equals($normalizedRealProfile, [System.StringComparison]::OrdinalIgnoreCase)) {
        return @{ ShouldModify = $false; Reason = "USERPROFILE does not match the current Windows user profile" }
    }
    $expectedDefaultBin = Get-NormalizedPathDirectory -Path ([System.IO.Path]::Combine($normalizedRealProfile, ".local\bin")) -ExpandEnvironment:$false
    $normalizedBin = Get-NormalizedPathDirectory -Path $StableBin -ExpandEnvironment:$false
    if (-not $expectedDefaultBin -or -not $normalizedBin -or
        -not $normalizedBin.Equals($expectedDefaultBin, [System.StringComparison]::OrdinalIgnoreCase)) {
        return @{ ShouldModify = $false; Reason = "launcher directory is outside the default user bin directory" }
    }
    return @{ ShouldModify = $true; Reason = $null }
}

function Find-PersistedVibeCommand {
    param(
        [hashtable]$MachineEntry,
        [hashtable]$UserEntry
    )

    $extensions = New-Object System.Collections.Generic.List[string]
    $rawPathExt = if ($env:PATHEXT) { $env:PATHEXT } else { ".COM;.EXE;.BAT;.CMD" }
    foreach ($ext in ($rawPathExt -split ";") + @(".PS1")) {
        $trimmed = $ext.Trim()
        if (-not $trimmed) { continue }
        if (-not $trimmed.StartsWith(".")) { $trimmed = ".$trimmed" }
        $lower = $trimmed.ToLowerInvariant()
        if (-not $extensions.Contains($lower)) {
            $extensions.Add($lower)
        }
    }

    foreach ($entry in @($MachineEntry, $UserEntry)) {
        if ($null -eq $entry -or -not $entry.Readable -or [string]::IsNullOrEmpty($entry.RawValue)) {
            continue
        }
        $expand = ($entry.Kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString)
        foreach ($segment in ($entry.RawValue -split ";")) {
            $dir = Get-NormalizedPathDirectory -Path $segment -ExpandEnvironment:$expand
            if (-not $dir) { continue }
            foreach ($ext in $extensions) {
                $candidate = [System.IO.Path]::Combine($dir, "vibe" + $ext)
                try {
                    if (Test-Path -LiteralPath $candidate -PathType Leaf -ErrorAction Stop) {
                        return [System.IO.Path]::GetFullPath($candidate)
                    }
                } catch {
                    # Unavailable mapped drives or offline shares on PATH must not abort verification.
                    continue
                }
            }
        }
    }
    return $null
}

function Ensure-StableBinOnUserPath {
    param(
        [string]$StableBin,
        [string]$StableLauncher
    )

    $normalizedBin = Get-NormalizedPathDirectory -Path $StableBin -ExpandEnvironment:$false
    $normalizedLauncher = [System.IO.Path]::GetFullPath($StableLauncher)
    $machine = Read-RegistryPathEntry -Scope "Machine"
    $user = Read-RegistryPathEntry -Scope "User"

    $inMachine = $machine.Readable -and (Test-RawPathContainsDirectory `
        -RawPath $machine.RawValue `
        -TargetDirectory $normalizedBin `
        -ExpandEnvironment:($machine.Kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString))
    $inUser = $user.Readable -and (Test-RawPathContainsDirectory `
        -RawPath $user.RawValue `
        -TargetDirectory $normalizedBin `
        -ExpandEnvironment:($user.Kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString))

    if ($inMachine -or $inUser) {
        $resolved = Find-PersistedVibeCommand -MachineEntry $machine -UserEntry $user
        $shadowedBy = if ($resolved -and -not $resolved.Equals($normalizedLauncher, [System.StringComparison]::OrdinalIgnoreCase)) { $resolved } else { $null }
        return @{
            Status = "already_present"
            Reason = $null
            Error = $null
            ShadowedBy = $shadowedBy
            PersistedPathPresent = $true
        }
    }

    $policy = Get-UserPathPersistencePolicy -StableBin $StableBin
    if (-not $policy.ShouldModify) {
        return @{
            Status = "skipped"
            Reason = $policy.Reason
            Error = $null
            ShadowedBy = $null
            PersistedPathPresent = $false
        }
    }

    if (-not $user.Readable) {
        return @{
            Status = "failed"
            Reason = $null
            Error = if ($user.Error) { $user.Error } else { "could not read User Path from registry" }
            ShadowedBy = $null
            PersistedPathPresent = $false
        }
    }

    if (-not $normalizedBin -or $normalizedBin.Contains(";") -or $normalizedBin -match '[\r\n]') {
        return @{
            Status = "failed"
            Reason = $null
            Error = "launcher directory path contains characters that cannot be stored in Path"
            ShadowedBy = $null
            PersistedPathPresent = $false
        }
    }

    $valueName = if ($user.ValueName) { $user.ValueName } else { "Path" }
    $kind = if ($user.Exists) { $user.Kind } else { [Microsoft.Win32.RegistryValueKind]::ExpandString }
    $updatedRaw = Add-DirectoryToRawPath -RawPath $user.RawValue -Directory $normalizedBin
    $writeResult = Write-UserPathRegistryValue -ValueName $valueName -RawValue $updatedRaw -Kind $kind
    if (-not $writeResult.Success) {
        return @{
            Status = "failed"
            Reason = $null
            Error = if ($writeResult.Error) { $writeResult.Error } else { "could not update User Path in registry" }
            ShadowedBy = $null
            PersistedPathPresent = $false
        }
    }

    $userAfter = Read-RegistryPathEntry -Scope "User"
    $verified = $userAfter.Readable -and (Test-RawPathContainsDirectory `
        -RawPath $userAfter.RawValue `
        -TargetDirectory $normalizedBin `
        -ExpandEnvironment:($userAfter.Kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString))
    if (-not $verified) {
        return @{
            Status = "failed"
            Reason = $null
            Error = "Windows did not keep the new value"
            ShadowedBy = $null
            PersistedPathPresent = $false
        }
    }

    $resolved = Find-PersistedVibeCommand -MachineEntry $machine -UserEntry $userAfter
    $shadowedBy = if ($resolved -and -not $resolved.Equals($normalizedLauncher, [System.StringComparison]::OrdinalIgnoreCase)) { $resolved } else { $null }
    return @{
        Status = "added"
        Reason = $null
        Error = $null
        ShadowedBy = $shadowedBy
        PersistedPathPresent = $true
    }
}

function Test-Installation {
    Write-Info "Verifying installation..."

    $stableBin = Get-StableBinDirectory
    $stableLauncher = Join-Path $stableBin "vibe.exe"

    if (-not (Test-Path -LiteralPath $stableLauncher -PathType Leaf)) {
        Write-Error "Installation verification failed. vibe command not found."
    }

    Write-Host ""
    & $stableLauncher --help
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Installation verification failed. $stableLauncher --help exited with code $LASTEXITCODE."
    }

    $pathState = Ensure-StableBinOnUserPath -StableBin $stableBin -StableLauncher $stableLauncher

    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $persistedPath = (@($machinePath, $userPath) | Where-Object { $_ }) -join ";"
    if ($persistedPath) {
        $env:Path = "$stableBin;$persistedPath"
    } else {
        $env:Path = $stableBin
    }

    if ($pathState.Status -eq "added") {
        $hint = if ($pathState.ShadowedBy) { "" } else { " (open a new terminal to use 'vibe')" }
        Write-Success "Added $stableBin to your User Path$hint"
    }

    $script:InstalledVibeCommand = "vibe"
    if ($pathState.Status -eq "failed") {
        $script:InstalledVibeCommand = $stableLauncher
        Write-Warning "Installed $stableLauncher, but could not add $stableBin to your User Path ($($pathState.Error)). Add $stableBin to your User Path manually, or if you manage Path yourself, set `$env:UV_NO_MODIFY_PATH = '1' and rerun."
    } elseif ($pathState.Status -eq "skipped" -and -not $pathState.PersistedPathPresent) {
        $script:InstalledVibeCommand = $stableLauncher
        Write-Warning "Installed $stableLauncher, but did not update your User Path ($($pathState.Reason)). Add $stableBin to your Path to run 'vibe' from new terminals."
    } elseif ($pathState.ShadowedBy) {
        $script:InstalledVibeCommand = $stableLauncher
        Write-Warning "Installed $stableLauncher, but new terminals will run $($pathState.ShadowedBy) because it comes first in your Path. To use this install, run $stableLauncher."
    } else {
        Write-Success "vibe command is available"
    }

    return $true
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

    Write-Info "Preparing runtime dependencies for this platform..."
    $previousAutomaticPrepare = $env:VIBE_RUNTIME_PREPARE_AUTOMATIC
    $env:VIBE_RUNTIME_PREPARE_AUTOMATIC = "1"
    try {
        $result = Invoke-NativeCommand -FilePath $stableLauncher -Arguments @("runtime", "prepare", "--strict")
    } finally {
        if ($null -eq $previousAutomaticPrepare) {
            Remove-Item Env:VIBE_RUNTIME_PREPARE_AUTOMATIC -ErrorAction SilentlyContinue
        } else {
            $env:VIBE_RUNTIME_PREPARE_AUTOMATIC = $previousAutomaticPrepare
        }
    }
    if ($result.Success) {
        Write-Success "Runtime dependencies are ready"
        return
    }

    Write-Warning "Show Runtime preparation failed; Avibe installation is still complete"
    if ($result.Output) {
        Write-Warning $result.Output
    }
    Write-Warning "Run 'vibe runtime prepare'"
}

# Narrow, read-only check for whether this home already has a running service.
# Runs only the Python interpreter inside the generation activated by this run,
# only when this home's service.lock already exists, and fails closed so errors
# never block installation or print internal details.
function Test-AvibeServiceRunning {
    try {
        $launcher = $script:ActivatedLauncher
        $candidate = $script:ActivatedCandidate
        if (-not $launcher -or -not $candidate -or
            -not (Test-Path -LiteralPath $launcher -PathType Leaf) -or
            -not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $false
        }
        $resolvedLauncher = Resolve-LinkChain $launcher
        $resolvedCandidate = Resolve-LinkChain $candidate
        if (-not $resolvedLauncher.Equals($resolvedCandidate, [System.StringComparison]::OrdinalIgnoreCase)) {
            $launcherHash = Get-ContentHash $launcher
            $candidateHash = Get-ContentHash $candidate
            if (-not $launcherHash -or $launcherHash -ne $candidateHash) {
                return $false
            }
        }

        $runtimeHome = Get-RuntimeHome
        $lockEntry = Get-DirectoryEntry (Join-Path $runtimeHome "runtime\service.lock")
        if (-not $lockEntry -or $lockEntry.PSIsContainer -or
            ($lockEntry.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            return $false
        }

        $generationRoot = Split-Path -Parent (Split-Path -Parent $resolvedCandidate)
        $python = $null
        foreach ($name in @("python.exe", "python3.exe")) {
            $candidatePython = Join-Path $generationRoot "uv\tools\avibe-os\Scripts\$name"
            if (Test-Path -LiteralPath $candidatePython -PathType Leaf) {
                $python = $candidatePython
                break
            }
        }
        if (-not $python) {
            return $false
        }

        $previousPythonPath = $env:PYTHONPATH
        $previousPythonHome = $env:PYTHONHOME
        $previousVirtualEnv = $env:VIRTUAL_ENV
        $previousAvibeHome = $env:AVIBE_HOME
        $previousLastExitCode = $global:LASTEXITCODE
        Push-Location -LiteralPath $runtimeHome -ErrorAction Stop
        try {
            Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
            Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
            Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
            $env:AVIBE_HOME = $runtimeHome
            $probe = Invoke-NativeCommand -FilePath $python -Arguments @(
                "-I", "-B", "-c",
                "import sys; from vibe.runtime import verified_service_running; sys.exit(1) if not verified_service_running() else None; from vibe.restart_supervisor import desktop_restart_plan; sys.exit(0 if desktop_restart_plan(sys.argv[1])[1] is None else 1)",
                $launcher
            )
            return [bool]$probe.Success
        } finally {
            Pop-Location
            if ($null -eq $previousPythonPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $previousPythonPath }
            if ($null -eq $previousPythonHome) { Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousPythonHome }
            if ($null -eq $previousVirtualEnv) { Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue } else { $env:VIRTUAL_ENV = $previousVirtualEnv }
            if ($null -eq $previousAvibeHome) { Remove-Item Env:AVIBE_HOME -ErrorAction SilentlyContinue } else { $env:AVIBE_HOME = $previousAvibeHome }
            $global:LASTEXITCODE = $previousLastExitCode
        }
    } catch {
        return $false
    }
}

function Write-NextSteps {
    $vibeCommand = if ($script:InstalledVibeCommand) { $script:InstalledVibeCommand } else { "vibe" }
    if ($vibeCommand -ne "vibe") {
        $vibeCommand = "& '$([System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($vibeCommand))'"
    }
    $firstStepCommand = if ($vibeCommand -eq "vibe") { "'vibe'" } else { $vibeCommand }
    $serviceRunning = Test-AvibeServiceRunning
    Write-Host ""
    Write-Host "Installation complete!" -ForegroundColor Green
    if ($serviceRunning) {
        Write-Host ""
        $restart = "'vibe restart'"
        if ($vibeCommand -ne "vibe" -or $env:AVIBE_HOME -or -not $script:OriginalVibe -or $script:OriginalVibe.CommandType -ne 'Application' -or
            $script:OriginalVibe.Path -ne $script:ActivatedLauncher) {
            $launcher = [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($script:ActivatedLauncher)
            $restart = "& '$launcher' restart"
            if ($env:AVIBE_HOME) {
                $selectedHome = [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent((Get-RuntimeHome))
                $restart = "`$env:AVIBE_HOME = '$selectedHome'; $restart"
            }
        }
        Write-Warning "Avibe is still running. Run $restart to switch to the newly installed version. This restarts Avibe once and briefly interrupts your tasks."
    } else {
        Write-Host ""
        Write-Host "Next steps:" -ForegroundColor Blue
        Write-Host "  1. Run $firstStepCommand to start the setup wizard"
        Write-Host "  2. Configure your Slack app tokens in the web UI"
        Write-Host "  3. Enable channels and start chatting with AI agents"
    }
    Write-Host ""
    Write-Host "Quick commands:" -ForegroundColor Blue
    Write-Host "  $vibeCommand          - Start Avibe (service + web UI)"
    Write-Host "  $vibeCommand status   - Check service status"
    Write-Host "  $vibeCommand stop     - Stop all services"
    Write-Host "  $vibeCommand doctor   - Run diagnostics"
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
# uninstaller's own process tree never counts. Return the process record
# instead of a match string when a possible worker's paths are unreadable.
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
            [pscustomobject]@{ Id = [int]$_.ProcessId; Parent = [int]$_.ParentProcessId; Row = $_ }
        })
    } catch {
        $processes = @()
    }
    if ($processes.Count -eq 0) {
        throw "no process list is available"
    }
    $byId = @{}
    foreach ($process in $processes) { $byId[$process.Id] = $process }
    # Windows recycles PIDs. A dead ancestor's PID may now belong to the
    # very worker we must find. Break stale links before walking either way.
    foreach ($process in $processes) {
        $parent = $byId[$process.Parent]
        if ($parent -and (-not $parent.Row.CreationDate -or -not $process.Row.CreationDate -or
            $parent.Row.CreationDate.ToUniversalTime() -gt $process.Row.CreationDate.ToUniversalTime())) {
            $process.Parent = 0
        }
    }
    $own = @{}
    for ($id = $PID; $id -and $byId.ContainsKey($id) -and -not $own.ContainsKey($id); $id = $byId[$id].Parent) {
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
        $row = $process.Row
        $text = "$($row.ExecutablePath) $($row.CommandLine) "
        if (-not $text.Trim()) {
            # Protected system processes routinely omit both fields. Check
            # ownership only for names that could be running the installation.
            if ($row.Name -notmatch '^pythonw?[0-9.]*\.exe$' -and $row.Name -notin @(
                'vibe.exe', 'vibe-remote.exe', 'avibe.exe', 'avibe-desktop.exe', 'avault.exe', 'uv.exe', 'uvx.exe',
                'node.exe', 'esbuild.exe', 'opencode.exe', 'cloudflared.exe', 'claude.exe', 'codex.exe',
                'cmd.exe', 'powershell.exe', 'pwsh.exe'
            )) {
                continue
            }
            try {
                $owner = Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid -ErrorAction Stop
            } catch {
                $owner = $null
            }
            # Only a known different owner rules the worker out.
            if (-not $owner -or $owner.ReturnValue -ne 0 -or !$owner.Sid -or
                $owner.Sid -eq [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
                $process
            }
            continue
        }
        foreach ($needle in $needles) {
            $at = $text.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase)
            $found = $false
            while ($at -ge 0 -and -not $found) {
                $found = $text[$at + $needle.Length] -in @([char]'\', [char]'/', [char]'"', [char]' ')
                $at = $text.IndexOf($needle, $at + 1, [System.StringComparison]::OrdinalIgnoreCase)
            }
            if ($found) {
                "$($process.Id) $($text.Trim())"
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
    # Wait for children to exit. One incomplete snapshot must not authorize
    # deletion, even when the first clear look is the last scheduled check.
    $clear = $false
    for ($attempt = 1; ; $attempt++) {
        try {
            $running = @(Get-BlockingProcesses -Paths $doomed)
        } catch {
            Write-Warning "No process list is available here, so the uninstall cannot confirm that nothing still uses what it deletes. Nothing was removed."
            return 1
        }
        if ($running.Count -eq 0) {
            if ($clear) { break }
            $clear = $true
        } else {
            if ($attempt -ge 6) { break }
            $clear = $false
        }
        Start-Sleep -Seconds 1
    }
    $unreadable = @($running | Where-Object { $_ -isnot [string] })
    if ($unreadable.Count) {
        Write-Warning "The uninstall cannot confirm that nothing still uses what it deletes. Nothing was removed."
        foreach ($item in $unreadable) { Write-Host "  pid $($item.Id) $($item.Row.Name)" }
        $running = @($running | Where-Object { $_ -is [string] })
        if (-not $running.Count) {
            Write-Host "  Stop them, then run the uninstall again."
            return 1
        }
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

    $stableBin = Get-StableBinDirectory
    $stableLauncherPath = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($stableBin, "vibe.exe"))
    $removedStableLauncher = $false
    foreach ($launcher in $launchers) {
        if ([System.IO.Path]::GetFullPath($launcher).Equals($stableLauncherPath, [System.StringComparison]::OrdinalIgnoreCase) -and
            -not (Get-DirectoryEntry $launcher)) {
            $removedStableLauncher = $true
            break
        }
    }
    if ($removedStableLauncher) {
        $userPathEntry = Read-RegistryPathEntry -Scope "User"
        if ($userPathEntry.Readable -and (Test-RawPathContainsDirectory `
            -RawPath $userPathEntry.RawValue `
            -TargetDirectory $stableBin `
            -ExpandEnvironment:($userPathEntry.Kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString))) {
            Write-Info "Kept $stableBin in your User Path because other tools (such as uv) may share that directory."
        }
    }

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

    # Install avibe-os
    Install-Vibe
    
    # Verify
    Test-Installation

    # Prepare runtime dependencies for this platform (Show Runtime defers until
    # first use when no usable Node.js is installed). Warning-only so network
    # issues never break avibe.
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
