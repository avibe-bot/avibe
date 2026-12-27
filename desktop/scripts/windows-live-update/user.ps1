param([Parameter(Mandatory)][string] $Root)
# Ordinary-user worker. Only safe structured observations leave this profile.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$data = Get-Content -LiteralPath (Join-Path $Root 'input.json') -Raw | ConvertFrom-Json -AsHashtable
$scenario = if ($data.ContainsKey('scenario') -and $data['scenario']) { [string]$data['scenario'] } else { 'update' }
if ($scenario -cnotin 'update', 'rollback') { throw 'invalid_live_scenario' }
$work = Join-Path $Root 'worker'
$report = [ordered]@{ mode = $data.mode; scenario = $scenario; verdict = 'NOT RUN'; phase = 'ordinary_user'; committed = $false; reason = $null;
    observations = [ordered]@{}; handoff = [ordered]@{ request = $false; installer_exit = $null; sharing_violation = $false;
        helper_error = $null; restore_error = $null; dialog = $null; saw_rollback_backup = $false; saw_rollback_record = $false; snapshots = @() };
    rollback_handoff = [ordered]@{ request = $false; helper_pid = $null; helper_error = $null; restore_error = $null; dialog = $null;
        saw_failed_starts_1 = $false; observed_states = @(); snapshots = @() } }
$helper = $null; $installer = $null; $requestDir = $null; $oldPid = $null; $rollbackHelper = $null; $rollbackRequestDir = $null; $targetPid = $null
$sentinelPath = $null; $sentinelSha = $null; $appDataRoot = $null; $installParent = $null
$committedToNativeJourney = $false
$knownRollbackStates = @('pending_verification', 'swapping', 'rolled_back', 'refused_database_incompatible', 'rollback_failed')
$desktopVersionPattern = '^(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})(?:-rc\.[1-9][0-9]{0,3})?$'
$blockedTargetPythons = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
$processes = [Collections.Generic.List[Diagnostics.Process]]::new()
function Save-Journey {
    $next = Join-Path $work 'journey.next'
    $report | ConvertTo-Json -Depth 16 | Set-Content -LiteralPath $next -Encoding utf8
    [IO.File]::Move($next, (Join-Path $work 'journey.json'), $true)
}
function Mark-Committed {
    if (!$committedToNativeJourney) {
        $script:committedToNativeJourney = $true
        $report.committed = $true
        # Once Update has been clicked, any subsequent crash, validation failure, or
        # watchdog timeout must persist as FAIL rather than inheriting NOT RUN.
        $report.verdict = 'FAIL'
    }
}
function Enter-Phase([string] $Phase) {
    $report.phase = $Phase
    if ($Phase -ceq 'native_handoff') { Mark-Committed }
    Save-Journey
}
function Run-Child([string] $File, [string[]] $Arguments, [int] $Seconds) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $File; $psi.WorkingDirectory = $work; $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    foreach ($arg in $Arguments) { $psi.ArgumentList.Add($arg) }
    $child = [Diagnostics.Process]::Start($psi)
    $null = $child.SafeHandle
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync(); $stderr = $child.StandardError.ReadToEndAsync()
        if (!$child.WaitForExit(1000 * $Seconds)) { throw 'child_deadline_exhausted' }
        return @{ exit = $child.ExitCode; text = $stdout.GetAwaiter().GetResult() }
    } finally {
        if (!$child.HasExited) { $child.Kill(); $null = $child.WaitForExit(5000) }
        $child.Dispose()
    }
}
function Pinned-Process($Row) {
    $p = $null
    try {
        $p = [Diagnostics.Process]::GetProcessById([int]$Row.ProcessId)
        $null = $p.SafeHandle
        $birth = $p.StartTime.ToUniversalTime(); $birth = $birth.AddTicks(-($birth.Ticks % 10))
        if ($p.HasExited -or $birth -ne $Row.CreationDate.ToUniversalTime() -or $p.Path -ne $Row.ExecutablePath) { $p.Dispose(); return }
        $processes.Add($p)
        return $p
    } catch { if ($p) { $p.Dispose() }; return }
}
function Start-Desktop {
    $p = Start-Process -FilePath $shell -WorkingDirectory $install -PassThru
    $null = $p.SafeHandle
    $processes.Add($p)
    return $p
}
function Loopback-Origin([string] $DesktopVersion) {
    $manifest = Get-Content -LiteralPath (Join-Path $install 'runtime\runtime-manifest.json') -Raw | ConvertFrom-Json -AsHashtable
    if ($manifest.archive_sha256 -notmatch '^[a-f0-9]{64}$' -or $manifest.runtime_version -notmatch '^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:rc[1-9][0-9]{0,3})?$' -or
        $manifest.python_entrypoint -ne 'python/python.exe') { throw 'installed_runtime_manifest_unexpected' }
    $slot = Join-Path $runtimeRoot (Join-Path $manifest.runtime_version $manifest.archive_sha256.Substring(0, 16))
    $python = Join-Path $slot $manifest.python_entrypoint
    if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'bundled_python_missing' }
    $r = Run-Child $python @('-I', '-B', '-m', 'vibe', 'desktop', 'endpoint', '--json') 45
    if ($r.exit -ne 0) { throw 'bundled_endpoint_command_failed' }
    $descriptor = $r.text | ConvertFrom-Json -AsHashtable
    $uri = [uri]$descriptor.origin
    if ($uri.Scheme -ne 'http' -or $uri.Host -ne '127.0.0.1' -or $uri.UserInfo -or $uri.PathAndQuery -ne '/' -or $uri.Fragment) {
        throw 'runtime_origin_not_loopback'
    }
    return $uri.GetLeftPart([UriPartial]::Authority)
}
function Wait-Runtime($Desktop, [string] $Version, [string] $InstalledVersion) {
    $origin = Loopback-Origin $InstalledVersion
    $deadline = (Get-Date).AddSeconds(150)
    do {
        $Desktop.Refresh()
        if ($Desktop.HasExited) { throw 'desktop_exited_before_runtime_ready' }
        try {
            $health = Invoke-RestMethod -Uri "$origin/health" -TimeoutSec 4 -MaximumRedirection 0
            $info = Invoke-RestMethod -Uri "$origin/api/version" -TimeoutSec 4 -MaximumRedirection 0
            if ($health.status -eq 'ok' -and $info.current -ceq $Version -and $info.managed_by -eq 'desktop') {
                $report.observations[$report.phase] = @{ pid = $Desktop.Id; file_version = $InstalledVersion; runtime_version = $Version;
                    health = 'ok'; managed_by = 'desktop' }
                Save-Journey
                return $origin
            }
        } catch { }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    throw 'bundled_runtime_health_or_version_unproven'
}
function Get-PanelWindow($Desktop) {
    $deadline = (Get-Date).AddSeconds(25)
    do {
        $Desktop.Refresh()
        if ($Desktop.HasExited) { throw 'native_window_not_visible' }
        $window = $Desktop.MainWindowHandle
        $visible = [LiveUpdateWindow]::HasVisibleWindow($window, $Desktop.Id)
        $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
        if ($visible -and $listeners.Count) { break }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    if (!$visible) { throw 'native_window_not_visible' }
    if (!$listeners.Count -or @($listeners | Where-Object { $_.LocalAddress -notin '127.0.0.1', '::1' }).Count) {
        throw 'cdp_listener_not_loopback'
    }
    return $window
}
function Read-Panel([string] $Action, [string] $Version, [int] $Seconds, [long] $PreviousCheck = 0, [string] $Channel = '', [string] $CheckAction = '', [string] $Origin = '') {
    $argv = @((Join-Path $Root 'cdp.mjs'), '--port', "$port", '--action', $Action, '--current-version', $Version, '--seconds', "$Seconds")
    if ($Action -eq 'workbench') { $argv += @('--origin', $Origin) }
    if ($Action -eq 'install') {
        $argv += @('--channel', $Channel, '--target-version', $data.runtime, "--previous-check=$PreviousCheck")
        if ($CheckAction) { $argv += @('--check-action', $CheckAction) }
    }
    $r = Run-Child $data.node $argv ($Seconds + 12)
    $receipt = $r.text | ConvertFrom-Json -AsHashtable
    $report.observations[$report.phase + '_' + $Action] = $receipt
    if ($Action -eq 'install' -and $receipt.ContainsKey('check_clicked') -and $receipt['check_clicked'] -eq $true) {
        $report.observations.explicit_check_dispatched = 'Trusted Desktop panel > Check for updates'
    }
    if ($Action -eq 'install' -and $receipt.ContainsKey('update_clicked') -and $receipt['update_clicked'] -eq $true) {
        Mark-Committed
    }
    Save-Journey
    if ($r.exit -ne 0 -or !$receipt.ok) { throw $receipt.reason }
    if ($Action -notin 'workbench', 'account' -and $receipt.current -cne $Version) { throw 'panel_version_mismatch' }
    return $receipt
}
function Open-Panel($Desktop, [string] $Version, [string] $ProductVersion, [string] $Origin) {
    # Wait for the shell to leave the bootstrap card (Settings… enabled) and
    # mount the Workbench document so File > avibe.bot is never dispatched
    # into a half-loaded page before DesktopClientPresentation mounts.
    $window = Get-PanelWindow $Desktop
    $deadline = (Get-Date).AddSeconds(25)
    $menuReady = $false
    do {
        $Desktop.Refresh()
        if ($Desktop.HasExited) { throw 'native_window_not_visible' }
        $window = $Desktop.MainWindowHandle
        $menuReady = [LiveUpdateWindow]::IsWorkbenchMenuReady($window, $Desktop.Id)
        if ($menuReady) { break }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    if (!$menuReady) { throw 'native_workbench_menu_not_ready' }
    $null = Read-Panel 'workbench' $Version 25 0 '' '' $Origin
    if (![LiveUpdateWindow]::OpenAccount($window, $Desktop.Id)) { throw 'native_account_menu_unavailable' }
    $null = Read-Panel 'account' $Version 25
    if (![LiveUpdateWindow]::OpenUpdates($window, $Desktop.Id, $ProductVersion)) { throw 'native_update_menu_unavailable' }
    return (Read-Panel 'verify' $Version 25)
}
function Error-Category([string] $Path) {
    try {
        $text = Get-Content -LiteralPath $Path -TotalCount 20 -ErrorAction Stop | Out-String
        if ($text -match '(?i)file (?:is )?in use|being used by another process|sharing violation|WinError\s*32|0x80070020') { return 'sharing_violation' }
        if ($text -match '(?i)error opening file for writing') { return 'error_opening_file_for_writing' }
        if ($text -match '(?i)Installer failed') { return 'installer_failed' }
        if ($text -match '(?i)Installed version mismatch') { return 'installed_version_mismatch' }
        if ($text -match '(?i)Installer product mismatch|Installer version mismatch') { return 'installer_identity_mismatch' }
        if ($text -match '(?i)access (?:is )?denied') { return 'access_denied' }
        if ($text -match '(?i)requires_host') { return 'requires_host' }
        return 'other_error_present'
    } catch { return }
}
function Observe-Handoff {
    # Bind a staging directory to the exact old PID, path and expected version.
    # Compare command lines privately; never record them, raw files or dialogs.
    if (!$requestDir) {
        foreach ($dir in @(Get-ChildItem -LiteralPath $env:TEMP -Directory -Filter 'avibe-update-*' -ErrorAction SilentlyContinue)) {
            try {
                $r = Get-Content -LiteralPath (Join-Path $dir.FullName 'request.json') -Raw | ConvertFrom-Json -AsHashtable
                if ($r.pid -ne $oldPid -or $r.version -cne $data.target -or ($r.executable -replace '^\\\\\?\\', '') -ne $shell) { continue }
                $script:requestDir = $dir.FullName
                $report.handoff.request = $true
                break
            } catch { }
        }
    }
    $targetPyPrefix = if ($scenario -ceq 'rollback') { (Join-Path $runtimeRoot $data.runtime) + '\' } else { $null }
    $rows = @(Get-CimInstance Win32_Process -Filter "Name='avibe-desktop.exe' OR Name='powershell.exe' OR Name='update.exe' OR Name='cua-driver.exe' OR Name='python.exe'" -OperationTimeoutSec 5)
    $snapshot = @(); $newDesktop = $null
    foreach ($row in $rows) {
        $role = $null
        if ($row.ExecutablePath -eq $shell) { $role = 'avibe-desktop.exe' }
        elseif ($row.ExecutablePath -eq (Join-Path $install 'computer-use\cua-driver.exe')) { $role = 'cua-driver.exe' }
        elseif ($row.ExecutablePath -and $row.Name -eq 'python.exe' -and $row.ExecutablePath.StartsWith($runtimeRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
            if ($targetPyPrefix -and $row.ExecutablePath.StartsWith($targetPyPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'rollback_target_python_executed_despite_deny'
            }
            $role = 'bundled-python.exe'
        }
        elseif ($requestDir -and $row.Name -eq 'powershell.exe' -and $row.CommandLine -and $row.CommandLine.Contains((Join-Path $requestDir 'install.ps1'), [StringComparison]::OrdinalIgnoreCase)) {
            $role = 'updater-powershell.exe'
            if (!$helper) { $script:helper = Pinned-Process $row; if ($helper) { $report.handoff.helper_pid = $helper.Id } }
        } elseif ($requestDir -and $row.ExecutablePath -eq (Join-Path $requestDir 'update.exe')) {
            $role = 'update.exe'
            if (!$installer) { $script:installer = Pinned-Process $row; if ($installer) { $report.handoff.installer_pid = $installer.Id } }
        }
        if ($role) {
            $snapshot += @{ pid = [int]$row.ProcessId; parent = [int]$row.ParentProcessId; image = $role }
            if ($role -eq 'update.exe' -or $role -eq 'updater-powershell.exe') {
                $dialog = [LiveUpdateWindow]::DialogEvidence([int]$row.ProcessId)
                if ($dialog) { $report.handoff.dialog = $dialog }
            }
            if ($role -eq 'avibe-desktop.exe' -and $row.ProcessId -ne $oldPid -and $row.ParentProcessId -eq $report.handoff['helper_pid']) {
                $newDesktop = $row
            }
        }
    }
    if ($requestDir) {
        foreach ($pair in @(@('helper_error', 'error.txt'), @('restore_error', 'restore-error.txt'))) {
            $category = Error-Category (Join-Path $requestDir $pair[1])
            if ($category) { $report.handoff[$pair[0]] = $category }
        }
    }
    if ($installParent -and (Test-Path -LiteralPath (Join-Path $installParent '.avibe-rollback-previous'))) {
        $report.handoff.saw_rollback_backup = $true
    }
    if ($appDataRoot -and (Test-Path -LiteralPath (Join-Path $appDataRoot 'update-rollback.json') -PathType Leaf)) {
        $report.handoff.saw_rollback_record = $true
    }
    if ($installer -and $installer.HasExited) { $report.handoff.installer_exit = $installer.ExitCode }
    if ('sharing_violation' -in @($report.handoff.helper_error, $report.handoff.restore_error, $report.handoff.dialog)) { $report.handoff.sharing_violation = $true }
    $last = ConvertTo-Json -InputObject @($snapshot | Sort-Object pid) -Compress
    if (!$report.handoff.snapshots.Count -or $last -ne $report.handoff.snapshots[-1].key) {
        $report.handoff.snapshots = @($report.handoff.snapshots | Select-Object -Last 39) + @(@{ at = [DateTime]::UtcNow.ToString('o'); processes = $snapshot; key = $last })
        Save-Journey
    }
    return $newDesktop
}
function Read-RollbackRecord {
    $path = Join-Path $appDataRoot 'update-rollback.json'
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable -NoEnumerate
        if ($raw -isnot [hashtable]) { return @{ __invalid_type = $true } }
        return $raw
    } catch { return $null }
}
function Safe-RollbackState($Record) {
    if ($null -eq $Record -or $Record -isnot [hashtable] -or $Record.ContainsKey('__invalid_type')) { return 'invalid_record_type' }
    if (!$Record.ContainsKey('state') -or $Record['state'] -isnot [string]) { return 'invalid_state_value' }
    $st = [string]$Record['state']
    if ($st -cin $knownRollbackStates) { return $st }
    return 'invalid_state_value'
}
function Is-ExactJsonInteger($Value) {
    return ($Value -is [int] -or $Value -is [long])
}
function Read-SkippedVersionInfo {
    $path = Join-Path $appDataRoot 'update-skipped.json'
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { return @{ exists = $false; valid_string = $false; value = $null; safe_value = $null } }
    try {
        # -NoEnumerate prevents PowerShell from unwrapping single-element JSON arrays like ["3.2.15-rc.24"].
        $raw = Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json -NoEnumerate
        if ($raw -is [string]) {
            $safe = if ($raw -cmatch $desktopVersionPattern) { $raw } else { 'invalid_version_value' }
            return @{ exists = $true; valid_string = $true; value = $raw; safe_value = $safe }
        }
        return @{ exists = $true; valid_string = $false; value = $null; safe_value = 'invalid_version_type' }
    } catch {
        return @{ exists = $true; valid_string = $false; value = $null; safe_value = 'unreadable_skipped_file' }
    }
}
function Assert-NoTargetPythonRunning {
    $targetPrefix = (Join-Path $runtimeRoot $data.runtime) + '\'
    foreach ($row in @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -OperationTimeoutSec 5 -ErrorAction Stop)) {
        if ($row.ExecutablePath -and $row.ExecutablePath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'rollback_target_python_executed_despite_deny'
        }
    }
}
function Observe-RollbackHandoff([int] $FailedTargetPid, [string] $ExpectedPrevTarget) {
    $rec = Read-RollbackRecord
    if ($rec -and !$rec.ContainsKey('__invalid_type')) {
        $safeState = Safe-RollbackState $rec
        if ($safeState -cnotin @($report.rollback_handoff.observed_states)) {
            $report.rollback_handoff.observed_states = @($report.rollback_handoff.observed_states) + @($safeState)
        }
        if ($rec.ContainsKey('failed_starts') -and (Is-ExactJsonInteger $rec['failed_starts']) -and [long]$rec['failed_starts'] -ge 1) {
            $report.rollback_handoff.saw_failed_starts_1 = $true
        }
    }
    if (!$rollbackRequestDir) {
        foreach ($dir in @(Get-ChildItem -LiteralPath $env:TEMP -Directory -Filter 'avibe-rollback-*' -ErrorAction SilentlyContinue)) {
            try {
                $r = Get-Content -LiteralPath (Join-Path $dir.FullName 'request.json') -Raw | ConvertFrom-Json -AsHashtable -NoEnumerate
                if ($r -isnot [hashtable] -or !$r.ContainsKey('action') -or $r['action'] -isnot [string] -or $r['action'] -cne 'rollback' -or
                    !$r.ContainsKey('pid') -or !(Is-ExactJsonInteger $r['pid']) -or [int]$r['pid'] -ne $FailedTargetPid -or
                    !$r.ContainsKey('version') -or $r['version'] -isnot [string] -or $r['version'] -cne $ExpectedPrevTarget -or
                    !$r.ContainsKey('executable') -or $r['executable'] -isnot [string] -or ($r['executable'] -replace '^\\\\\?\\', '') -ne $shell) { continue }
                $script:rollbackRequestDir = $dir.FullName
                $report.rollback_handoff.request = $true
                break
            } catch { }
        }
    }
    $targetPrefix = (Join-Path $runtimeRoot $data.runtime) + '\'
    $rows = @(Get-CimInstance Win32_Process -Filter "Name='avibe-desktop.exe' OR Name='powershell.exe' OR Name='cua-driver.exe' OR Name='python.exe'" -OperationTimeoutSec 5)
    $snapshot = @(); $restoredCandidates = @()
    foreach ($row in $rows) {
        $role = $null
        if ($row.ExecutablePath -eq $shell) { $role = 'avibe-desktop.exe' }
        elseif ($row.ExecutablePath -eq (Join-Path $install 'computer-use\cua-driver.exe')) { $role = 'cua-driver.exe' }
        elseif ($row.ExecutablePath -and $row.Name -eq 'python.exe' -and $row.ExecutablePath.StartsWith($runtimeRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
            if ($row.ExecutablePath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'rollback_target_python_executed_despite_deny'
            }
            $role = 'bundled-python.exe'
        }
        elseif ($rollbackRequestDir -and $row.Name -eq 'powershell.exe' -and $row.CommandLine -and $row.CommandLine.Contains((Join-Path $rollbackRequestDir 'install.ps1'), [StringComparison]::OrdinalIgnoreCase)) {
            $role = 'rollback-powershell.exe'
            if (!$rollbackHelper) { $script:rollbackHelper = Pinned-Process $row; if ($rollbackHelper) { $report.rollback_handoff.helper_pid = $rollbackHelper.Id } }
        }
        if ($role) {
            $snapshot += @{ pid = [int]$row.ProcessId; parent = [int]$row.ParentProcessId; image = $role }
            if ($role -eq 'rollback-powershell.exe') {
                $dialog = [LiveUpdateWindow]::DialogEvidence([int]$row.ProcessId)
                if ($dialog) { $report.rollback_handoff.dialog = $dialog }
            }
            if ($role -eq 'avibe-desktop.exe' -and [int]$row.ProcessId -ne $oldPid -and [int]$row.ProcessId -ne $FailedTargetPid) {
                $restoredCandidates += $row
            }
        }
    }
    if ($rollbackRequestDir) {
        foreach ($pair in @(@('helper_error', 'error.txt'), @('restore_error', 'restore-error.txt'))) {
            $category = Error-Category (Join-Path $rollbackRequestDir $pair[1])
            if ($category) { $report.rollback_handoff[$pair[0]] = $category }
        }
    }
    $last = ConvertTo-Json -InputObject @($snapshot | Sort-Object pid) -Compress
    if (!$report.rollback_handoff.snapshots.Count -or $last -ne $report.rollback_handoff.snapshots[-1].key) {
        $report.rollback_handoff.snapshots = @($report.rollback_handoff.snapshots | Select-Object -Last 39) + @(@{ at = [DateTime]::UtcNow.ToString('o'); processes = $snapshot; key = $last })
        Save-Journey
    }
    return $restoredCandidates
}
function Block-TargetRuntimeExecutionWhileInstallerRunning {
    # Runs ONLY during `native_handoff` while the pinned NSIS installer (`$installer`)
    # is still alive and BEFORE target `B` launches: denies only NTFS `ExecuteFile` (`0x20`)
    # on target's unpacked `python.exe` once `--prepare-runtime` publishes the slot.
    # Never kills processes (kills belong solely to post-verdict cleanup in `run.ps1`).
    if (!$installer) { return }
    $installer.Refresh()
    if ($installer.HasExited) { return }
    $targetVersionDir = Join-Path $runtimeRoot $data.runtime
    if (!(Test-Path -LiteralPath $targetVersionDir -PathType Container)) { return }
    $sid = [Security.Principal.SecurityIdentifier]::new($data.sid)
    $denyRule = [Security.AccessControl.FileSystemAccessRule]::new($sid, [Security.AccessControl.FileSystemRights]::ExecuteFile, 'Deny')
    foreach ($slotDir in @(Get-ChildItem -LiteralPath $targetVersionDir -Directory -ErrorAction SilentlyContinue)) {
        $py = Join-Path $slotDir.FullName 'python\python.exe'
        if (!(Test-Path -LiteralPath $py -PathType Leaf)) { continue }
        if ($blockedTargetPythons.Contains($py)) { continue }
        $installer.Refresh()
        if ($installer.HasExited) { return }
        $acl = Get-Acl -LiteralPath $py
        $acl.AddAccessRule($denyRule)
        Set-Acl -LiteralPath $py -AclObject $acl
        $null = $blockedTargetPythons.Add($py)
        # Re-verify pinned installer is still running AFTER Set-Acl completes so an
        # installer exit during Set-Acl cannot earn the pre-exit ordering flag.
        $installer.Refresh()
        if ($installer.HasExited) { throw 'rollback_obstacle_missed_installer_window' }
        Assert-NoTargetPythonRunning
        $report.observations.rollback_obstacle_applied = $true
        $report.observations.rollback_obstacle_before_installer_exit = $true
        $report.observations.rollback_blocked_python_count = $blockedTargetPythons.Count
        Save-Journey
    }
}
function Wait-RollbackArtifacts([bool] $ExpectRolledBack, [string] $PrevTarget, [string] $TargetVersion, [string] $RollbackReqDir) {
    $deadline = (Get-Date).AddSeconds(35)
    $lastSnap = $null
    do {
        $backupExists = Test-Path -LiteralPath (Join-Path $installParent '.avibe-rollback-previous')
        $backupStagingExists = Test-Path -LiteralPath (Join-Path $installParent '.avibe-rollback-previous.staging')
        $displacedExists = Test-Path -LiteralPath (Join-Path $installParent '.avibe-rollback-displaced')
        $anyRollbackSibling = @(Get-ChildItem -LiteralPath $installParent -Force -Filter '.avibe-rollback-*' -ErrorAction Stop).Count -gt 0
        # Independently enumerate ALL `avibe-rollback-*` entries under the disposable TEMP; enumeration errors are fatal.
        $tempRollbackEntries = @(Get-ChildItem -LiteralPath $env:TEMP -Force -Filter 'avibe-rollback-*' -ErrorAction Stop)
        $anyTempRollback = $tempRollbackEntries.Count -gt 0
        $stagingExists = [bool]($RollbackReqDir -and (Test-Path -LiteralPath $RollbackReqDir)) -or $anyTempRollback
        $recordPath = Join-Path $appDataRoot 'update-rollback.json'
        $recordExists = Test-Path -LiteralPath $recordPath -PathType Leaf
        $rec = Read-RollbackRecord
        $skippedInfo = Read-SkippedVersionInfo
        $cleanDirs = (!$backupExists -and !$backupStagingExists -and !$displacedExists -and !$anyRollbackSibling -and !$stagingExists)
        $recordOk = if ($ExpectRolledBack) {
            ($null -ne $rec -and $rec -is [hashtable] -and !$rec.ContainsKey('__invalid_type') -and
                $rec.ContainsKey('state') -and $rec['state'] -is [string] -and $rec['state'] -ceq 'rolled_back' -and
                $rec.ContainsKey('from_version') -and $rec['from_version'] -is [string] -and $rec['from_version'] -ceq $PrevTarget -and
                $rec.ContainsKey('to_version') -and $rec['to_version'] -is [string] -and $rec['to_version'] -ceq $TargetVersion -and
                $rec.ContainsKey('failed_starts') -and (Is-ExactJsonInteger $rec['failed_starts']) -and [long]$rec['failed_starts'] -eq 1 -and
                $skippedInfo.valid_string -and $skippedInfo.value -ceq $TargetVersion)
        } else {
            (!$recordExists -and (!$skippedInfo.exists -or ($skippedInfo.valid_string -and $skippedInfo.value -cne $TargetVersion)))
        }
        $lastSnap = [ordered]@{
            expect_rolled_back = $ExpectRolledBack
            backup_exists = $backupExists
            backup_staging_exists = $backupStagingExists
            displaced_exists = $displacedExists
            any_rollback_sibling = $anyRollbackSibling
            temp_rollback_count = $tempRollbackEntries.Count
            staging_exists = $stagingExists
            record_exists = $recordExists
            record_state = if ($recordExists) { Safe-RollbackState $rec } else { $null }
            skipped_version = $skippedInfo.safe_value
        }
        if ($cleanDirs -and $recordOk) {
            $report.observations.rollback_cleanup = $lastSnap
            Save-Journey
            return
        }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    $report.observations.rollback_cleanup = $lastSnap
    Save-Journey
    if ($ExpectRolledBack) { throw 'rollback_artifacts_not_settled' }
    throw 'update_rollback_leftovers_not_cleaned'
}
function Invoke-LocalService {
    param(
        [Parameter(Mandatory)][string] $Uri,
        [Parameter(Mandatory)][string] $Method,
        [Parameter(Mandatory)][string] $Path,
        [int] $TimeoutSec = 10,
        [hashtable] $Headers,
        [string] $ContentType,
        [string] $Body,
        [object] $WebSession,
        [ref] $OutSession
    )
    $params = @{ Uri = $Uri; Method = $Method; TimeoutSec = $TimeoutSec; MaximumRedirection = 0 }
    if ($PSBoundParameters.ContainsKey('Headers')) { $params.Headers = $Headers }
    if ($PSBoundParameters.ContainsKey('ContentType')) { $params.ContentType = $ContentType }
    if ($PSBoundParameters.ContainsKey('Body')) { $params.Body = $Body }
    if ($PSBoundParameters.ContainsKey('WebSession')) { $params.WebSession = $WebSession }
    $localSession = $null
    if ($PSBoundParameters.ContainsKey('OutSession')) { $params.SessionVariable = 'localSession' }
    try {
        $result = Invoke-RestMethod @params
        if ($PSBoundParameters.ContainsKey('OutSession')) { $OutSession.Value = $localSession }
        return $result
    } catch {
        $exc = $_.Exception
        $resp = if ($exc -and $exc.PSObject.Properties['Response']) { $exc.Response } else { $null }
        if ($null -ne $resp) {
            $status = $null
            try { $status = [int]$resp.StatusCode } catch { }
            $errBody = ''
            if ($null -ne $_.ErrorDetails -and -not [string]::IsNullOrEmpty($_.ErrorDetails.Message)) {
                $errBody = [string]$_.ErrorDetails.Message
            } elseif ($null -ne $resp.Content) {
                try { $errBody = [string]$resp.Content.ReadAsStringAsync().GetAwaiter().GetResult() } catch { $errBody = '' }
            }
            if ($errBody.Length -gt 500) { $errBody = $errBody.Substring(0, 500) }
            $report.observations.local_http_error = [ordered]@{
                method = $Method
                path = $Path
                status = $status
                body = $errBody
            }
            Save-Journey
            if ($null -ne $status -and $status -ge 100 -and $status -le 599) {
                throw "local_http_$status"
            }
        }
        throw
    }
}
function Verify-UserData([string] $OriginUrl) {
    $cfgAfter = Invoke-LocalService -Uri "$OriginUrl/api/config" -Method 'Get' -Path '/api/config' -TimeoutSec 10
    $savedCwd = if ($cfgAfter.runtime -and $cfgAfter.runtime.default_cwd) { [IO.Path]::GetFullPath([string]$cfgAfter.runtime.default_cwd) } else { '' }
    if ($cfgAfter.setup_completed -ne $true -or $savedCwd -ine [IO.Path]::GetFullPath($work)) { throw 'user_config_not_preserved_after_update' }
    if (!(Test-Path -LiteralPath $sentinelPath -PathType Leaf)) { throw 'user_sentinel_missing' }
    $actualSentinelSha = (Get-FileHash -LiteralPath $sentinelPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualSentinelSha -cne $sentinelSha) { throw 'user_sentinel_sha256_mismatch' }
    $report.observations.user_data_preserved = $true
    $report.observations.sentinel_preserved = $true
    Save-Journey
}
function Invoke-DeliberateQuit($Desktop, [string] $OriginUrl) {
    $Desktop.Refresh()
    if (![LiveUpdateWindow]::Quit($Desktop.MainWindowHandle, $Desktop.Id)) { throw 'native_quit_menu_unavailable' }
    $stop = $false; $deadline = (Get-Date).AddSeconds(45)
    while (!$Desktop.WaitForExit(250) -and (Get-Date) -lt $deadline) {
        if (!$stop) { $stop = [LiveUpdateWindow]::StopRuntime($Desktop.Id) }
    }
    if (!$stop -or !$Desktop.HasExited -or $Desktop.ExitCode -ne 0) { throw 'native_quit_and_stop_unproven' }
    $deadline = (Get-Date).AddSeconds(30); $down = $false
    do {
        try { $null = Invoke-RestMethod -Uri "$OriginUrl/health" -TimeoutSec 2 -MaximumRedirection 0 }
        catch { $down = $true; break }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    if (!$down) { throw 'runtime_still_answering_after_stop' }
    $report.observations.deliberate_quit = @{ pid = $Desktop.Id; exit = $Desktop.ExitCode; stop_runtime = $true; health_disconnected = $true }
    Save-Journey
}

try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if ($identity.User.Value -ne $data.sid -or $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'ordinary_user_token_required' }
    $env:USERPROFILE = [Environment]::GetFolderPath('UserProfile'); $env:HOME = $env:USERPROFILE
    $env:LOCALAPPDATA = [Environment]::GetFolderPath('LocalApplicationData'); $env:APPDATA = [Environment]::GetFolderPath('ApplicationData')
    if (!$env:USERPROFILE -or !$env:LOCALAPPDATA -or !$env:APPDATA) { throw 'fresh_user_profile_unavailable' }
    $env:TEMP = Join-Path $env:LOCALAPPDATA 'Temp'; $env:TMP = $env:TEMP
    New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
    Add-Type -Path (Join-Path $Root 'Native.cs')
    $report.observations.ordinary_user = $true
    Enter-Phase 'install_previous'
    $setup = Run-Child $data.previous @('/S') 240
    $report.observations.previous_installer_exit = $setup.exit
    if ($setup.exit -ne 0) { throw 'previous_installer_nonzero' }
    $links = @(Get-ChildItem -LiteralPath ([Environment]::GetFolderPath('Programs')) -Recurse -File -Filter 'Avibe.lnk')
    if ($links.Count -ne 1) { throw 'default_start_menu_shortcut_not_unique' }
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($links[0].FullName)
    $shell = [IO.Path]::GetFullPath($shortcut.TargetPath)
    if (!$shell.StartsWith($env:LOCALAPPDATA + '\', [StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetFileName($shell) -ne 'avibe-desktop.exe') { throw 'default_per_user_install_unproven' }
    $prevTarget = if ($data.ContainsKey('previous_target') -and $data['previous_target']) { [string]$data['previous_target'] } else { '3.2.11' }
    $prevRuntime = if ($data.ContainsKey('previous_runtime') -and $data['previous_runtime']) { [string]$data['previous_runtime'] } else { '3.2.11' }
    $prevMode = if ($data.ContainsKey('previous_mode') -and $data['previous_mode']) { [string]$data['previous_mode'] } else { 'stable' }
    if (([Diagnostics.FileVersionInfo]::GetVersionInfo($shell)).ProductVersion -cne $prevTarget) { throw 'installed_previous_version_mismatch' }
    if ($data.ContainsKey('previous_shell_sha256') -and $data['previous_shell_sha256']) {
        $installedPrevSha = (Get-FileHash -LiteralPath $shell -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($installedPrevSha -cne [string]$data['previous_shell_sha256']) { throw 'installed_previous_shell_bytes_mismatch' }
    }
    if ((Get-AuthenticodeSignature -LiteralPath $shell).Status -ne 'Valid') { throw 'installed_previous_authenticode_invalid' }
    $install = Split-Path -Parent $shell
    $installParent = Split-Path -Parent $install
    $appDataRoot = Join-Path $env:LOCALAPPDATA 'bot.avibe.desktop'
    $runtimeRoot = Join-Path $appDataRoot 'runtime'
    $probe = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try { $probe.Start(); $port = $probe.LocalEndpoint.Port } finally { $probe.Stop() }
    $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = "--remote-debugging-port=$port --remote-debugging-address=127.0.0.1"
    Enter-Phase 'previous_runtime'
    $old = Start-Desktop; $oldPid = $old.Id
    $origin = Wait-Runtime $old $prevRuntime $prevTarget
    Enter-Phase 'gui_preflight'
    # Complete only first-run setup in the disposable Runtime, through its
    # product HTTP API. No sign-in, provider, update API or mock feed.
    $session = $null
    $csrf = Invoke-LocalService -Uri "$origin/api/csrf-token" -Method 'Get' -Path '/api/csrf-token' -Headers @{ Origin = $origin } -OutSession ([ref]$session) -TimeoutSec 10
    $null = Invoke-LocalService -Uri "$origin/api/config" -Method 'Post' -Path '/api/config' -ContentType 'application/json' -Headers @{ Origin = $origin; 'X-Vibe-CSRF-Token' = $csrf.csrf_token } `
        -WebSession $session -Body (@{ setup_completed = $true; runtime = @{ default_cwd = $work } } | ConvertTo-Json) -TimeoutSec 30
    $sentinelDir = Join-Path $env:USERPROFILE '.avibe\state'
    New-Item -ItemType Directory -Path $sentinelDir -Force | Out-Null
    $sentinelPath = Join-Path $sentinelDir 'windows-live-sentinel.json'
    @{ previous = $prevTarget; target = $data.target; scenario = $scenario; nonce = [guid]::NewGuid().ToString('N') } |
        ConvertTo-Json | Set-Content -LiteralPath $sentinelPath -Encoding utf8
    $sentinelSha = (Get-FileHash -LiteralPath $sentinelPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $before = Open-Panel $old $prevRuntime $prevTarget $origin
    Enter-Phase 'live_offer_and_click'
    $expectedFreshPrereleases = ($prevMode -ceq 'rc')
    if ($before.prereleases -ne $expectedFreshPrereleases -or $before.auto_update -ne $false) { throw 'update_fresh_preferences_unproven' }
    $baselineCheck = if ($null -ne $before.checked_at_ms) { [long]$before.checked_at_ms } else { 0L }
    if ($data.mode -ceq 'stable' -and $data.check_action -ceq 'stable_explicit_check') {
        $report.observations.prerelease_opt_in = $false
        Save-Journey
        # Keep the shipped Stable defaults (prereleases off, auto-update off)
        # and allow second-resolution check receipts to differ before clicking.
        Start-Sleep -Milliseconds 1100
        $old.Refresh()
        if ($old.HasExited) { throw 'desktop_exited_before_explicit_check' }
        $receipt = Read-Panel 'install' $prevRuntime 100 $baselineCheck 'stable' 'stable_explicit_check'
        if ($receipt.check_clicked -ne $true -or $receipt.check_via -cne 'Trusted Desktop panel > Check for updates' -or
            $null -eq $receipt.check_baseline_ms -or [long]$receipt.check_baseline_ms -lt $baselineCheck) {
            throw 'stable_explicit_check_unproven'
        }
        $effectiveBaseline = [long]$receipt.check_baseline_ms
        if ($receipt.channel -cne 'stable' -or $receipt.check_action -cne 'stable_explicit_check' -or
            $receipt.prerelease_opt_in -ne $false -or $receipt.prereleases -ne $false -or $receipt.auto_update -ne $false -or
            $receipt.update_clicked -ne $true -or $receipt.offered -cne $data.runtime -or
            !$receipt.checked_at -or $null -eq $receipt.checked_at_ms -or [long]$receipt.checked_at_ms -le $effectiveBaseline) {
            throw 'exact_offer_click_unproven'
        }
        $report.observations.offer_path = 'explicit check (Trusted Desktop panel > Check for updates), prerelease opt-in off'
        Save-Journey
    } elseif ($data.check_action -ceq 'rc_explicit_check' -and $data.mode -in 'rc', 'stable') {
        $report.observations.prerelease_opt_in = $false
        Save-Journey
        # An RC predecessor already defaults to the Test channel (prereleases on,
        # auto-update off), which offers both newer RCs and superseding stable
        # releases; trigger an explicit check from the trusted Desktop panel.
        Start-Sleep -Milliseconds 1100
        $old.Refresh()
        if ($old.HasExited) { throw 'desktop_exited_before_explicit_check' }
        $receipt = Read-Panel 'install' $prevRuntime 100 $baselineCheck $data.mode 'rc_explicit_check'
        if ($receipt.check_clicked -ne $true -or $receipt.check_via -cne 'Trusted Desktop panel > Check for updates' -or
            $null -eq $receipt.check_baseline_ms -or [long]$receipt.check_baseline_ms -lt $baselineCheck) {
            throw 'stable_explicit_check_unproven'
        }
        $effectiveBaseline = [long]$receipt.check_baseline_ms
        if ($receipt.channel -cne $data.mode -or $receipt.check_action -cne 'rc_explicit_check' -or
            $receipt.prerelease_opt_in -ne $false -or $receipt.prereleases -ne $true -or $receipt.auto_update -ne $false -or
            $receipt.update_clicked -ne $true -or $receipt.offered -cne $data.runtime -or
            !$receipt.checked_at -or $null -eq $receipt.checked_at_ms -or [long]$receipt.checked_at_ms -le $effectiveBaseline) {
            throw 'exact_offer_click_unproven'
        }
        $report.observations.offer_path = 'explicit check (Trusted Desktop panel > Check for updates), RC predecessor already on Test channel'
        Save-Journey
    } elseif ($data.mode -ceq 'rc' -and $data.check_action -ceq 'prerelease_opt_in') {
        # The shipped native channel menu persists Test and immediately checks
        # interactively. Allow second-resolution check receipts to differ.
        Start-Sleep -Milliseconds 1100
        $old.Refresh()
        if (!$old.HasExited -and [LiveUpdateWindow]::OptIntoPrereleases($old.MainWindowHandle, $old.Id)) {
            $report.observations.prerelease_opt_in_dispatched = 'File > Get Pre-release Updates'
            Save-Journey
        } else { throw 'native_prerelease_menu_unavailable' }
        $receipt = Read-Panel 'install' $prevRuntime 100 $baselineCheck 'rc' 'prerelease_opt_in'
        if ($receipt.channel -cne 'rc' -or $receipt.check_action -cne 'prerelease_opt_in' -or
            $receipt.prerelease_opt_in -ne $true -or $receipt.update_clicked -ne $true -or
            $receipt.prereleases -ne $true -or $receipt.auto_update -ne $false -or $receipt.offered -cne $data.runtime -or
            !$receipt.checked_at -or $null -eq $receipt.checked_at_ms -or [long]$receipt.checked_at_ms -le $baselineCheck) {
            throw 'exact_offer_click_unproven'
        }
        $report.observations.offer_path = 'prerelease opt-in (File > Get Pre-release Updates)'
        Save-Journey
    } else { throw 'invalid_update_check_path' }
    Enter-Phase 'native_handoff'
    $deadline = (Get-Date).AddMinutes(5)
    $new = $null
    do {
        $candidate = Observe-Handoff
        if ($scenario -ceq 'rollback') {
            Block-TargetRuntimeExecutionWhileInstallerRunning
        }
        if ($report.handoff.helper_error -or $report.handoff.restore_error -or $report.handoff.dialog -or
            ($null -ne $report.handoff.installer_exit -and $report.handoff.installer_exit -ne 0)) { throw 'native_installer_or_rollback_failed' }
        if ($candidate -and $old.HasExited -and $report.handoff.installer_exit -eq 0 -and
            ([Diagnostics.FileVersionInfo]::GetVersionInfo($shell)).ProductVersion -ceq $data.target) {
            $new = Pinned-Process $candidate
            if ($new) { break }
        }
        Start-Sleep -Milliseconds $(if ($scenario -ceq 'rollback') { 50 } else { 250 })
    } while ((Get-Date) -lt $deadline)
    if (!$new) {
        if (([Diagnostics.FileVersionInfo]::GetVersionInfo($shell)).ProductVersion -ceq $data.target) { throw 'target_installed_but_handoff_evidence_missing' }
        throw 'native_update_target_not_running'
    }
    $actual = (Get-FileHash -LiteralPath $shell -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -cne $data.target_shell_sha256) { throw 'installed_target_signed_shell_bytes_mismatch' }
    $report.handoff.old_pid = $old.Id; $report.handoff.new_pid = $new.Id
    $report.handoff.old_process_gone = $old.HasExited
    $relaunchedPids = [Collections.Generic.HashSet[int]]::new()
    $null = $relaunchedPids.Add($new.Id)
    foreach ($snap in @($report.handoff.snapshots)) {
        foreach ($proc in @($snap.processes)) {
            if ($proc.image -eq 'avibe-desktop.exe' -and $proc.pid -ne $old.Id -and $proc.parent -eq $report.handoff['helper_pid']) {
                $null = $relaunchedPids.Add([int]$proc.pid)
            }
        }
    }
    $report.handoff.relaunch_count = $relaunchedPids.Count
    $report.handoff.target_shell_sha256 = $actual
    $targetPid = $new.Id
    if ($scenario -ceq 'rollback') {
        if (!$report.observations.Contains('rollback_obstacle_before_installer_exit') -or !$report.observations['rollback_obstacle_before_installer_exit']) {
            throw 'rollback_obstacle_missed_installer_window'
        }
        if (!$report.handoff.saw_rollback_backup -and !(Test-Path -LiteralPath (Join-Path $installParent '.avibe-rollback-previous'))) {
            throw 'previous_missing_rollback_backup'
        }
        if (!$report.handoff.saw_rollback_record -and !(Test-Path -LiteralPath (Join-Path $appDataRoot 'update-rollback.json') -PathType Leaf)) {
            throw 'previous_missing_rollback_record'
        }
        Enter-Phase 'rollback_handoff'
        $deadline = (Get-Date).AddMinutes(5)
        $restored = $null
        do {
            $candidates = @(Observe-RollbackHandoff $new.Id $prevTarget)
            if ($report.rollback_handoff.helper_error -or $report.rollback_handoff.restore_error -or $report.rollback_handoff.dialog) {
                throw 'native_rollback_helper_failed'
            }
            $new.Refresh()
            if ($candidates.Count -gt 1) { throw 'rollback_multiple_desktop_processes' }
            $shellVer = if (Test-Path -LiteralPath $shell -PathType Leaf) {
                try { ([Diagnostics.FileVersionInfo]::GetVersionInfo($shell)).ProductVersion } catch { $null }
            } else { $null }
            if ($candidates.Count -eq 1 -and $new.HasExited -and $shellVer -ceq $prevTarget -and
                $report.rollback_handoff.request -and $null -ne $report.rollback_handoff.helper_pid -and
                [int]$candidates[0].ParentProcessId -eq [int]$report.rollback_handoff.helper_pid) {
                $restored = Pinned-Process $candidates[0]
                if ($restored) { break }
            }
            Start-Sleep -Milliseconds 100
        } while ((Get-Date) -lt $deadline)
        if (!$restored) { throw 'native_rollback_restored_not_running' }
        if (!$report.rollback_handoff.saw_failed_starts_1) { throw 'rollback_two_launch_wait_unproven' }
        $restoredSha = (Get-FileHash -LiteralPath $shell -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($restoredSha -cne [string]$data['previous_shell_sha256']) { throw 'restored_previous_shell_bytes_mismatch' }
        if ((Get-AuthenticodeSignature -LiteralPath $shell).Status -ne 'Valid') { throw 'restored_previous_authenticode_invalid' }
        $report.rollback_handoff.target_pid = $new.Id
        $report.rollback_handoff.restored_pid = $restored.Id
        $report.rollback_handoff.target_process_gone = $new.HasExited
        $report.rollback_handoff.restored_shell_sha256 = $restoredSha
        Save-Journey
        Enter-Phase 'rollback_runtime'
        $origin = Wait-Runtime $restored $prevRuntime $prevTarget
        Enter-Phase 'rollback_cleanup'
        Wait-RollbackArtifacts $true $prevTarget $data.target ([string]$rollbackRequestDir)
        Verify-UserData $origin
        $liveDesktops = @(Get-CimInstance Win32_Process -Filter "Name='avibe-desktop.exe'" -OperationTimeoutSec 5 |
            Where-Object { $_.ExecutablePath -eq $shell })
        if ($liveDesktops.Count -ne 1 -or [int]$liveDesktops[0].ProcessId -ne $restored.Id) { throw 'rollback_single_desktop_unproven' }
        $targetPrefix = (Join-Path $runtimeRoot $data.runtime) + '\'
        $prevPrefix = (Join-Path $runtimeRoot $prevRuntime) + '\'
        $pyRows = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -OperationTimeoutSec 5)
        $targetPy = @($pyRows | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase) })
        $prevPy = @($pyRows | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prevPrefix, [StringComparison]::OrdinalIgnoreCase) })
        if ($targetPy.Count -gt 0) { throw 'rollback_target_runtime_still_running' }
        if ($prevPy.Count -lt 1) { throw 'rollback_previous_runtime_missing' }
        $report.observations.rollback_process_check = @{ desktop_count = $liveDesktops.Count; prev_python_count = $prevPy.Count; target_python_count = $targetPy.Count }
        Save-Journey
        Enter-Phase 'rollback_gui'
        # Proves restored Workbench + Trusted Updates panel health (does not require a
        # specific UI rollback-notice status literal so pre-#6360 and post-#6360 RCs both pass).
        $afterRollbackPanel = Open-Panel $restored $prevRuntime $prevTarget $origin
        if ($afterRollbackPanel['current'] -cne $prevRuntime -or $afterRollbackPanel['panel_view'] -cne 'trusted_shell' -or $afterRollbackPanel['bridge_error'] -ne $false) {
            throw 'rollback_gui_panel_unproven'
        }
        $report.observations.rollback_gui_verified = @{
            current = $afterRollbackPanel['current']
            panel_view = $afterRollbackPanel['panel_view']
            status_observed = $afterRollbackPanel['status']
        }
        Save-Journey
        Enter-Phase 'deliberate_quit'
        Invoke-DeliberateQuit $restored $origin
        $report.verdict = 'PASS'; $report.phase = 'complete'
    } else {
        Enter-Phase 'target_runtime'
        $origin = Wait-Runtime $new $data.runtime $data.target
        Wait-RollbackArtifacts $false $prevTarget $data.target ''
        Verify-UserData $origin
        Enter-Phase 'target_gui'
        $null = Open-Panel $new $data.runtime $data.target $origin
        Enter-Phase 'deliberate_quit'
        Invoke-DeliberateQuit $new $origin
        Enter-Phase 'relaunch_runtime'
        $again = Start-Desktop
        if ($again.Id -in @($old.Id, $new.Id) -or ([Diagnostics.FileVersionInfo]::GetVersionInfo($shell)).ProductVersion -cne $data.target) { throw 'deliberate_relaunch_identity_unproven' }
        $origin = Wait-Runtime $again $data.runtime $data.target
        # A deliberate relaunch must reopen the native main window, not navigate
        # to Account/Updates a second time. This check does not use CDP.
        Enter-Phase 'relaunch_window'
        $deadline = (Get-Date).AddSeconds(25)
        do {
            $again.Refresh()
            $windows = @([LiveUpdateWindow]::TopLevelWindows($again.Id))
            $main = @($windows | Where-Object { $_.desktop_main })
            $reason = if ($again.HasExited) { 'relaunch_desktop_exited' }
                elseif ($main.Count -eq 0) { 'relaunch_main_window_missing' }
                elseif ($main.Count -gt 1) { 'relaunch_main_window_ambiguous' }
                elseif ($main[0].minimized) { 'relaunch_main_window_minimized' }
                elseif (!$main[0].visible -or $main[0].cloaked -eq $true) { 'relaunch_main_window_hidden' }
                elseif ($main[0].on_screen -eq $false) { 'relaunch_main_window_off_screen' }
                elseif ($null -eq $main[0].on_screen -or $null -eq $main[0].cloaked) { 'relaunch_main_window_state_unavailable' }
                else { $null }
            # Neither a screen nor a window capture has a verified personal-text
            # mask. Persist only the PID-scoped window list; never capture pixels.
            $report.observations.relaunch_window = @{
                pid = $again.Id; ok = ($null -eq $reason); reason = $reason
                windows = $windows; screenshot = 'omitted_no_verified_personal_text_mask'
            }
            Save-Journey
            if (!$reason -or $again.HasExited) { break }
            Start-Sleep -Milliseconds 500
        } while ((Get-Date) -lt $deadline)
        if ($reason) { throw $reason }
        $report.verdict = 'PASS'; $report.phase = 'complete'
    }
} catch {
    $message = $_.Exception.Message
    $report.reason = if ($message -cmatch '^[a-z][a-z0-9_]{2,79}$') { $message } else { $_.Exception.GetType().Name }
    $report.error_line = $_.InvocationInfo.ScriptLineNumber
    if ($report.phase -eq 'native_handoff') { try { $null = Observe-Handoff } catch { } }
    if ($report.phase -eq 'rollback_handoff' -and $targetPid) { try { $null = Observe-RollbackHandoff $targetPid $prevTarget } catch { } }
    try {
        $live = @()
        foreach ($row in @(Get-CimInstance Win32_Process -Filter "Name='avibe-desktop.exe' OR Name='python.exe' OR Name='powershell.exe' OR Name='update.exe'" -OperationTimeoutSec 5 -ErrorAction SilentlyContinue)) {
            $exePath = [string]$row.ExecutablePath
            if (!$exePath) { continue }
            $prodVer = $null
            if (Test-Path -LiteralPath $exePath -PathType Leaf) {
                try { $prodVer = ([Diagnostics.FileVersionInfo]::GetVersionInfo($exePath)).ProductVersion } catch { }
            }
            $runtimeSlot = $null
            if ($exePath -match '\\bot\.avibe\.desktop\\runtime\\([^\\]+)\\') { $runtimeSlot = $Matches[1] }
            if ($row.Name -eq 'avibe-desktop.exe' -or $runtimeSlot -or $row.Name -eq 'update.exe') {
                $live += @{ pid = [int]$row.ProcessId; name = [string]$row.Name; product_version = $prodVer; runtime_version = $runtimeSlot }
            }
        }
        $report.observations.live_processes_on_error = $live
    } catch { }
    if (!$committedToNativeJourney -and ($report.phase -in 'gui_preflight', 'ordinary_user' -or
        $report.reason -in 'update_offer_absent', 'update_wrong_offer', 'update_button_or_exact_offer_changed',
            'update_check_failed', 'update_held_by_cutover', 'stable_check_not_actionable',
            'stable_explicit_check_unproven', 'update_fresh_check_receipt_unproven',
            'update_stable_channel_not_observed', 'update_test_channel_not_observed',
            'update_auto_setting_changed' -or
        ($report.phase -eq 'live_offer_and_click' -and $report.reason -ne 'exact_offer_click_unproven'))) {
        $report.verdict = 'NOT RUN'
    } else { $report.verdict = 'FAIL' }
} finally {
    if ($blockedTargetPythons.Count -gt 0) {
        try {
            $sid = [Security.Principal.SecurityIdentifier]::new($data.sid)
            $denyRule = [Security.AccessControl.FileSystemAccessRule]::new($sid, [Security.AccessControl.FileSystemRights]::ExecuteFile, 'Deny')
            foreach ($py in @($blockedTargetPythons)) {
                if (Test-Path -LiteralPath $py -PathType Leaf) {
                    $acl = Get-Acl -LiteralPath $py
                    $null = $acl.RemoveAccessRule($denyRule)
                    Set-Acl -LiteralPath $py -AclObject $acl
                }
            }
        } catch { }
    }
    foreach ($p in $processes) { $p.Dispose() }
    Save-Journey
}
if ($report.verdict -ne 'PASS') { exit 1 }
