param(
    [Parameter(Mandatory)][string] $ReleaseTag,
    [string] $InstallerPath = '',
    [string] $ResultPath = '',
    [ValidateSet('auto', 'stage2_gate', 'rc8_no_ask', 'rehearsal')][string] $Mode = 'auto'
)
# Hosted Windows CLI-to-Desktop Runtime take-over rehearsal, Stage 2 signed-exe UIA gate,
# and published-exe rc8 no-ask proof.
# Runs on a $0 GitHub-hosted windows-latest runner with contents: read and zero secrets.
# Emits strictly closed-field JSON evidence (no screenshots, no raw logs, nothing from home).
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Remove-PreexistingResultPath([string]$TargetPath) {
    if ([string]::IsNullOrWhiteSpace($TargetPath)) {
        throw 'result_path_empty'
    }
    if (-not [System.IO.Path]::IsPathRooted($TargetPath) -or -not [System.IO.Path]::IsPathFullyQualified($TargetPath)) {
        throw 'result_path_must_be_absolute'
    }
    if (Test-Path -LiteralPath $TargetPath) {
        Remove-Item -LiteralPath $TargetPath -Force
    }
    if (Test-Path -LiteralPath $TargetPath) {
        throw 'preexisting_result_path_cannot_be_removed'
    }
}

# Remove any pre-existing ResultPath as the very first action (before runner/tag/tool checks)
# so no non-zero exit path can ever leave a stale result file behind.
if (-not [string]::IsNullOrWhiteSpace($ResultPath)) {
    Remove-PreexistingResultPath $ResultPath
}

# Pop GitHub tokens immediately so no child process (uv, pwsh, cmd, powershell, Avibe) inherits them.
Remove-Item Env:GITHUB_TOKEN, Env:GH_TOKEN -ErrorAction SilentlyContinue

if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_OS -ne 'Windows' -or $env:GITHUB_REPOSITORY -ne 'avibe-bot/avibe') {
    throw 'Hosted Avibe Windows Actions only'
}

if ($ReleaseTag -notmatch '^(?:v|gh-v)([0-9]+\.[0-9]+\.[0-9]+)(?:rc([0-9]+))?$') {
    throw "Unsupported release tag format: $ReleaseTag"
}
$baseVer = $Matches[1]
$rcNum = if ($Matches.ContainsKey(2)) { $Matches[2] } else { $null }
$desktopVer = if ($rcNum) { "$baseVer-rc.$rcNum" } else { $baseVer }
$packageVer = if ($rcNum) { "${baseVer}rc${rcNum}" } else { $baseVer }

$effectiveMode = $Mode
if ($effectiveMode -eq 'auto') {
    $effectiveMode = if (-not [string]::IsNullOrWhiteSpace($InstallerPath) -or -not [string]::IsNullOrWhiteSpace($ResultPath)) {
        'stage2_gate'
    } else {
        'rehearsal'
    }
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$root = Join-Path $env:RUNNER_TEMP ('win-takeover-rehearsal-' + [guid]::NewGuid().ToString('N'))
$wheelDir = Join-Path $root 'wheel'
$desktopInstallDir = Join-Path $root 'desktop-install'
$uiaHome = Join-Path $root 'uia-home'
$isoProfile = Join-Path $root 'isolated-profile'
$isoLocalAppData = Join-Path $isoProfile 'AppData\Local'
$isoAppData = Join-Path $isoProfile 'AppData\Roaming'
$isoTemp = Join-Path $isoLocalAppData 'Temp'
$isoBin = Join-Path $isoProfile '.local\bin'
$isoHome = Join-Path $isoProfile '.avibe'
$outPath = if (-not [string]::IsNullOrWhiteSpace($ResultPath)) {
    $ResultPath
} else {
    Join-Path $env:RUNNER_TEMP 'windows-takeover-rehearsal.json'
}

New-Item -ItemType Directory -Path $wheelDir, (Join-Path $uiaHome 'config'), $isoLocalAppData, $isoAppData, $isoTemp, $isoBin -Force | Out-Null

$expectedWinStopMsg = 'This Avibe is managed by the Avibe desktop app. Stop it from the Avibe icon in the system tray. Nothing was changed.'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$desktopProc = $null
$bundledPython = $null
$uiaBundledPython = $null
$origUserProfile = $env:USERPROFILE
$origHomeDrive = $env:HOMEDRIVE
$origHomePath = $env:HOMEPATH
$origLocalAppData = $env:LOCALAPPDATA
$origAppData = $env:APPDATA
$origAvibeHome = $env:AVIBE_HOME
$origToolBin = $env:UV_TOOL_BIN_DIR
$origRustupHome = $env:RUSTUP_HOME
$origCargoHome = $env:CARGO_HOME
$origPath = $env:Path
$appLocalDataDir = Join-Path $origLocalAppData 'bot.avibe.desktop'
$ps51 = (Get-Command powershell.exe -ErrorAction Stop).Source
$pwshExe = (Get-Command pwsh.exe -ErrorAction Stop).Source

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, $utf8NoBom)
}

function Lookup-Dotted($Obj, [string]$Dotted) {
    $cur = $Obj
    foreach ($seg in $Dotted.Split('.')) {
        if ($null -eq $cur -or -not ($cur.PSObject.Properties.Name -contains $seg)) {
            throw "missing_i18n_key_$($Dotted.Replace('.', '_'))"
        }
        $cur = $cur.$seg
    }
    if (-not ($cur -is [string]) -or [string]::IsNullOrWhiteSpace($cur)) {
        throw "empty_i18n_key_$($Dotted.Replace('.', '_'))"
    }
    return $cur.Trim()
}

function Load-I18nContract() {
    $en = [System.IO.File]::ReadAllText((Join-Path $repoRoot 'ui\src\i18n\en.json'), [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    $zh = [System.IO.File]::ReadAllText((Join-Path $repoRoot 'ui\src\i18n\zh.json'), [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    $forbiddenKeys = @(
        'desktopTakeover.dialog.title',
        'desktopTakeover.dialog.accept',
        'desktopTakeover.dialog.decline',
        'desktopTakeover.dialog.bodyFirst',
        'desktopTakeover.settings.title',
        'desktopTakeover.settings.action',
        'desktopTakeover.settings.managedDescription'
    )
    $forbidden = New-Object 'System.Collections.Generic.List[string]'
    foreach ($cat in @($en, $zh)) {
        foreach ($k in $forbiddenKeys) {
            $v = Lookup-Dotted $cat $k
            if (-not $forbidden.Contains($v)) {
                $forbidden.Add($v)
            }
        }
    }
    return [ordered]@{
        dialog_title = Lookup-Dotted $en 'desktopTakeover.dialog.title'
        dialog_accept = Lookup-Dotted $en 'desktopTakeover.dialog.accept'
        dialog_decline = Lookup-Dotted $en 'desktopTakeover.dialog.decline'
        dialog_close = Lookup-Dotted $en 'desktopTakeover.dialog.close'
        dialog_failed_restored = Lookup-Dotted $en 'desktopTakeover.dialog.failedRestoredWindows'
        settings_title = Lookup-Dotted $en 'desktopTakeover.settings.title'
        settings_action = Lookup-Dotted $en 'desktopTakeover.settings.action'
        settings_managed_description = Lookup-Dotted $en 'desktopTakeover.settings.managedDescription'
        settings_general_subtitle = Lookup-Dotted $en 'settings.general.subtitle'
        settings_general_language = Lookup-Dotted $en 'settings.general.languageTitle'
        settings_general_appearance = Lookup-Dotted $en 'settings.general.appearanceTitle'
        open_settings_label = Lookup-Dotted $en 'appShell.openControlPanel'
        forbidden_takeover_labels = @($forbidden.ToArray())
    }
}

function Write-TextListFile([string]$Name, [string[]]$Items) {
    $p = Join-Path $root ($Name + '.json')
    $json = ConvertTo-Json -InputObject @($Items) -Depth 4
    Write-Utf8NoBom $p ($json + "`n")
    return $p
}

function Invoke-UiaHelper([int]$TargetPid, [string]$Action, [hashtable]$Extra = @{}) {
    $outFile = Join-Path $root ('uia-' + [guid]::NewGuid().ToString('N') + '.json')
    $uiaArgs = @(
        '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
        '-File', (Join-Path $PSScriptRoot 'windows_uia_helper.ps1'),
        '-TargetPid', [string]$TargetPid,
        '-Action', $Action,
        '-OutputPath', $outFile
    )
    foreach ($k in $Extra.Keys) {
        $v = $Extra[$k]
        if ($v -is [bool]) {
            if ($v) { $uiaArgs += "-$k" }
        } elseif ($null -ne $v -and -not [string]::IsNullOrWhiteSpace([string]$v)) {
            $uiaArgs += "-$k"
            $uiaArgs += [string]$v
        }
    }
    & $ps51 @uiaArgs *> $null
    $code = $LASTEXITCODE
    $parsed = $null
    if (Test-Path -LiteralPath $outFile -PathType Leaf) {
        $parsed = [System.IO.File]::ReadAllText($outFile, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    }
    return @{ exit = $code; data = $parsed }
}

function Test-HealthOk([string]$Origin) {
    try {
        $h = Invoke-RestMethod -Uri "$Origin/health" -TimeoutSec 3 -MaximumRedirection 0
        return ($null -ne $h -and $h.status -eq 'ok')
    } catch {
        return $false
    }
}

function Wait-Health([string]$Origin, [int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if (Test-HealthOk $Origin) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Wait-HealthDown([string]$Origin, [int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $null = Invoke-RestMethod -Uri "$Origin/health" -TimeoutSec 2 -MaximumRedirection 0
        } catch {
            return $true
        }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Get-ReadyJson([string]$Origin) {
    try {
        return Invoke-RestMethod -Uri "$Origin/ready" -TimeoutSec 3 -MaximumRedirection 0
    } catch {
        return $null
    }
}

function Get-VersionJson([string]$Origin) {
    try {
        return Invoke-RestMethod -Uri "$Origin/api/version" -TimeoutSec 3 -MaximumRedirection 0
    } catch {
        return $null
    }
}

function Get-JsonProp($Obj, [string]$Name) {
    if ($null -eq $Obj) { return $null }
    if ($Obj.PSObject.Properties.Name -contains $Name) { return $Obj.$Name }
    return $null
}

function Read-PidFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $raw = ([System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)).Trim()
    if ($raw -match '^[1-9][0-9]*$') { return [int]$raw }
    return $null
}

function Test-PidAlive($PidVal) {
    if ($null -eq $PidVal) { return $false }
    try {
        $p = Get-Process -Id ([int]$PidVal) -ErrorAction Stop
        return ($null -ne $p -and -not $p.HasExited)
    } catch {
        return $false
    }
}

# The Desktop (Tauri app_local_data_dir) keeps desktop-migration.json, current-runtime.json and
# its extracted Runtime under the LocalApplicationData known folder plus its bundle identifier.
# Windows resolves that folder from the environment a process starts with, USERPROFILE
# included, so ask a fresh process started as the Desktop is: with this process's environment.
function Resolve-DesktopAppLocalDataDir() {
    $res = Run-Captured $pwshExe @(
        '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
        '[Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)'
    ) @{} 60
    $base = ([string]$res.stdout).Trim()
    if ($res.exit -ne 0 -or [string]::IsNullOrWhiteSpace($base) -or $base.Contains("`n") -or
        -not [System.IO.Path]::IsPathFullyQualified($base)) {
        throw 'desktop_app_local_data_unresolved'
    }
    return Join-Path $base 'bot.avibe.desktop'
}

function Get-LongPath([string]$Path) {
    if (-not ('AvibeGateLongPath' -as [type])) {
        Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using System.Text;
public static class AvibeGateLongPath {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetLongPathNameW(string shortPath, StringBuilder longPath, uint size);
    public static string Expand(string path) {
        StringBuilder sb = new StringBuilder(32768);
        uint n = GetLongPathNameW(path, sb, (uint)sb.Capacity);
        return (n == 0 || n >= sb.Capacity) ? null : sb.ToString();
    }
}
'@
    }
    return [AvibeGateLongPath]::Expand($Path)
}

# One spelling per existing directory: no \\?\ prefix, full, 8.3 names expanded on Windows,
# no trailing separator.
function Get-ComparablePath([string]$Path) {
    $p = $Path
    if ($p.StartsWith('\\?\UNC\', [System.StringComparison]::Ordinal)) {
        $p = '\\' + $p.Substring(8)
    } elseif ($p.StartsWith('\\?\', [System.StringComparison]::Ordinal)) {
        $p = $p.Substring(4)
    }
    $p = [System.IO.Path]::GetFullPath($p)
    if ([System.IO.Path]::DirectorySeparatorChar -eq '\' -and $p.Contains('~')) {
        $long = Get-LongPath $p
        if ($long) { $p = [System.IO.Path]::GetFullPath($long) }
    }
    return $p.TrimEnd('\', '/')
}

function Test-PathInside([string]$Child, [string]$Parent) {
    $sep = [string][System.IO.Path]::DirectorySeparatorChar
    return (Get-ComparablePath $Child).StartsWith((Get-ComparablePath $Parent) + $sep, [System.StringComparison]::OrdinalIgnoreCase)
}

# Creates the Desktop's app-data directory for the gate's isolated profile and returns it.
# The answer must lie inside that gate-owned profile and hold no Desktop state yet, so the
# runner's own app data is never touched; LOCALAPPDATA is then aligned with it as on a real
# machine (vibe.cmd reads %LOCALAPPDATA%) and the answer must hold once aligned. Automatic
# updates start off.
function Initialize-IsolatedDesktopAppData([string]$ProfileDir) {
    $dir = Resolve-DesktopAppLocalDataDir
    $base = Split-Path -Parent $dir
    if (-not (Test-Path -LiteralPath $base -PathType Container) -or -not (Test-PathInside $base $ProfileDir)) {
        throw 'desktop_app_local_data_outside_profile'
    }
    if (Test-Path -LiteralPath $dir) { throw 'desktop_app_local_data_preexisting' }
    $env:LOCALAPPDATA = $base
    if ((Resolve-DesktopAppLocalDataDir) -cne $dir) { throw 'desktop_app_local_data_unstable' }
    New-Item -ItemType Directory -Path $dir | Out-Null
    Write-Utf8NoBom (Join-Path $dir 'update-auto.json') "{`"enabled`":false}`n"
    return $dir
}

function Test-WindowsRunAutostartPresent {
    foreach ($runKey in @(
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run',
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run'
    )) {
        try {
            $props = Get-ItemProperty -LiteralPath $runKey -Name 'Avibe' -ErrorAction Stop
            if ($null -ne $props -and $null -ne $props.Avibe) {
                return $true
            }
        } catch {
        }
    }
    return $false
}

function Read-HomeMigrationRecord([string]$StatePath, [string]$HomePath) {
    if (-not (Test-Path -LiteralPath $StatePath -PathType Leaf)) { return $null }
    $doc = [System.IO.File]::ReadAllText($StatePath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    $homes = Get-JsonProp $doc 'homes'
    if ($null -eq $homes) { return $null }
    $targetNorm = ([System.IO.Path]::GetFullPath($HomePath)).TrimEnd('\').ToLowerInvariant()
    foreach ($prop in $homes.PSObject.Properties) {
        $kNorm = ([System.IO.Path]::GetFullPath([string]$prop.Name)).TrimEnd('\').ToLowerInvariant()
        if ($kNorm -eq $targetNorm) { return $prop.Value }
    }
    return $null
}

function Stop-DesktopProcess($Proc, [switch]$RequireExit) {
    if ($null -eq $Proc) {
        if ($RequireExit) { throw 'desktop_shell_handle_missing_before_tray_stop' }
        return
    }
    $exited = $false
    try {
        $Proc.Refresh()
        if ($Proc.HasExited) {
            $exited = $true
        } else {
            try { $null = $Proc.CloseMainWindow() } catch { }
            if ($Proc.WaitForExit(5000)) {
                $exited = $true
            } else {
                try { $Proc.Kill() } catch { }
                if ($Proc.WaitForExit(5000)) {
                    $exited = $true
                }
            }
        }
        if (-not $exited) {
            try {
                $Proc.Refresh()
                $exited = [bool]$Proc.HasExited
            } catch { }
        }
    } catch {
        try {
            $exited = -not (Test-PidAlive ([int]$Proc.Id))
        } catch {
            $exited = $false
        }
    }
    if ($RequireExit -and -not $exited) {
        throw 'desktop_shell_did_not_exit_before_tray_stop'
    }
}

function Invoke-AuthorizedManagedStopCheck {
    param(
        $DesktopProc,
        [int]$LiveSvcPid,
        [int]$LiveUiPid,
        [string]$Origin,
        [string]$BundledPython,
        [string]$RuntimeId,
        [string]$IsoHome,
        [string]$ExtractedSlot
    )
    if ($null -eq $DesktopProc) { throw 'desktop_shell_handle_missing_before_tray_stop' }
    Stop-DesktopProcess $DesktopProc -RequireExit
    # Assert live /health, matching /ready desktop_runtime_id, and both managed PID files +
    # live PIDs immediately BEFORE invoking the authorized `--expect-runtime-id` stop so
    # exit 0 cannot pass on an already-dead or mismatched service.
    if (-not (Test-HealthOk $Origin)) { throw 'service_not_healthy_before_tray_stop' }
    $readyBefore = Get-ReadyJson $Origin
    if ($null -eq $readyBefore -or
        (Get-JsonProp $readyBefore 'ready') -ne $true -or
        (Get-JsonProp $readyBefore 'desktop_runtime_id') -cne $RuntimeId) {
        throw 'ready_runtime_id_mismatch_before_tray_stop'
    }
    $runtimeDir = Join-Path $IsoHome 'runtime'
    $curSvcPid = Read-PidFile (Join-Path $runtimeDir 'vibe.pid')
    $curUiPid = Read-PidFile (Join-Path $runtimeDir 'vibe-ui.pid')
    if ($LiveSvcPid -le 0 -or $LiveUiPid -le 0 -or
        $curSvcPid -ne $LiveSvcPid -or $curUiPid -ne $LiveUiPid -or
        -not (Test-PidAlive $LiveSvcPid) -or -not (Test-PidAlive $LiveUiPid)) {
        throw 'managed_pids_not_alive_before_tray_stop'
    }
    $trayStopRes = Run-Captured $BundledPython @('-I', '-B', '-m', 'vibe', 'stop', '--expect-runtime-id', $RuntimeId) @{
        AVIBE_HOME = $IsoHome
        AVIBE_DESKTOP_SHELL = '1'
        AVIBE_DESKTOP_MANAGED_RUNTIME = '1'
        AVIBE_DESKTOP_RUNTIME_ID = $RuntimeId
        AVIBE_DESKTOP_RUNTIME_ROOT = $ExtractedSlot
    } 60
    if ($null -eq $trayStopRes -or $trayStopRes.exit -ne 0) { throw 'authorized_tray_stop_failed' }
    if (-not (Wait-HealthDown $Origin 30)) { throw 'service_still_healthy_after_tray_stop' }
    $pidWaitDeadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $pidWaitDeadline) {
        if (-not (Test-PidAlive $LiveSvcPid) -and -not (Test-PidAlive $LiveUiPid)) { break }
        Start-Sleep -Milliseconds 500
    }
    if ((Test-PidAlive $LiveSvcPid) -or (Test-PidAlive $LiveUiPid)) {
        throw 'managed_pids_still_alive_after_tray_stop'
    }
    return $true
}

function Run-NoPipe([string]$File, [string[]]$Arguments, [int]$TimeoutSec = 120) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $File
    $psi.WorkingDirectory = $repoRoot
    $psi.UseShellExecute = $false
    foreach ($a in $Arguments) { $psi.ArgumentList.Add($a) }
    $p = [Diagnostics.Process]::Start($psi)
    if (-not $p.WaitForExit($TimeoutSec * 1000)) {
        try { $p.Kill() } catch { }
        throw 'command_timeout'
    }
    return $p.ExitCode
}

function Run-Captured([string]$File, [string[]]$Arguments, [hashtable]$EnvOverrides = @{}, [int]$TimeoutSec = 240) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $File
    $psi.WorkingDirectory = $repoRoot
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    foreach ($a in $Arguments) { $psi.ArgumentList.Add($a) }
    foreach ($k in $EnvOverrides.Keys) {
        if ($null -eq $EnvOverrides[$k]) {
            $psi.Environment.Remove($k) | Out-Null
        } else {
            $psi.Environment[$k] = [string]$EnvOverrides[$k]
        }
    }
    $p = [Diagnostics.Process]::Start($psi)
    $stdoutTask = $p.StandardOutput.ReadToEndAsync()
    $stderrTask = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutSec * 1000)) {
        try { $p.Kill() } catch { }
        throw 'command_timeout'
    }
    return @{
        exit = $p.ExitCode
        stdout = $stdoutTask.GetAwaiter().GetResult()
        stderr = $stderrTask.GetAwaiter().GetResult()
    }
}

function Build-CommitWheel() {
    Push-Location $repoRoot
    try {
        $constraintsFile = Join-Path $repoRoot 'vibe\dependency_constraints.txt'
        $constraintsText = [System.IO.File]::ReadAllText($constraintsFile).Replace("`r`n", "`n")
        [System.IO.File]::WriteAllText($constraintsFile, $constraintsText, $utf8NoBom)

        & uv run --no-project python scripts/prepare_local_show_runtime_manifest.py *> $null
        if ($LASTEXITCODE -ne 0) { throw "show_runtime_manifest_failed_$LASTEXITCODE" }
        $env:SETUPTOOLS_SCM_PRETEND_VERSION = $packageVer
        try {
            & uv build --wheel --out-dir $wheelDir *> $null
            if ($LASTEXITCODE -ne 0) { throw "wheel_build_failed_$LASTEXITCODE" }
        } finally {
            Remove-Item Env:SETUPTOOLS_SCM_PRETEND_VERSION -ErrorAction SilentlyContinue
        }
    } finally {
        Pop-Location
    }
    $wheels = @(Get-ChildItem -LiteralPath $wheelDir -Filter '*.whl')
    if ($wheels.Count -ne 1) { throw 'expected_single_built_wheel' }
    return $wheels[0].FullName
}

function New-PrivateAclDirectory([string]$DirPath) {
    if (Test-Path -LiteralPath $DirPath) {
        Remove-Item -LiteralPath $DirPath -Recurse -Force
    }
    New-Item -ItemType Directory -Path $DirPath -Force | Out-Null
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ([string]::IsNullOrWhiteSpace($sid)) { throw 'current_user_sid_unavailable' }
    $aclRes = Run-Captured 'icacls.exe' @($DirPath, '/inheritance:r', '/grant:r', "*${sid}:(OI)(CI)F") @{} 30
    if ($aclRes.exit -ne 0) { throw 'private_dir_acl_failed' }
}

function Assert-InstallerHashesMatch([string]$StagedPath, [string]$SourcePath, [string]$ExpectedSha256) {
    if ($ExpectedSha256 -cnotmatch '^[0-9a-f]{64}$') { throw 'invalid_expected_sha256' }
    if (-not (Test-Path -LiteralPath $StagedPath -PathType Leaf)) { throw 'staged_installer_missing' }
    $stagedNow = (Get-FileHash -LiteralPath $StagedPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($stagedNow -cne $ExpectedSha256) { throw 'staged_installer_sha256_drifted' }
    if (-not [string]::IsNullOrWhiteSpace($SourcePath)) {
        if (-not (Test-Path -LiteralPath $SourcePath -PathType Leaf)) { throw 'source_installer_missing' }
        $sourceNow = (Get-FileHash -LiteralPath $SourcePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($sourceNow -cne $ExpectedSha256) { throw 'source_installer_sha256_drifted' }
    }
}

function Verify-Stage2ResultJson([string]$JsonText, [string]$ExpectedTag, [string]$ExpectedSha256) {
    $parsed = $JsonText | ConvertFrom-Json
    $topKeys = @($parsed.PSObject.Properties.Name | Sort-Object)
    $expectedTopKeys = @('rows', 'sha256', 'tag')
    if ($topKeys.Count -ne 3 -or ([string]::Join(',', $topKeys) -cne [string]::Join(',', $expectedTopKeys))) {
        throw 'result_json_unexpected_top_keys'
    }
    if ([string]$parsed.tag -cne $ExpectedTag) { throw 'result_json_tag_mismatch' }
    if ([string]$parsed.sha256 -cne $ExpectedSha256) { throw 'result_json_sha256_mismatch' }
    $rowKeys = @($parsed.rows.PSObject.Properties.Name | Sort-Object)
    $expectedRowKeys = @(
        'ask_once',
        'failed_completion_keeps_script_running',
        'not_now_ends',
        'stop_system_tray',
        'uninstall_keeps_desktop_running',
        'yes_cmd_and_powershell'
    )
    if ($rowKeys.Count -ne 6 -or ([string]::Join(',', $rowKeys) -cne [string]::Join(',', $expectedRowKeys))) {
        throw 'result_json_unexpected_row_keys'
    }
    foreach ($rk in $expectedRowKeys) {
        $val = $parsed.rows.$rk
        if (-not ($val -is [bool]) -or $val -ne $true) {
            throw 'result_json_row_not_true'
        }
    }
}

function Write-VerifiedStage2Result([string]$TargetPath, [string]$ExpectedTag, [string]$ExpectedSha256, [string]$StagedPath, [string]$SourcePath) {
    Assert-InstallerHashesMatch $StagedPath $SourcePath $ExpectedSha256
    $parent = Split-Path -Parent $TargetPath
    if (-not [string]::IsNullOrWhiteSpace($parent) -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $leaf = Split-Path -Leaf $TargetPath
    $tmpDir = if ($parent) { $parent } else { '.' }
    $tmpPath = Join-Path $tmpDir ('.' + $leaf + '.tmp-' + [guid]::NewGuid().ToString('N'))
    $payload = [ordered]@{
        tag = $ExpectedTag
        sha256 = $ExpectedSha256
        rows = [ordered]@{
            ask_once = $true
            yes_cmd_and_powershell = $true
            not_now_ends = $true
            failed_completion_keeps_script_running = $true
            stop_system_tray = $true
            uninstall_keeps_desktop_running = $true
        }
    }
    $exactJson = ($payload | ConvertTo-Json -Depth 4 -Compress)
    try {
        [System.IO.File]::WriteAllText($tmpPath, ($exactJson + "`n"), (New-Object System.Text.UTF8Encoding($false)))
        $readback = [System.IO.File]::ReadAllText($tmpPath, [System.Text.Encoding]::UTF8)
        Verify-Stage2ResultJson $readback $ExpectedTag $ExpectedSha256
        if (Test-Path -LiteralPath $TargetPath) {
            throw 'result_path_appeared_concurrently'
        }
        [System.IO.File]::Move($tmpPath, $TargetPath)
        if (-not (Test-Path -LiteralPath $TargetPath -PathType Leaf)) {
            throw 'result_path_missing_after_rename'
        }
        return $exactJson
    } catch {
        if (Test-Path -LiteralPath $tmpPath) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $TargetPath) {
            Remove-Item -LiteralPath $TargetPath -Force -ErrorAction SilentlyContinue
        }
        throw
    }
}

function Resolve-And-Install-SignedDesktop([string]$LocalInstallerPath) {
    # Stage the installer into a private, ACL-restricted directory under our own
    # control BEFORE hashing, Authenticode verification, and execution (prevents TOCTOU).
    $privateExeDir = Join-Path $root 'private-installer'
    New-PrivateAclDirectory $privateExeDir
    $stagedExePath = Join-Path $privateExeDir 'Avibe-signed-staged.exe'
    $sourceExePath = ''

    if (-not [string]::IsNullOrWhiteSpace($LocalInstallerPath)) {
        if (-not (Test-Path -LiteralPath $LocalInstallerPath -PathType Leaf)) {
            throw 'installer_path_missing'
        }
        $sourceExePath = (Resolve-Path -LiteralPath $LocalInstallerPath).Path
        Copy-Item -LiteralPath $sourceExePath -Destination $stagedExePath -Force
        $sourceShaAtCopy = (Get-FileHash -LiteralPath $sourceExePath -Algorithm SHA256).Hash.ToLowerInvariant()
        $sha256 = (Get-FileHash -LiteralPath $stagedExePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($sha256 -cne $sourceShaAtCopy) { throw 'installer_copy_sha256_mismatch' }
    } else {
        $releaseBase = "https://github.com/avibe-bot/avibe/releases/download/$ReleaseTag"
        $exeName = "Avibe_${desktopVer}_x86_64-pc-windows-msvc.exe"
        $sumsName = "Avibe_${desktopVer}_x86_64-pc-windows-msvc.SHA256SUMS"
        $sumsPath = Join-Path $privateExeDir $sumsName
        Invoke-WebRequest -Uri "$releaseBase/$sumsName" -OutFile $sumsPath -MaximumRedirection 5 -TimeoutSec 60
        Invoke-WebRequest -Uri "$releaseBase/$exeName" -OutFile $stagedExePath -MaximumRedirection 5 -TimeoutSec 180
        $expectedLine = @(Get-Content -LiteralPath $sumsPath | Where-Object { $_ -match ([regex]::Escape($exeName) + '$') })
        if ($expectedLine.Count -ne 1) { throw 'sha256sums_entry_missing' }
        $expectedSha = ($expectedLine[0].Trim() -split '\s+')[0].ToLowerInvariant()
        $sha256 = (Get-FileHash -LiteralPath $stagedExePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($sha256 -cne $expectedSha) { throw 'installer_sha256_mismatch' }
    }

    $sig = Get-AuthenticodeSignature -LiteralPath $stagedExePath
    if ($sig.Status -ne 'Valid') { throw "authenticode_invalid_$($sig.Status)" }

    # Re-hash the staged copy immediately before invoking the installer.
    Assert-InstallerHashesMatch $stagedExePath $sourceExePath $sha256

    $setup = Start-Process -FilePath $stagedExePath -ArgumentList @('/S', "/D=$desktopInstallDir") -Wait -PassThru
    if ($setup.ExitCode -ne 0) { throw "nsis_silent_install_failed_$($setup.ExitCode)" }
    $shellExe = Join-Path $desktopInstallDir 'avibe-desktop.exe'
    $manifestPath = Join-Path $desktopInstallDir 'runtime\runtime-manifest.json'
    if (-not (Test-Path -LiteralPath $shellExe -PathType Leaf) -or -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'desktop_install_layout_missing'
    }
    $manifest = [System.IO.File]::ReadAllText($manifestPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    $slotSubdir = Join-Path $manifest.runtime_version $manifest.archive_sha256.Substring(0, 16)
    $runnerExtractedSlot = Join-Path (Join-Path $appLocalDataDir 'runtime') $slotSubdir
    return [ordered]@{
        exe_path = $stagedExePath
        source_exe_path = $sourceExePath
        sha256 = $sha256
        shell_exe = $shellExe
        manifest_path = $manifestPath
        manifest = $manifest
        slot_subdir = $slotSubdir
        extracted_slot = $runnerExtractedSlot
        bundled_python = Join-Path $runnerExtractedSlot $manifest.python_entrypoint
        runtime_id = [string]$manifest.archive_sha256
    }
}

function Clean-DesktopAppState() {
    foreach ($name in @('desktop-migration.json', 'current-runtime.json', 'trampoline-backups')) {
        $p = Join-Path $appLocalDataDir $name
        if (Test-Path -LiteralPath $p) {
            Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path -LiteralPath $appLocalDataDir -PathType Container)) {
        New-Item -ItemType Directory -Path $appLocalDataDir -Force | Out-Null
    }
    Write-Utf8NoBom (Join-Path $appLocalDataDir 'update-auto.json') "{`"enabled`":false}`n"
}

function Seed-WorkbenchConfig([string]$HomeDir) {
    $cfgDir = Join-Path $HomeDir 'config'
    New-Item -ItemType Directory -Path $cfgDir -Force | Out-Null
    $cfgPath = Join-Path $cfgDir 'config.json'
    $cfg = [ordered]@{
        setup_completed = $true
        platforms = [ordered]@{ enabled = @(); primary = 'avibe' }
        ui = [ordered]@{ setup_host = '127.0.0.1'; setup_port = 5123 }
    }
    Write-Utf8NoBom $cfgPath (($cfg | ConvertTo-Json -Depth 6) + "`n")
}

function Wait-BundledReady($Proc, [string]$Origin, [string]$ExpectedRuntimeId, [int]$TimeoutSec = 180) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $Proc.Refresh()
        if ($Proc.HasExited) { throw "desktop_exited_early_$($Proc.ExitCode)" }
        $r = Get-ReadyJson $Origin
        if ($null -ne $r -and (Get-JsonProp $r 'ready') -eq $true -and (Get-JsonProp $r 'desktop_runtime_id') -eq $ExpectedRuntimeId) {
            if (Wait-Health $Origin 3) { return $true }
        }
        Start-Sleep -Milliseconds 1000
    }
    return $false
}

function Wait-UnmanagedReady([string]$Origin, [int]$TimeoutSec = 90) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $r = Get-ReadyJson $Origin
        $rid = Get-JsonProp $r 'desktop_runtime_id'
        if ($null -ne $r -and (Get-JsonProp $r 'ready') -eq $true -and [string]::IsNullOrWhiteSpace([string]$rid)) {
            if (Wait-Health $Origin 3) { return $true }
        }
        Start-Sleep -Milliseconds 1000
    }
    return $false
}

function Test-VibeVersionFromShell([string]$ShellFile, [string[]]$ShellArgs) {
    $res = Run-Captured $ShellFile $ShellArgs @{ AVIBE_HOME = $null } 60
    if ($res.exit -ne 0) { return $false }
    try {
        $parsed = ($res.stdout.Trim()) | ConvertFrom-Json
        $ver = Get-JsonProp $parsed 'version'
        return ([string]$ver -ceq $packageVer)
    } catch {
        return $false
    }
}

# ===========================================================================
# MODE: stage2_gate (Exact Stage 2 signed-exe UIA pass contract)
# ===========================================================================
if ($effectiveMode -eq 'stage2_gate') {
    if ([string]::IsNullOrWhiteSpace($InstallerPath)) { throw 'stage2_installer_path_required' }
    if ([string]::IsNullOrWhiteSpace($ResultPath)) { throw 'stage2_result_path_required' }
    # Strict pre-run cleanup: refuse to run if a pre-existing ResultPath cannot be removed.
    Remove-PreexistingResultPath $ResultPath

    $rows = [ordered]@{
        ask_once = $false
        yes_cmd_and_powershell = $false
        not_now_ends = $false
        failed_completion_keeps_script_running = $false
        stop_system_tray = $false
        uninstall_keeps_desktop_running = $false
    }
    $installerSha256 = ''
    $stagedExePath = ''
    $sourceExePath = ''
    $runtimeId = ''
    $stableExe = Join-Path $isoBin 'vibe.exe'
    $trampCmd = Join-Path $isoBin 'vibe.cmd'
    $scriptOrigin = 'http://127.0.0.1:5123'
    $failureCode = $null

    try {
        $copy = Load-I18nContract
        $wheelPath = Build-CommitWheel
        $installed = Resolve-And-Install-SignedDesktop $InstallerPath
        $installerSha256 = $installed.sha256
        $stagedExePath = $installed.exe_path
        $sourceExePath = $installed.source_exe_path
        $shellExe = $installed.shell_exe
        $runtimeId = $installed.runtime_id
        # The runner's own app data is never this gate's: nothing below may use it, and the
        # bundled Runtime's slot (and the python finally stops with) exists only once the
        # Desktop's own directory is verified inside the isolated profile.
        $appLocalDataDir = $null
        $installed.extracted_slot = $null
        $installed.bundled_python = $null
        $bundledPython = $null

        # Isolated user profile (USERPROFILE/HOMEDRIVE/HOMEPATH/APPDATA/UV_TOOL_BIN_DIR).
        $isoDrive = [System.IO.Path]::GetPathRoot($isoProfile).TrimEnd('\')
        $isoHomePath = $isoProfile.Substring($isoDrive.Length)
        $env:USERPROFILE = $isoProfile
        $env:HOMEDRIVE = $isoDrive
        $env:HOMEPATH = $isoHomePath
        $env:APPDATA = $isoAppData
        $env:UV_TOOL_BIN_DIR = $isoBin
        $env:AVIBE_HOME = $null
        $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = $null
        $env:Path = "$isoBin;$origPath"

        # Windows resolves FOLDERID_LocalAppData from the inherited USERPROFILE (rc9: the
        # Desktop wrote under the isolated profile while this gate read the runner's
        # LocalAppData), so take the Desktop's own answer, verified inside the profile.
        $appLocalDataDir = Initialize-IsolatedDesktopAppData $isoProfile
        $installed.extracted_slot = Join-Path (Join-Path $appLocalDataDir 'runtime') $installed.slot_subdir
        $installed.bundled_python = Join-Path $installed.extracted_slot $installed.manifest.python_entrypoint
        $bundledPython = $installed.bundled_python

        $installRes = Run-Captured $pwshExe @(
            '-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1')
        ) @{
            AVIBE_HOME = $null
            AVIBE_INSTALL_PACKAGE_SPEC = $wheelPath
            VIBE_INSTALL_SKIP_NODE = '1'
        } 300
        if ($installRes.exit -ne 0 -or -not (Test-Path -LiteralPath $stableExe -PathType Leaf)) {
            throw 'script_install_failed'
        }
        Seed-WorkbenchConfig $isoHome

        $startExit = Run-NoPipe $stableExe @('start', '--no-open-browser') 120
        if ($startExit -ne 0) { throw 'script_vibe_start_failed' }
        $epRes = Run-Captured $stableExe @('desktop', 'endpoint', '--json') @{ AVIBE_HOME = $null } 60
        if ($epRes.exit -ne 0) { throw 'script_endpoint_failed' }
        $scriptOrigin = (($epRes.stdout | ConvertFrom-Json).origin).TrimEnd('/')
        if (-not (Wait-UnmanagedReady $scriptOrigin 60)) { throw 'script_ready_timeout' }

        $initSvcPid = Read-PidFile (Join-Path $isoHome 'runtime\vibe.pid')
        $initUiPid = Read-PidFile (Join-Path $isoHome 'runtime\vibe-ui.pid')
        if ($null -eq $initSvcPid -or $null -eq $initUiPid) { throw 'script_pids_missing' }

        # Pre-write UIA text list files (loaded from ui/src/i18n/en.json).
        $askExpectedFile = Write-TextListFile 'ask-expected' @($copy.dialog_title, $copy.dialog_accept, $copy.dialog_decline)
        $askTitleOnlyFile = Write-TextListFile 'ask-title-only' @($copy.dialog_title)
        $settingsGeneralFile = Write-TextListFile 'settings-general' @($copy.settings_general_subtitle, $copy.settings_general_language, $copy.settings_general_appearance)
        $settingsOfferFile = Write-TextListFile 'settings-offer' @($copy.settings_title, $copy.settings_action)
        $failedRestoredFile = Write-TextListFile 'failed-restored' @($copy.dialog_failed_restored)
        $settingsNavRegex = '^(' + [regex]::Escape($copy.open_settings_label) + '|Settings)$'
        $settingsActionRegex = '^' + [regex]::Escape($copy.settings_action) + '$'
        $statePath = Join-Path $appLocalDataDir 'desktop-migration.json'

        # -------------------------------------------------------------------
        # Row 1 + 3: ask_once (initial show + post-decline) & not_now_ends
        # -------------------------------------------------------------------
        $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru
        $askCheck = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ExpectedTextsFile = $askExpectedFile
            WaitForExpected = $true
            TimeoutSec = 45
        }
        if ($askCheck.exit -ne 0) { throw 'ask_dialog_not_shown' }

        $declineClick = Invoke-UiaHelper $desktopProc.Id 'click-migration-action' @{
            MigrationAction = 'decline'
            TimeoutSec = 20
        }
        if ($declineClick.exit -ne 0) { throw 'decline_click_failed' }

        $afterDecline = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ForbiddenTextsFile = $askTitleOnlyFile
            WaitForAbsent = $true
            TimeoutSec = 20
        }
        if ($afterDecline.exit -ne 0) { throw 'ask_dialog_not_closed_after_decline' }

        Start-Sleep -Seconds 2
        $recAfterDecline = Read-HomeMigrationRecord $statePath $isoHome
        if ($null -eq $recAfterDecline -or (Get-JsonProp $recAfterDecline 'offer_dismissed') -ne $true -or
            $null -ne (Get-JsonProp $recAfterDecline 'in_progress') -or $null -ne (Get-JsonProp $recAfterDecline 'migrated_at')) {
            throw 'offer_dismissed_state_invalid'
        }
        if ((Read-PidFile (Join-Path $isoHome 'runtime\vibe.pid')) -ne $initSvcPid -or
            (Read-PidFile (Join-Path $isoHome 'runtime\vibe-ui.pid')) -ne $initUiPid -or
            -not (Test-PidAlive $initSvcPid) -or -not (Test-PidAlive $initUiPid)) {
            throw 'script_service_disturbed_by_decline'
        }

        # Relaunch Desktop -> Ask MUST NOT reappear; Settings > General MUST offer the row.
        Stop-DesktopProcess $desktopProc
        $desktopProc = $null
        Start-Sleep -Seconds 2
        $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru
        Start-Sleep -Seconds 5
        $relaunchAfterDecline = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ForbiddenTextsFile = $askTitleOnlyFile
            HoldSec = 15
            TimeoutSec = 30
        }
        if ($relaunchAfterDecline.exit -ne 0) { throw 'ask_reappeared_after_decline' }

        $openSet1 = Invoke-UiaHelper $desktopProc.Id 'open-settings' @{
            LabelRegex = $settingsNavRegex
            ExpectedTextsFile = $settingsGeneralFile
            TimeoutSec = 30
        }
        if ($openSet1.exit -ne 0) { throw 'settings_general_open_failed_after_decline' }
        $offerRowCheck = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ExpectedTextsFile = $settingsOfferFile
            WaitForExpected = $true
            ScrollToFind = $true
            TimeoutSec = 20
        }
        if ($offerRowCheck.exit -ne 0) { throw 'settings_takeover_row_missing_after_decline' }
        $rows.not_now_ends = $true

        # -------------------------------------------------------------------
        # Row 4: failed_completion_keeps_script_running
        # Host-level directory obstruction at current-runtime.json causes
        # publish_current_runtime_pointer() to fail cleanly at step 10b with
        # zero production test hooks, exercising real rollback -> FailedRestored.
        # -------------------------------------------------------------------
        $runAutostartBeforeFault = Test-WindowsRunAutostartPresent
        $pointerPath = Join-Path $appLocalDataDir 'current-runtime.json'
        if (Test-Path -LiteralPath $pointerPath) {
            Remove-Item -LiteralPath $pointerPath -Recurse -Force
        }
        New-Item -ItemType Directory -Path $pointerPath -Force | Out-Null
        try {
            $reopenClick = Invoke-UiaHelper $desktopProc.Id 'click-button' @{
                LabelRegex = $settingsActionRegex
                ScrollToFind = $true
                TimeoutSec = 20
            }
            if ($reopenClick.exit -ne 0) { throw 'settings_row_click_failed_for_fault' }
            $reopenAsk = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
                ExpectedTextsFile = $askExpectedFile
                WaitForExpected = $true
                TimeoutSec = 20
            }
            if ($reopenAsk.exit -ne 0) { throw 'ask_dialog_not_reopened_for_fault' }
            $faultAccept = Invoke-UiaHelper $desktopProc.Id 'click-migration-action' @{
                MigrationAction = 'accept'
                TimeoutSec = 20
            }
            if ($faultAccept.exit -ne 0) { throw 'fault_accept_click_failed' }

            # Wait for real rollback to finish restoring script service & show failedRestored dialog.
            $failedDialog = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
                ExpectedTextsFile = $failedRestoredFile
                WaitForExpected = $true
                TimeoutSec = 180
            }
            if ($failedDialog.exit -ne 0) { throw 'failed_restored_dialog_not_shown' }
            if (-not (Wait-UnmanagedReady $scriptOrigin 60)) { throw 'script_service_not_running_after_failed_completion' }
            $verAfterFault = Get-VersionJson $scriptOrigin
            if ($null -eq $verAfterFault -or
                (Get-JsonProp $verAfterFault 'managed_by') -eq 'desktop' -or
                (Get-JsonProp $verAfterFault 'current') -cne $packageVer) {
                throw 'unexpected_desktop_managed_after_fault'
            }
            if (-not (Test-Path -LiteralPath $stableExe -PathType Leaf) -or (Test-Path -LiteralPath $trampCmd)) {
                throw 'launcher_not_intact_after_fault'
            }
            $recAfterFault = Read-HomeMigrationRecord $statePath $isoHome
            if ($null -eq $recAfterFault -or $null -ne (Get-JsonProp $recAfterFault 'in_progress') -or $null -ne (Get-JsonProp $recAfterFault 'migrated_at')) {
                throw 'journal_not_cleared_after_fault_rollback'
            }
            if ((Test-WindowsRunAutostartPresent) -ne $runAutostartBeforeFault) {
                throw 'windows_run_autostart_mutated_by_rollback'
            }
            $closeFault = Invoke-UiaHelper $desktopProc.Id 'click-migration-action' @{
                MigrationAction = 'close'
                TimeoutSec = 20
            }
            if ($closeFault.exit -ne 0) { throw 'failed_restored_close_failed' }
            $rows.failed_completion_keeps_script_running = $true
        } finally {
            if (Test-Path -LiteralPath $pointerPath -PathType Container) {
                Remove-Item -LiteralPath $pointerPath -Recurse -Force -ErrorAction SilentlyContinue
            }
        }

        # -------------------------------------------------------------------
        # Row 2 + Row 1 (part 2): yes_cmd_and_powershell + ask_once
        # -------------------------------------------------------------------
        $runAutostartBeforeAccept = Test-WindowsRunAutostartPresent
        $openSet2 = Invoke-UiaHelper $desktopProc.Id 'open-settings' @{
            LabelRegex = $settingsNavRegex
            ExpectedTextsFile = $settingsGeneralFile
            TimeoutSec = 30
        }
        if ($openSet2.exit -ne 0) { throw 'settings_general_open_failed_for_accept' }
        $reopenClick2 = Invoke-UiaHelper $desktopProc.Id 'click-button' @{
            LabelRegex = $settingsActionRegex
            ScrollToFind = $true
            TimeoutSec = 20
        }
        if ($reopenClick2.exit -ne 0) { throw 'settings_row_click_failed_for_accept' }
        $reopenAsk2 = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ExpectedTextsFile = $askExpectedFile
            WaitForExpected = $true
            TimeoutSec = 20
        }
        if ($reopenAsk2.exit -ne 0) { throw 'ask_dialog_not_reopened_for_accept' }
        $acceptClick = Invoke-UiaHelper $desktopProc.Id 'click-migration-action' @{
            MigrationAction = 'accept'
            TimeoutSec = 20
        }
        if ($acceptClick.exit -ne 0) { throw 'accept_click_failed' }

        if (-not (Wait-BundledReady $desktopProc $scriptOrigin $runtimeId 180)) {
            throw 'bundled_runtime_not_ready_after_accept'
        }
        Start-Sleep -Seconds 3
        $verManaged = Get-VersionJson $scriptOrigin
        if ((Get-JsonProp $verManaged 'managed_by') -ne 'desktop' -or (Get-JsonProp $verManaged 'current') -cne $packageVer) {
            throw 'version_not_desktop_managed_after_accept'
        }
        $recAfterAccept = Read-HomeMigrationRecord $statePath $isoHome
        $migratedAt = Get-JsonProp $recAfterAccept 'migrated_at'
        if ([string]::IsNullOrWhiteSpace([string]$migratedAt) -or $null -ne (Get-JsonProp $recAfterAccept 'in_progress')) {
            throw 'migration_state_not_completed_after_accept'
        }
        if ((Get-JsonProp $recAfterAccept 'autostart_was_on') -ne $false -or
            (Get-JsonProp $recAfterAccept 'desktop_autostart_pending') -eq $true -or
            (Test-WindowsRunAutostartPresent) -ne $runAutostartBeforeAccept) {
            throw 'windows_run_autostart_changed_when_script_autostart_off'
        }
        if (-not (Test-Path -LiteralPath $trampCmd -PathType Leaf) -or (Test-Path -LiteralPath $stableExe)) {
            throw 'windows_trampoline_swap_incomplete'
        }

        $cmdVerOk = Test-VibeVersionFromShell 'cmd.exe' @('/D', '/C', 'vibe version --json')
        $pwshVerOk = Test-VibeVersionFromShell $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe version --json; exit $LASTEXITCODE')
        $ps51VerOk = Test-VibeVersionFromShell $ps51 @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe version --json; exit $LASTEXITCODE')
        if (-not ($cmdVerOk -and $pwshVerOk -and $ps51VerOk)) {
            throw 'trampoline_version_failed_in_shell'
        }

        # Relaunch Desktop (leaving bundled Runtime running) -> Ask MUST NOT appear.
        Stop-DesktopProcess $desktopProc
        $desktopProc = $null
        Start-Sleep -Seconds 2
        $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru
        if (-not (Wait-BundledReady $desktopProc $scriptOrigin $runtimeId 90)) {
            throw 'bundled_runtime_not_ready_on_relaunch'
        }
        Start-Sleep -Seconds 4
        $relaunchAfterAccept = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ForbiddenTextsFile = $askTitleOnlyFile
            HoldSec = 15
            TimeoutSec = 30
        }
        if ($relaunchAfterAccept.exit -ne 0) { throw 'ask_reappeared_after_accept' }
        $rows.yes_cmd_and_powershell = $true
        $rows.ask_once = $true

        # -------------------------------------------------------------------
        # Row 5a: stop_system_tray (CLI refusal part — authorized stop verified
        # in Row 5b below AFTER Row 6 proves live-service uninstall survival).
        # -------------------------------------------------------------------
        $liveSvcPid = Read-PidFile (Join-Path $isoHome 'runtime\vibe.pid')
        $liveUiPid = Read-PidFile (Join-Path $isoHome 'runtime\vibe-ui.pid')
        if ($null -eq $liveSvcPid -or $null -eq $liveUiPid -or -not (Test-PidAlive $liveSvcPid) -or -not (Test-PidAlive $liveUiPid)) {
            throw 'managed_service_pids_missing'
        }

        $cmdStop = Run-Captured 'cmd.exe' @('/D', '/C', 'vibe stop') @{ AVIBE_HOME = $null } 60
        $pwshStop = Run-Captured $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe stop; exit $LASTEXITCODE') @{ AVIBE_HOME = $null } 60
        $ps51Stop = Run-Captured $ps51 @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe stop; exit $LASTEXITCODE') @{ AVIBE_HOME = $null } 60
        if ($cmdStop.exit -ne 3 -or -not $cmdStop.stderr.Contains($expectedWinStopMsg) -or
            $pwshStop.exit -ne 3 -or -not $pwshStop.stderr.Contains($expectedWinStopMsg) -or
            $ps51Stop.exit -ne 3 -or -not $ps51Stop.stderr.Contains($expectedWinStopMsg)) {
            throw 'stop_refusal_tray_line_mismatch'
        }
        Start-Sleep -Seconds 1
        $readyAfterStopRefusal = Get-ReadyJson $scriptOrigin
        if ((Read-PidFile (Join-Path $isoHome 'runtime\vibe.pid')) -ne $liveSvcPid -or
            (Read-PidFile (Join-Path $isoHome 'runtime\vibe-ui.pid')) -ne $liveUiPid -or
            -not (Test-PidAlive $liveSvcPid) -or -not (Test-PidAlive $liveUiPid) -or
            (Get-JsonProp $readyAfterStopRefusal 'desktop_runtime_id') -ne $runtimeId) {
            throw 'managed_service_disturbed_by_stop_refusal'
        }
        $cliStopRefusedOk = $true

        # -------------------------------------------------------------------
        # Row 6: uninstall_keeps_desktop_running
        # Run install.ps1 -Uninstall WHILE the live Desktop-managed service is
        # still running (before any tray stop) to prove old install-generation
        # stoppers are never invoked and the live Desktop service keeps serving.
        # -------------------------------------------------------------------
        $uninstallRes = Run-Captured $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1'), '-Uninstall') @{ AVIBE_HOME = $null } 120
        if ($uninstallRes.exit -ne 0) { throw 'install_ps1_uninstall_failed' }
        if (-not (Test-Path -LiteralPath $trampCmd -PathType Leaf)) { throw 'uninstall_removed_desktop_trampoline' }
        if (-not $uninstallRes.stdout.Contains("Avibe Desktop's vibe launcher remains at")) {
            throw 'uninstall_missing_trampoline_notice'
        }
        Start-Sleep -Seconds 2
        $readyAfterUninstall = Get-ReadyJson $scriptOrigin
        if ((Read-PidFile (Join-Path $isoHome 'runtime\vibe.pid')) -ne $liveSvcPid -or
            (Read-PidFile (Join-Path $isoHome 'runtime\vibe-ui.pid')) -ne $liveUiPid -or
            -not (Test-PidAlive $liveSvcPid) -or -not (Test-PidAlive $liveUiPid) -or
            (Get-JsonProp $readyAfterUninstall 'ready') -ne $true -or
            (Get-JsonProp $readyAfterUninstall 'desktop_runtime_id') -ne $runtimeId) {
            throw 'uninstall_stopped_live_desktop_service'
        }
        $rows.uninstall_keeps_desktop_running = $true

        # -------------------------------------------------------------------
        # Row 5b: stop_system_tray (actual authorized managed stop).
        # Close the Desktop shell process first and verify it has EXITED (keeping
        # `$desktopProc` intact for `finally` cleanup), assert live `/health` and
        # both managed PIDs are alive immediately BEFORE the authorized stop, then
        # invoke `--expect-runtime-id` stop and verify exit 0, `/health` down, and
        # both managed PIDs terminated before marking `stop_system_tray = $true`.
        # -------------------------------------------------------------------
        if (-not ($bundledPython -and (Test-Path -LiteralPath $bundledPython -PathType Leaf))) {
            throw 'managed_stop_bundled_python_missing'
        }
        $null = Invoke-AuthorizedManagedStopCheck `
            -DesktopProc $desktopProc `
            -LiveSvcPid $liveSvcPid `
            -LiveUiPid $liveUiPid `
            -Origin $scriptOrigin `
            -BundledPython $bundledPython `
            -RuntimeId $runtimeId `
            -IsoHome $isoHome `
            -ExtractedSlot $installed.extracted_slot
        if ($cliStopRefusedOk) {
            $rows.stop_system_tray = $true
        }
    } catch {
        $msg = $_.Exception.Message
        $failureCode = if ($msg -cmatch '^[a-z][a-z0-9_]{2,79}$') { $msg } else { $_.Exception.GetType().Name }
    } finally {
        Stop-DesktopProcess $desktopProc
        $desktopProc = $null
        try {
            if ($bundledPython -and $runtimeId -and (Test-Path -LiteralPath $bundledPython -PathType Leaf)) {
                $null = Run-Captured $bundledPython @('-I', '-B', '-m', 'vibe', 'stop', '--expect-runtime-id', $runtimeId) @{
                    AVIBE_HOME = $isoHome
                    AVIBE_DESKTOP_SHELL = '1'
                    AVIBE_DESKTOP_MANAGED_RUNTIME = '1'
                    AVIBE_DESKTOP_RUNTIME_ID = $runtimeId
                } 45
            }
        } catch { }
        try {
            if (Test-Path -LiteralPath $stableExe -PathType Leaf) {
                $null = Run-Captured $stableExe @('stop') @{ AVIBE_HOME = $null } 30
            }
        } catch { }
        $env:USERPROFILE = $origUserProfile
        $env:HOMEDRIVE = $origHomeDrive
        $env:HOMEPATH = $origHomePath
        $env:LOCALAPPDATA = $origLocalAppData
        $env:APPDATA = $origAppData
        $env:AVIBE_HOME = $origAvibeHome
        $env:UV_TOOL_BIN_DIR = $origToolBin
        $env:RUSTUP_HOME = $origRustupHome
        $env:CARGO_HOME = $origCargoHome
        $env:Path = $origPath
    }

    $allTrue = (
        $null -eq $failureCode -and
        $rows.ask_once -eq $true -and
        $rows.yes_cmd_and_powershell -eq $true -and
        $rows.not_now_ends -eq $true -and
        $rows.failed_completion_keeps_script_running -eq $true -and
        $rows.stop_system_tray -eq $true -and
        $rows.uninstall_keeps_desktop_running -eq $true -and
        $installerSha256 -cmatch '^[0-9a-f]{64}$'
    )
    $stage2Succeeded = $false
    try {
        if ($allTrue) {
            # Re-verify BOTH staged copy and source InstallerPath hashes against
            # $installerSha256, write to a temp file in the same directory, verify
            # by re-reading and parsing, then atomically rename into place.
            $exactJson = Write-VerifiedStage2Result $ResultPath $ReleaseTag $installerSha256 $stagedExePath $sourceExePath
            $stage2Succeeded = $true
            Write-Output $exactJson
        }
    } catch {
        $msg = $_.Exception.Message
        $failureCode = if ($msg -cmatch '^[a-z][a-z0-9_]{2,79}$') { $msg } else { $_.Exception.GetType().Name }
        $stage2Succeeded = $false
    } finally {
        if (-not $stage2Succeeded) {
            if (Test-Path -LiteralPath $ResultPath) {
                Remove-Item -LiteralPath $ResultPath -Force
            }
            if (Test-Path -LiteralPath $ResultPath) {
                throw 'failed_to_remove_result_path_on_failure'
            }
        }
    }
    if ($stage2Succeeded) {
        exit 0
    }
    $closedSummary = [ordered]@{
        verdict = 'FAIL'
        mode = 'stage2_gate'
        tag = $ReleaseTag
        failure_reason = if ($failureCode) { $failureCode } else { 'incomplete_rows' }
        rows = $rows
    } | ConvertTo-Json -Depth 4 -Compress
    Write-Output $closedSummary
    exit 1
}

# ===========================================================================
# MODE: rc8_no_ask (Dispatch-only published signed .exe proof: 0 ask, 0 row, 0 journal)
# ===========================================================================
if ($effectiveMode -eq 'rc8_no_ask') {
    $report = [ordered]@{
        verdict = 'FAIL'
        mode = 'rc8_no_ask'
        phase = 'init'
        tag = $ReleaseTag
        desktop_version = $desktopVer
        package_version = $packageVer
        installer_sha256 = $null
        authenticode_valid = $false
        desktop_only_no_ask_no_row_no_journal = $false
        script_home_no_ask_no_row_no_journal = $false
        desktop_only_details = $null
        script_home_details = $null
        error = $null
    }
    $scriptBin = Join-Path $isoProfile 'script-bin'
    $scriptExe = Join-Path $scriptBin 'vibe.exe'
    $runtimeId = ''
    $deskOnlyHome = Join-Path $root 'rc8-desktop-only-home'
    $scriptHomeDir = Join-Path $root 'rc8-script-profile\.avibe'
    try {
        $copy = Load-I18nContract
        $report.phase = 'install_signed_desktop'
        $installed = Resolve-And-Install-SignedDesktop $InstallerPath
        $report.installer_sha256 = $installed.sha256
        $report.authenticode_valid = $true
        $shellExe = $installed.shell_exe
        $bundledPython = $installed.bundled_python
        $runtimeId = $installed.runtime_id

        $forbiddenFile = Write-TextListFile 'rc8-forbidden' $copy.forbidden_takeover_labels
        $settingsGeneralFile = Write-TextListFile 'rc8-settings-general' @($copy.settings_general_subtitle, $copy.settings_general_language, $copy.settings_general_appearance)
        $settingsNavRegex = '^(' + [regex]::Escape($copy.open_settings_label) + '|Settings)$'
        $migStateHost = Join-Path $appLocalDataDir 'desktop-migration.json'

        # Case 1: Fresh Desktop-only home -> Workbench + Settings > General hydrated, 0 ask, 0 row, 0 desktop-migration.json.
        $report.phase = 'desktop_only_home'
        Clean-DesktopAppState
        Seed-WorkbenchConfig $deskOnlyHome
        $env:AVIBE_HOME = $deskOnlyHome
        $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = $null
        $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru
        $deskOrigin = 'http://127.0.0.1:5123'
        if (-not (Wait-BundledReady $desktopProc $deskOrigin $runtimeId 180)) {
            throw 'rc8_desktop_only_ready_timeout'
        }
        $deskVer = Get-VersionJson $deskOrigin
        if ((Get-JsonProp $deskVer 'managed_by') -ne 'desktop' -or (Get-JsonProp $deskVer 'current') -cne $packageVer) {
            throw 'rc8_desktop_only_version_mismatch'
        }
        Start-Sleep -Seconds 4
        $deskHomeUia = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ForbiddenTextsFile = $forbiddenFile
            HoldSec = 10
            TimeoutSec = 30
        }
        $deskSetUia = Invoke-UiaHelper $desktopProc.Id 'open-settings' @{
            LabelRegex = $settingsNavRegex
            ExpectedTextsFile = $settingsGeneralFile
            ForbiddenTextsFile = $forbiddenFile
            TimeoutSec = 30
        }
        $deskMigAbsent = -not (Test-Path -LiteralPath $migStateHost)
        $report.desktop_only_details = [ordered]@{
            home_ok = ($deskHomeUia.exit -eq 0)
            home_nodes = if ($deskHomeUia.data) { $deskHomeUia.data.nodes_visited } else { 0 }
            home_forbidden_hits = if ($deskHomeUia.data) { $deskHomeUia.data.forbidden_hit_count } else { -1 }
            home_read_errors = if ($deskHomeUia.data) { $deskHomeUia.data.read_error_count } else { -1 }
            home_error = if ($deskHomeUia.data) { $deskHomeUia.data.error } else { $null }
            settings_ok = ($deskSetUia.exit -eq 0)
            settings_forbidden_hits = if ($deskSetUia.data) { $deskSetUia.data.forbidden_hit_count } else { -1 }
            settings_read_errors = if ($deskSetUia.data) { $deskSetUia.data.read_error_count } else { -1 }
            settings_error = if ($deskSetUia.data) { $deskSetUia.data.error } else { $null }
            migration_journal_absent = $deskMigAbsent
        }
        if ($deskHomeUia.exit -ne 0 -or $deskSetUia.exit -ne 0 -or -not $deskMigAbsent) {
            throw 'rc8_desktop_only_assertions_failed'
        }
        $report.desktop_only_no_ask_no_row_no_journal = $true

        Stop-DesktopProcess $desktopProc
        $desktopProc = $null
        $null = Run-Captured $bundledPython @('-I', '-B', '-m', 'vibe', 'stop', '--expect-runtime-id', $runtimeId) @{
            AVIBE_HOME = $deskOnlyHome
            AVIBE_DESKTOP_SHELL = '1'
            AVIBE_DESKTOP_MANAGED_RUNTIME = '1'
            AVIBE_DESKTOP_RUNTIME_ID = $runtimeId
        } 45
        $null = Wait-HealthDown $deskOrigin 30

        # Case 2: install.ps1 script home (exact published wheel anchored to signed manifest) ->
        # signed Windows Desktop opens in window mode with 0 ask, 0 row, 0 desktop-migration.json.
        $report.phase = 'script_home'
        $wheelInfo = Get-JsonProp $installed.manifest 'avibe_wheel'
        if ($null -eq $wheelInfo -or [string]::IsNullOrWhiteSpace([string]$wheelInfo.name) -or [string]::IsNullOrWhiteSpace([string]$wheelInfo.sha256)) {
            throw 'manifest_wheel_metadata_missing'
        }
        $pubWheelPath = Join-Path $wheelDir ([string]$wheelInfo.name)
        Invoke-WebRequest -Uri "https://github.com/avibe-bot/avibe/releases/download/$ReleaseTag/$($wheelInfo.name)" -OutFile $pubWheelPath -MaximumRedirection 5 -TimeoutSec 120
        $pubWheelSha = (Get-FileHash -LiteralPath $pubWheelPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($pubWheelSha -cne ([string]$wheelInfo.sha256).ToLowerInvariant()) {
            throw 'published_wheel_sha256_mismatch'
        }

        $scriptProfile = Join-Path $root 'rc8-script-profile'
        $scriptLocalAppData = Join-Path $scriptProfile 'AppData\Local'
        $scriptAppData = Join-Path $scriptProfile 'AppData\Roaming'
        New-Item -ItemType Directory -Path $scriptLocalAppData, $scriptAppData, $scriptBin -Force | Out-Null
        $sDrive = [System.IO.Path]::GetPathRoot($scriptProfile).TrimEnd('\')
        $sHomePath = $scriptProfile.Substring($sDrive.Length)
        $env:USERPROFILE = $scriptProfile
        $env:HOMEDRIVE = $sDrive
        $env:HOMEPATH = $sHomePath
        $env:LOCALAPPDATA = $scriptLocalAppData
        $env:APPDATA = $scriptAppData
        $env:UV_TOOL_BIN_DIR = $scriptBin
        $env:AVIBE_HOME = $null
        $env:Path = "$scriptBin;$origPath"

        $instRes = Run-Captured $pwshExe @(
            '-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1')
        ) @{
            AVIBE_HOME = $null
            AVIBE_INSTALL_PACKAGE_SPEC = $pubWheelPath
            VIBE_INSTALL_SKIP_NODE = '1'
        } 300
        if ($instRes.exit -ne 0 -or -not (Test-Path -LiteralPath $scriptExe -PathType Leaf)) {
            throw 'rc8_script_install_failed'
        }
        Seed-WorkbenchConfig $scriptHomeDir
        $sExit = Run-NoPipe $scriptExe @('start', '--no-open-browser') 120
        if ($sExit -ne 0) { throw 'rc8_script_start_failed' }
        $sEp = Run-Captured $scriptExe @('desktop', 'endpoint', '--json') @{ AVIBE_HOME = $null } 60
        if ($sEp.exit -ne 0) { throw 'rc8_script_endpoint_failed' }
        $scriptOrigin = (($sEp.stdout | ConvertFrom-Json).origin).TrimEnd('/')
        if (-not (Wait-UnmanagedReady $scriptOrigin 60)) { throw 'rc8_script_ready_timeout' }
        $sInitSvc = Read-PidFile (Join-Path $scriptHomeDir 'runtime\vibe.pid')
        $sInitUi = Read-PidFile (Join-Path $scriptHomeDir 'runtime\vibe-ui.pid')

        Clean-DesktopAppState
        $env:AVIBE_HOME = $scriptHomeDir
        $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru
        Start-Sleep -Seconds 6
        $scrHomeUia = Invoke-UiaHelper $desktopProc.Id 'check-text' @{
            ForbiddenTextsFile = $forbiddenFile
            HoldSec = 10
            TimeoutSec = 35
        }
        $scrSetUia = Invoke-UiaHelper $desktopProc.Id 'open-settings' @{
            LabelRegex = $settingsNavRegex
            ExpectedTextsFile = $settingsGeneralFile
            ForbiddenTextsFile = $forbiddenFile
            TimeoutSec = 30
        }
        $scrVer = Get-VersionJson $scriptOrigin
        $scrReady = Get-ReadyJson $scriptOrigin
        $scrUnmanaged = (
            $null -ne $scrVer -and
            $null -ne $scrReady -and
            (Get-JsonProp $scrReady 'ready') -eq $true -and
            (Get-JsonProp $scrVer 'current') -ceq $packageVer -and
            (Get-JsonProp $scrVer 'managed_by') -ne 'desktop' -and
            [string]::IsNullOrWhiteSpace([string](Get-JsonProp $scrReady 'desktop_runtime_id'))
        )
        $scrPidsOk = (
            (Read-PidFile (Join-Path $scriptHomeDir 'runtime\vibe.pid')) -eq $sInitSvc -and
            (Read-PidFile (Join-Path $scriptHomeDir 'runtime\vibe-ui.pid')) -eq $sInitUi -and
            (Test-PidAlive $sInitSvc) -and (Test-PidAlive $sInitUi)
        )
        $scrMigAbsent = (
            -not (Test-Path -LiteralPath $migStateHost) -and
            -not (Test-Path -LiteralPath (Join-Path $scriptLocalAppData 'bot.avibe.desktop\desktop-migration.json'))
        )
        $report.script_home_details = [ordered]@{
            home_ok = ($scrHomeUia.exit -eq 0)
            home_nodes = if ($scrHomeUia.data) { $scrHomeUia.data.nodes_visited } else { 0 }
            home_forbidden_hits = if ($scrHomeUia.data) { $scrHomeUia.data.forbidden_hit_count } else { -1 }
            home_read_errors = if ($scrHomeUia.data) { $scrHomeUia.data.read_error_count } else { -1 }
            home_error = if ($scrHomeUia.data) { $scrHomeUia.data.error } else { $null }
            settings_ok = ($scrSetUia.exit -eq 0)
            settings_forbidden_hits = if ($scrSetUia.data) { $scrSetUia.data.forbidden_hit_count } else { -1 }
            settings_read_errors = if ($scrSetUia.data) { $scrSetUia.data.read_error_count } else { -1 }
            settings_error = if ($scrSetUia.data) { $scrSetUia.data.error } else { $null }
            unmanaged_window_mode = $scrUnmanaged
            script_pids_unchanged = $scrPidsOk
            migration_journal_absent = $scrMigAbsent
        }
        if ($scrHomeUia.exit -ne 0 -or $scrSetUia.exit -ne 0 -or -not $scrUnmanaged -or -not $scrPidsOk -or -not $scrMigAbsent) {
            throw 'rc8_script_home_assertions_failed'
        }
        $report.script_home_no_ask_no_row_no_journal = $true
        $report.verdict = 'PASS'
        $report.phase = 'complete'
    } catch {
        $msg = $_.Exception.Message
        $report.error = if ($msg -cmatch '^[a-z][a-z0-9_]{2,79}$') { $msg } else { $_.Exception.GetType().Name }
    } finally {
        Stop-DesktopProcess $desktopProc
        $desktopProc = $null
        try {
            if ($bundledPython -and $runtimeId -and (Test-Path -LiteralPath $bundledPython -PathType Leaf)) {
                $null = Run-Captured $bundledPython @('-I', '-B', '-m', 'vibe', 'stop', '--expect-runtime-id', $runtimeId) @{
                    AVIBE_HOME = $deskOnlyHome
                    AVIBE_DESKTOP_SHELL = '1'
                    AVIBE_DESKTOP_MANAGED_RUNTIME = '1'
                    AVIBE_DESKTOP_RUNTIME_ID = $runtimeId
                } 30
            }
        } catch { }
        try {
            if (Test-Path -LiteralPath $scriptExe -PathType Leaf) {
                $null = Run-Captured $scriptExe @('stop') @{ AVIBE_HOME = $null } 30
            }
        } catch { }
        $env:USERPROFILE = $origUserProfile
        $env:HOMEDRIVE = $origHomeDrive
        $env:HOMEPATH = $origHomePath
        $env:LOCALAPPDATA = $origLocalAppData
        $env:APPDATA = $origAppData
        $env:AVIBE_HOME = $origAvibeHome
        $env:UV_TOOL_BIN_DIR = $origToolBin
        $env:RUSTUP_HOME = $origRustupHome
        $env:CARGO_HOME = $origCargoHome
        $env:Path = $origPath

        $json = $report | ConvertTo-Json -Depth 12
        Write-Utf8NoBom $outPath ($json + "`n")
        Write-Output $json
    }
    if ($report.verdict -ne 'PASS') { exit 1 }
    exit 0
}

# ===========================================================================
# MODE: rehearsal (Original #5944 full Windows rehearsal)
# ===========================================================================
$report = [ordered]@{
    verdict = 'FAIL'
    phase = 'init'
    tag = $ReleaseTag
    desktop_version = $desktopVer
    runner_os = [Environment]::OSVersion.VersionString
    signed_desktop_verified = $false
    signed_desktop_uia = $null
    script_install_ok = $false
    script_service_started = $false
    host_rehearsal = $null
    cmd_vibe_version_ok = $false
    cmd_stop_refused = $false
    pwsh_stop_refused = $false
    ps51_stop_refused = $false
    tray_stop_ok = $false
    uninstall_kept_trampoline = $false
    reinstall_restored_script_mode = $false
    script_mode_stop_ok = $false
    cleanup_ok = $true
    error = $null
}

try {
    $report.phase = 'build_wheel'
    $wheelPath = Build-CommitWheel

    $report.phase = 'signed_desktop_install'
    $installed = Resolve-And-Install-SignedDesktop $InstallerPath
    $report.signed_desktop_verified = $true
    $shellExe = $installed.shell_exe
    $manifestPath = $installed.manifest_path
    $manifest = $installed.manifest
    $slotSubdir = $installed.slot_subdir
    $runnerExtractedSlot = $installed.extracted_slot
    $uiaBundledPython = $installed.bundled_python

    $report.phase = 'signed_desktop_uia'
    Seed-WorkbenchConfig $uiaHome
    $env:AVIBE_HOME = $uiaHome
    $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = $null
    $desktopProc = Start-Process -FilePath $shellExe -WorkingDirectory $desktopInstallDir -PassThru

    $uiaOrigin = $null
    $uiaDeadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $uiaDeadline) {
        $desktopProc.Refresh()
        if ($desktopProc.HasExited) { throw "signed_desktop_exited_early_$($desktopProc.ExitCode)" }
        if (-not $uiaOrigin -and (Test-Path -LiteralPath $uiaBundledPython -PathType Leaf)) {
            try {
                $epJson = & $uiaBundledPython -I -B -m vibe desktop endpoint --json 2>$null
                if ($LASTEXITCODE -eq 0 -and $epJson) {
                    $ep = $epJson | ConvertFrom-Json
                    if ($ep.origin) { $uiaOrigin = $ep.origin.TrimEnd('/') }
                }
            } catch { }
        }
        if ($uiaOrigin -and (Wait-Health $uiaOrigin 2)) { break }
        Start-Sleep -Milliseconds 1000
    }
    if (-not $uiaOrigin) { throw 'signed_desktop_runtime_timeout' }
    Start-Sleep -Seconds 5

    $uiaRes = Invoke-UiaHelper $desktopProc.Id 'click-version-chip' @{ VersionHint = $baseVer }
    $report.signed_desktop_uia = $uiaRes.data
    if ($uiaRes.exit -ne 0) { throw 'signed_desktop_uia_click_failed' }

    if (Test-Path -LiteralPath $uiaBundledPython -PathType Leaf) {
        $env:AVIBE_HOME = $uiaHome
        & $uiaBundledPython -I -B -m vibe stop *> $null
    }
    Stop-DesktopProcess $desktopProc
    $desktopProc = $null

    $report.phase = 'script_install'
    $isoDrive = [System.IO.Path]::GetPathRoot($isoProfile).TrimEnd('\')
    $isoHomePath = $isoProfile.Substring($isoDrive.Length)
    $env:USERPROFILE = $isoProfile
    $env:HOMEDRIVE = $isoDrive
    $env:HOMEPATH = $isoHomePath
    $env:LOCALAPPDATA = $isoLocalAppData
    $env:APPDATA = $isoAppData
    $env:UV_TOOL_BIN_DIR = $isoBin
    if (-not $env:RUSTUP_HOME) { $env:RUSTUP_HOME = Join-Path $origUserProfile '.rustup' }
    if (-not $env:CARGO_HOME) { $env:CARGO_HOME = Join-Path $origUserProfile '.cargo' }
    $env:AVIBE_HOME = $null
    $env:AVIBE_INSTALL_PACKAGE_SPEC = $wheelPath
    $env:VIBE_INSTALL_SKIP_NODE = '1'
    $env:Path = "$isoBin;$origPath"

    $installRes = Run-Captured $pwshExe @(
        '-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1')
    ) @{
        AVIBE_HOME = $null
        AVIBE_INSTALL_PACKAGE_SPEC = $wheelPath
        VIBE_INSTALL_SKIP_NODE = '1'
    } 300
    if ($installRes.exit -ne 0) {
        throw "install_ps1_failed_$($installRes.exit)"
    }

    $stableExe = Join-Path $isoBin 'vibe.exe'
    if (-not (Test-Path -LiteralPath $stableExe -PathType Leaf)) { throw 'script_vibe_exe_missing' }
    $report.script_install_ok = $true

    $report.phase = 'script_service_start'
    $baselineNodePids = @{}
    foreach ($row in @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" -OperationTimeoutSec 10 -ErrorAction SilentlyContinue)) {
        $baselineNodePids[[int]$row.ProcessId] = $true
    }
    $recordedAuxChildren = @()
    $startExit = Run-NoPipe $stableExe @('start', '--no-open-browser') 120
    if ($startExit -ne 0) { throw "script_vibe_start_failed_$startExit" }
    $epRes = Run-Captured $stableExe @('desktop', 'endpoint', '--json') @{ AVIBE_HOME = $null }
    if ($epRes.exit -ne 0) { throw "script_endpoint_failed_$($epRes.exit)" }
    $scriptOrigin = ($epRes.stdout | ConvertFrom-Json).origin.TrimEnd('/')
    if (-not (Wait-Health $scriptOrigin 60)) { throw 'script_service_health_timeout' }
    $verBefore = Invoke-RestMethod -Uri "$scriptOrigin/api/version" -TimeoutSec 5 -MaximumRedirection 0
    $managedByBefore = Get-JsonProp $verBefore 'managed_by'
    if ($managedByBefore -eq 'desktop') { throw 'script_service_unexpectedly_desktop_managed' }
    $report.script_service_started = $true

    $report.phase = 'host_rehearsal'
    $isoRuntimeRoot = Join-Path $isoLocalAppData 'bot.avibe.desktop\runtime'
    $isoBackendsRoot = Join-Path $isoLocalAppData 'bot.avibe.desktop\backends'
    $isoSlot = Join-Path $isoRuntimeRoot $slotSubdir
    New-Item -ItemType Directory -Path (Split-Path -Parent $isoSlot), $isoBackendsRoot -Force | Out-Null
    Copy-Item -LiteralPath $runnerExtractedSlot -Destination $isoSlot -Recurse -Force
    $bundledPython = Join-Path $isoSlot $manifest.python_entrypoint
    if (-not (Test-Path -LiteralPath $bundledPython -PathType Leaf)) { throw 'isolated_bundled_python_missing' }
    & uv pip install --python $bundledPython --no-deps --reinstall --no-cache $wheelPath *> $null
    if ($LASTEXITCODE -ne 0) { throw "overlay_wheel_install_failed_$LASTEXITCODE" }
    $sitePackages = Join-Path $isoSlot 'python\Lib\site-packages'
    Get-ChildItem -LiteralPath $sitePackages -Recurse -Force -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
    Get-ChildItem -LiteralPath $sitePackages -Recurse -Force -File -Filter '*.pyc' -ErrorAction SilentlyContinue | Remove-Item -Force

    $rehearsalBundleDir = Join-Path $root 'rehearsal-bundle'
    New-Item -ItemType Directory -Path $rehearsalBundleDir -Force | Out-Null
    $resealPy = @'
import hashlib, json, os, struct, sys
from pathlib import Path

slot = Path(sys.argv[1])
src_manifest = Path(sys.argv[2])
dst_manifest = Path(sys.argv[3])
marker = slot / '.avibe-runtime.json'

files = []
for dirpath, _dirnames, filenames in os.walk(slot):
    for name in filenames:
        p = Path(dirpath) / name
        if p == marker:
            continue
        rel = p.relative_to(slot).as_posix()
        files.append((rel, p, p.stat().st_size))
files.sort(key=lambda item: item[0])

h = hashlib.sha256(b'avibe-runtime-tree-v1\x00')
total = 0
for rel, p, size in files:
    total += size
    rb = rel.encode('utf-8')
    h.update(struct.pack('>Q', len(rb)))
    h.update(rb)
    h.update(struct.pack('>Q', size))
    with open(p, 'rb') as fh:
        for chunk in iter(lambda: fh.read(65536), b''):
            h.update(chunk)

manifest = json.loads(src_manifest.read_text(encoding='utf-8'))
manifest['entry_count'] = len(files)
manifest['unpacked_size'] = total
manifest['tree_sha256'] = h.hexdigest()
encoded = json.dumps(manifest, indent=2) + '\n'
dst_manifest.write_text(encoded, encoding='utf-8')
marker.write_text(encoded, encoding='utf-8')
'@
    $resealScript = Join-Path $root 'reseal_slot.py'
    Write-Utf8NoBom $resealScript $resealPy
    $resealRes = Run-Captured $bundledPython @('-I', '-B', $resealScript, $isoSlot, $manifestPath, (Join-Path $rehearsalBundleDir 'runtime-manifest.json'))
    if ($resealRes.exit -ne 0) { throw "reseal_slot_failed_$($resealRes.exit)" }

    $hostResultPath = Join-Path $root 'host-rehearsal.json'
    $env:AVIBE_WIN_REHEARSAL_HOME = $isoHome
    $env:AVIBE_WIN_REHEARSAL_ORIGIN = $scriptOrigin
    $env:AVIBE_WIN_REHEARSAL_BUNDLE_DIR = $rehearsalBundleDir
    $env:AVIBE_WIN_REHEARSAL_INSTALL_ROOT = $isoRuntimeRoot
    $env:AVIBE_WIN_REHEARSAL_BACKENDS_ROOT = $isoBackendsRoot
    $env:AVIBE_WIN_REHEARSAL_LAUNCHER = $stableExe
    $env:AVIBE_WIN_REHEARSAL_RESULT_JSON = $hostResultPath

    Push-Location (Join-Path $repoRoot 'desktop')
    try {
        & cargo test -p avibe-runtime-host --lib migration::tests::windows_hosted_takeover_rehearsal -- --ignored --nocapture
        if ($LASTEXITCODE -ne 0) { throw "host_takeover_rehearsal_failed_$LASTEXITCODE" }
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $hostResultPath -PathType Leaf)) { throw 'host_rehearsal_result_missing' }
    $hostSummary = Get-Content -Raw -LiteralPath $hostResultPath | ConvertFrom-Json
    $report.host_rehearsal = $hostSummary
    $runtimeId = $hostSummary.runtime_id

    foreach ($row in @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" -OperationTimeoutSec 10 -ErrorAction SilentlyContinue)) {
        $childPid = [int]$row.ProcessId
        if ($baselineNodePids.ContainsKey($childPid)) { continue }
        if ($row.CommandLine -and $row.CommandLine.IndexOf($isoHome, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $recordedAuxChildren += @{ pid = $childPid; birth = $row.CreationDate.ToUniversalTime() }
        }
    }

    $report.phase = 'managed_stop_refusal'
    $cmdVer = Run-Captured 'cmd.exe' @('/D', '/C', 'vibe version --json') @{ AVIBE_HOME = $null }
    if ($cmdVer.exit -ne 0) { throw "cmd_vibe_version_failed_$($cmdVer.exit)" }
    $report.cmd_vibe_version_ok = $true

    $cmdStop = Run-Captured 'cmd.exe' @('/D', '/C', 'vibe stop') @{ AVIBE_HOME = $null }
    if ($cmdStop.exit -ne 3 -or -not ($cmdStop.stderr.Contains($expectedWinStopMsg))) {
        throw "cmd_stop_refusal_mismatch_exit_$($cmdStop.exit)"
    }
    if (-not (Wait-Health $scriptOrigin 5)) { throw 'service_stopped_after_cmd_refusal' }
    $report.cmd_stop_refused = $true

    $pwshStop = Run-Captured $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe stop; exit $LASTEXITCODE') @{ AVIBE_HOME = $null }
    if ($pwshStop.exit -ne 3 -or -not ($pwshStop.stderr.Contains($expectedWinStopMsg))) {
        throw "pwsh_stop_refusal_mismatch_exit_$($pwshStop.exit)"
    }
    if (-not (Wait-Health $scriptOrigin 5)) { throw 'service_stopped_after_pwsh_refusal' }
    $report.pwsh_stop_refused = $true

    $ps51Stop = Run-Captured $ps51 @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe stop; exit $LASTEXITCODE') @{ AVIBE_HOME = $null }
    if ($ps51Stop.exit -ne 3 -or -not ($ps51Stop.stderr.Contains($expectedWinStopMsg))) {
        throw "ps51_stop_refusal_mismatch_exit_$($ps51Stop.exit)"
    }
    if (-not (Wait-Health $scriptOrigin 5)) { throw 'service_stopped_after_ps51_refusal' }
    $report.ps51_stop_refused = $true

    $report.phase = 'tray_stop'
    $trayStop = Run-Captured $bundledPython @('-I', '-B', '-m', 'vibe', 'stop', '--expect-runtime-id', $runtimeId) @{
        AVIBE_HOME = $isoHome
        AVIBE_DESKTOP_SHELL = '1'
        AVIBE_DESKTOP_MANAGED_RUNTIME = '1'
        AVIBE_DESKTOP_RUNTIME_ID = $runtimeId
        AVIBE_DESKTOP_RUNTIME_ROOT = $isoSlot
    }
    if ($trayStop.exit -ne 0) { throw "tray_stop_failed_$($trayStop.exit)" }
    if (-not (Wait-HealthDown $scriptOrigin 30)) { throw 'service_still_running_after_tray_stop' }
    $report.tray_stop_ok = $true

    $report.phase = 'uninstall_and_reinstall'
    foreach ($entry in $recordedAuxChildren) {
        $proc = $null
        try {
            $proc = [Diagnostics.Process]::GetProcessById([int]$entry.pid)
            $null = $proc.SafeHandle
            if ($proc.HasExited) { continue }
            $birth = $proc.StartTime.ToUniversalTime()
            $birth = $birth.AddTicks(-($birth.Ticks % 10))
            if ($birth -ne $entry.birth) { continue }
            $proc.Kill()
            $null = $proc.WaitForExit(5000)
        } catch { } finally { if ($proc) { $proc.Dispose() } }
    }
    Start-Sleep -Seconds 2
    $trampCmd = Join-Path $isoBin 'vibe.cmd'
    $uninstallRes = Run-Captured $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1'), '-Uninstall') @{ AVIBE_HOME = $null }
    if ($uninstallRes.exit -ne 0) {
        throw "install_ps1_uninstall_failed_$($uninstallRes.exit)"
    }
    if (-not (Test-Path -LiteralPath $trampCmd -PathType Leaf)) { throw 'uninstall_removed_desktop_trampoline' }
    if (-not ($uninstallRes.stdout.Contains("Avibe Desktop's vibe launcher remains at"))) {
        throw 'uninstall_missing_desktop_trampoline_notice'
    }
    $report.uninstall_kept_trampoline = $true

    $reinstallRes = Run-Captured $pwshExe @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1')) @{
        AVIBE_HOME = $null
        AVIBE_INSTALL_PACKAGE_SPEC = $wheelPath
        VIBE_INSTALL_SKIP_NODE = '1'
    }
    if ($reinstallRes.exit -ne 0) { throw "install_ps1_reinstall_failed_$($reinstallRes.exit)" }
    if (-not (Test-Path -LiteralPath $stableExe -PathType Leaf)) { throw 'reinstall_missing_vibe_exe' }
    if (Test-Path -LiteralPath $trampCmd) { throw 'reinstall_left_stale_vibe_cmd' }

    $restartExit = Run-NoPipe 'cmd.exe' @('/D', '/C', 'vibe start --no-open-browser') 120
    if ($restartExit -ne 0) { throw "reinstalled_script_start_failed_$restartExit" }
    if (-not (Wait-Health $scriptOrigin 60)) { throw 'reinstalled_script_health_timeout' }
    $verAfter = Invoke-RestMethod -Uri "$scriptOrigin/api/version" -TimeoutSec 5 -MaximumRedirection 0
    $managedByAfter = Get-JsonProp $verAfter 'managed_by'
    if ($managedByAfter -eq 'desktop') { throw 'reinstalled_script_still_desktop_managed' }
    $report.reinstall_restored_script_mode = $true

    $scriptStop = Run-Captured 'cmd.exe' @('/D', '/C', 'vibe stop') @{ AVIBE_HOME = $null }
    if ($scriptStop.exit -ne 0 -or -not (Wait-HealthDown $scriptOrigin 30)) {
        throw "reinstalled_script_stop_failed_$($scriptStop.exit)"
    }
    $report.script_mode_stop_ok = $true

    $report.verdict = 'PASS'
    $report.phase = 'complete'
} catch {
    $msg = $_.Exception.Message
    $report.error = if ($msg -cmatch '^[a-z][a-z0-9_]{2,79}$') { $msg } else { $_.Exception.GetType().Name }
} finally {
    try {
        Stop-DesktopProcess $desktopProc
    } catch { $report.cleanup_ok = $false }
    try {
        if ($bundledPython -and (Test-Path -LiteralPath $bundledPython -PathType Leaf) -and $report.host_rehearsal) {
            & $bundledPython -I -B -m vibe stop --expect-runtime-id $report.host_rehearsal.runtime_id *> $null
        }
    } catch { }
    $env:USERPROFILE = $origUserProfile
    $env:HOMEDRIVE = $origHomeDrive
    $env:HOMEPATH = $origHomePath
    $env:LOCALAPPDATA = $origLocalAppData
    $env:APPDATA = $origAppData
    $env:AVIBE_HOME = $origAvibeHome
    $env:UV_TOOL_BIN_DIR = $origToolBin
    $env:RUSTUP_HOME = $origRustupHome
    $env:CARGO_HOME = $origCargoHome
    $env:Path = $origPath

    $json = $report | ConvertTo-Json -Depth 12
    Write-Utf8NoBom $outPath ($json + "`n")
    Write-Output $json
}
if ($report.verdict -ne 'PASS') { exit 1 }
