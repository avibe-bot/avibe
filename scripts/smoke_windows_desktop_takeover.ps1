param(
    [Parameter(Mandatory)][string] $ReleaseTag
)
# Hosted Windows CLI-to-Desktop Runtime take-over rehearsal.
# Runs on a $0 GitHub-hosted windows-latest runner with contents: read and zero secrets.
# Emits strictly closed-field JSON evidence (no screenshots, no raw logs, no secrets).
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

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
$outPath = Join-Path $env:RUNNER_TEMP 'windows-takeover-rehearsal.json'

New-Item -ItemType Directory -Path $wheelDir, (Join-Path $uiaHome 'config'), $isoLocalAppData, $isoAppData, $isoTemp, $isoBin -Force | Out-Null

$expectedWinStopMsg = 'This Avibe is managed by the Avibe desktop app. Stop it from the Avibe icon in the system tray. Nothing was changed.'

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

function Wait-Health([string]$Origin, [int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $h = Invoke-RestMethod -Uri "$Origin/health" -TimeoutSec 3 -MaximumRedirection 0
            if ($h.status -eq 'ok') { return $true }
        } catch { }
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

function Run-NoPipe([string]$File, [string[]]$Arguments, [int]$TimeoutSec = 120) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $File
    $psi.WorkingDirectory = $repoRoot
    $psi.UseShellExecute = $false
    foreach ($a in $Arguments) { $psi.ArgumentList.Add($a) }
    $p = [Diagnostics.Process]::Start($psi)
    if (-not $p.WaitForExit($TimeoutSec * 1000)) {
        try { $p.Kill() } catch { }
        throw "command_timeout_$File"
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
        throw "command_timeout_$File"
    }
    return @{
        exit = $p.ExitCode
        stdout = $stdoutTask.GetAwaiter().GetResult()
        stderr = $stderrTask.GetAwaiter().GetResult()
    }
}

try {
    # Phase 0: Build this commit's wheel pinned to the release tag's PEP 440 version
    # (avoids untagged +g<sha> local version suffixes that PEP 440 take-over rejects).
    # Normalize vibe/dependency_constraints.txt to LF so the wheel matches official
    # Linux-built release wheels (Windows git autocrlf turns `\<LF>` into `\<CRLF>`).
    $report.phase = 'build_wheel'
    Push-Location $repoRoot
    try {
        $constraintsFile = Join-Path $repoRoot 'vibe\dependency_constraints.txt'
        $constraintsText = [System.IO.File]::ReadAllText($constraintsFile).Replace("`r`n", "`n")
        [System.IO.File]::WriteAllText($constraintsFile, $constraintsText, (New-Object System.Text.UTF8Encoding($false)))

        & uv run --no-project python scripts/prepare_local_show_runtime_manifest.py
        if ($LASTEXITCODE -ne 0) { throw "show_runtime_manifest_failed_$LASTEXITCODE" }
        $env:SETUPTOOLS_SCM_PRETEND_VERSION = $packageVer
        try {
            & uv build --wheel --out-dir $wheelDir
            if ($LASTEXITCODE -ne 0) { throw "wheel_build_failed_$LASTEXITCODE" }
        } finally {
            Remove-Item Env:SETUPTOOLS_SCM_PRETEND_VERSION -ErrorAction SilentlyContinue
        }
    } finally {
        Pop-Location
    }
    $wheels = @(Get-ChildItem -LiteralPath $wheelDir -Filter '*.whl')
    if ($wheels.Count -ne 1) { throw 'expected_single_built_wheel' }
    $wheelPath = $wheels[0].FullName

    # Phase 1: Download, verify, silently install published signed Desktop RC, and prove .NET UIA works on WebView2.
    $report.phase = 'signed_desktop_install'
    $releaseBase = "https://github.com/avibe-bot/avibe/releases/download/$ReleaseTag"
    $exeName = "Avibe_${desktopVer}_x86_64-pc-windows-msvc.exe"
    $sumsName = "Avibe_${desktopVer}_x86_64-pc-windows-msvc.SHA256SUMS"
    $exePath = Join-Path $root $exeName
    $sumsPath = Join-Path $root $sumsName

    Invoke-WebRequest -Uri "$releaseBase/$sumsName" -OutFile $sumsPath -MaximumRedirection 5 -TimeoutSec 60
    Invoke-WebRequest -Uri "$releaseBase/$exeName" -OutFile $exePath -MaximumRedirection 5 -TimeoutSec 180

    $expectedLine = @(Get-Content -LiteralPath $sumsPath | Where-Object { $_ -match ([regex]::Escape($exeName) + '$') })
    if ($expectedLine.Count -ne 1) { throw 'sha256sums_entry_missing' }
    $expectedSha = ($expectedLine[0].Trim() -split '\s+')[0].ToLowerInvariant()
    $actualSha = (Get-FileHash -LiteralPath $exePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualSha -cne $expectedSha) { throw 'installer_sha256_mismatch' }
    $sig = Get-AuthenticodeSignature -LiteralPath $exePath
    if ($sig.Status -ne 'Valid') { throw "authenticode_invalid_$($sig.Status)" }
    $report.signed_desktop_verified = $true

    $setup = Start-Process -FilePath $exePath -ArgumentList @('/S', "/D=$desktopInstallDir") -Wait -PassThru
    if ($setup.ExitCode -ne 0) { throw "nsis_silent_install_failed_$($setup.ExitCode)" }
    $shellExe = Join-Path $desktopInstallDir 'avibe-desktop.exe'
    $manifestPath = Join-Path $desktopInstallDir 'runtime\runtime-manifest.json'
    if (-not (Test-Path -LiteralPath $shellExe -PathType Leaf) -or -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'desktop_install_layout_missing'
    }
    $manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json
    $slotSubdir = Join-Path $manifest.runtime_version $manifest.archive_sha256.Substring(0, 16)
    $runnerExtractedSlot = Join-Path (Join-Path $origLocalAppData 'bot.avibe.desktop\runtime') $slotSubdir
    $uiaBundledPython = Join-Path $runnerExtractedSlot $manifest.python_entrypoint

    $report.phase = 'signed_desktop_uia'
    @{ setup_completed = $true } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $uiaHome 'config\config.json') -Encoding utf8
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

    $uiaOut = Join-Path $root 'signed-desktop-uia.json'
    $ps51 = (Get-Command powershell.exe -ErrorAction Stop).Source
    & $ps51 -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass `
        -File (Join-Path $PSScriptRoot 'windows_uia_helper.ps1') `
        -TargetPid $desktopProc.Id -Action 'click-version-chip' -VersionHint $baseVer -OutputPath $uiaOut
    $uiaExit = $LASTEXITCODE
    if (Test-Path -LiteralPath $uiaOut -PathType Leaf) {
        $report.signed_desktop_uia = Get-Content -Raw -LiteralPath $uiaOut | ConvertFrom-Json
    }
    if ($uiaExit -ne 0) { throw 'signed_desktop_uia_click_failed' }

    # Stop the signed Desktop UIA smoke cleanly before isolated profile rehearsal.
    if (Test-Path -LiteralPath $uiaBundledPython -PathType Leaf) {
        $env:AVIBE_HOME = $uiaHome
        & $uiaBundledPython -I -B -m vibe stop *> $null
    }
    if (-not $desktopProc.HasExited) {
        $desktopProc.CloseMainWindow() | Out-Null
        if (-not $desktopProc.WaitForExit(5000)) { $desktopProc.Kill(); $desktopProc.WaitForExit(5000) | Out-Null }
    }
    $desktopProc = $null

    # Phase 2: Script install via install.ps1 inside isolated Windows user profile.
    # Run install.ps1 in a clean child pwsh process so this script's Set-StrictMode
    # and ErrorActionPreference do not leak into install.ps1.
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

    $installRes = Run-Captured (Get-Command pwsh.exe -ErrorAction Stop).Source @(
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
    # Wait ONLY on the direct vibe.exe launcher PID (no pipe redirection, no Start-Process -Wait
    # process-tree wait that hangs on detached background daemons).
    $startExit = Run-NoPipe $stableExe @('start', '--no-open-browser') 120
    if ($startExit -ne 0) { throw "script_vibe_start_failed_$startExit" }
    $epRes = Run-Captured $stableExe @('desktop', 'endpoint', '--json') @{ AVIBE_HOME = $null }
    if ($epRes.exit -ne 0) { throw "script_endpoint_failed_$($epRes.exit)" }
    $scriptOrigin = ($epRes.stdout | ConvertFrom-Json).origin.TrimEnd('/')
    if (-not (Wait-Health $scriptOrigin 60)) { throw 'script_service_health_timeout' }
    $verBefore = Invoke-RestMethod -Uri "$scriptOrigin/api/version" -TimeoutSec 5 -MaximumRedirection 0
    $managedByBefore = if ($verBefore.PSObject.Properties['managed_by']) { $verBefore.managed_by } else { $null }
    if ($managedByBefore -eq 'desktop') { throw 'script_service_unexpectedly_desktop_managed' }
    $report.script_service_started = $true

    # Phase 3: Prepare isolated bundled slot from the signed Desktop's extracted runtime + overlay commit wheel,
    # then run the real host-level Rust take-over rehearsal (DECLINE, FAILED COMPLETION rollback, ACCEPT).
    $report.phase = 'host_rehearsal'
    $isoRuntimeRoot = Join-Path $isoLocalAppData 'bot.avibe.desktop\runtime'
    $isoBackendsRoot = Join-Path $isoLocalAppData 'bot.avibe.desktop\backends'
    $isoSlot = Join-Path $isoRuntimeRoot $slotSubdir
    New-Item -ItemType Directory -Path (Split-Path -Parent $isoSlot), $isoBackendsRoot -Force | Out-Null
    Copy-Item -LiteralPath $runnerExtractedSlot -Destination $isoSlot -Recurse -Force
    $bundledPython = Join-Path $isoSlot $manifest.python_entrypoint
    if (-not (Test-Path -LiteralPath $bundledPython -PathType Leaf)) { throw 'isolated_bundled_python_missing' }
    & uv pip install --python $bundledPython --no-deps --reinstall --no-cache $wheelPath
    if ($LASTEXITCODE -ne 0) { throw "overlay_wheel_install_failed_$LASTEXITCODE" }
    $sitePackages = Join-Path $isoSlot 'python\Lib\site-packages'
    Get-ChildItem -LiteralPath $sitePackages -Recurse -Force -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
    Get-ChildItem -LiteralPath $sitePackages -Recurse -Force -File -Filter '*.pyc' -ErrorAction SilentlyContinue | Remove-Item -Force

    # Reseal the rehearsal-only bundle manifest + slot marker to the overlaid slot's
    # exact entry_count, unpacked_size, and tree_sha256 so BOTH PrivateRuntimeBundle::prepare()
    # AND the background PrivateRuntimeBundle::audit() pass and keep the overlaid slot intact.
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
    Set-Content -LiteralPath $resealScript -Value $resealPy -Encoding utf8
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

    # Record exact (PID, birth time) of any auxiliary Show Runtime node.exe started
    # during this rehearsal for $isoHome so post-tray-stop cleanup stops only recorded PIDs.
    foreach ($row in @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" -OperationTimeoutSec 10 -ErrorAction SilentlyContinue)) {
        $childPid = [int]$row.ProcessId
        if ($baselineNodePids.ContainsKey($childPid)) { continue }
        if ($row.CommandLine -and $row.CommandLine.IndexOf($isoHome, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $recordedAuxChildren += @{ pid = $childPid; birth = $row.CreationDate.ToUniversalTime() }
        }
    }

    # Phase 4: Live managed-mode vibe stop refusal from BOTH cmd.exe and PowerShell (pwsh + powershell.exe),
    # plus verification that Desktop tray stop (--expect-runtime-id) still stops the managed service!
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

    $pwshStop = Run-Captured (Get-Command pwsh.exe -ErrorAction Stop).Source @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', 'vibe stop; exit $LASTEXITCODE') @{ AVIBE_HOME = $null }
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

    # Phase 5: install.ps1 -Uninstall leaves Desktop trampoline in place; reinstall restores script mode!
    $report.phase = 'uninstall_and_reinstall'
    # Stop only the exact auxiliary Show Runtime PIDs recorded during this run (pinned handle + birth check).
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
    $uninstallRes = Run-Captured (Get-Command pwsh.exe).Source @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1'), '-Uninstall') @{ AVIBE_HOME = $null }
    if ($uninstallRes.exit -ne 0) {
        throw "install_ps1_uninstall_failed_$($uninstallRes.exit)"
    }
    if (-not (Test-Path -LiteralPath $trampCmd -PathType Leaf)) { throw 'uninstall_removed_desktop_trampoline' }
    if (-not ($uninstallRes.stdout.Contains("Avibe Desktop's vibe launcher remains at"))) {
        throw 'uninstall_missing_desktop_trampoline_notice'
    }
    $report.uninstall_kept_trampoline = $true

    $reinstallRes = Run-Captured (Get-Command pwsh.exe).Source @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $repoRoot 'install.ps1')) @{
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
    $managedByAfter = if ($verAfter.PSObject.Properties['managed_by']) { $verAfter.managed_by } else { $null }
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
        if ($desktopProc -and -not $desktopProc.HasExited) {
            $desktopProc.Kill()
            $desktopProc.WaitForExit(5000) | Out-Null
        }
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
    $json | Set-Content -LiteralPath $outPath -Encoding utf8
    Write-Output $json
}
if ($report.verdict -ne 'PASS') { exit 1 }
