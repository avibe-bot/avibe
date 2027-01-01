# Native installer & rollback transaction. The signed app owns this script and request.
# Only the app installation directory is copied/swapped; user/Runtime data is outside it.
param([string]$Request)
$ErrorActionPreference = 'Stop'
# Preload Windows PowerShell's own core modules by $PSHOME path to avoid slow
# command-discovery scans on machines with many modules. A failed preload is
# non-fatal so updates and rollbacks still fall back to normal module resolution.
foreach ($avibePsModule in @('Microsoft.PowerShell.Management', 'Microsoft.PowerShell.Utility', 'Microsoft.PowerShell.Security')) {
    try {
        Import-Module -Name "$PSHOME\Modules\$avibePsModule\$avibePsModule.psd1"
    } catch { }
}

function ConvertFrom-AvibeVerbatimPath([string]$Path) {
    if ([string]::IsNullOrEmpty($Path)) { return $Path }
    if ($Path.StartsWith('\\?\UNC\', [System.StringComparison]::OrdinalIgnoreCase)) {
        return '\\' + $Path.Substring(8)
    }
    if ($Path.StartsWith('\\?\', [System.StringComparison]::OrdinalIgnoreCase)) {
        return $Path.Substring(4)
    }
    return $Path
}

function Test-AvibeRealDirectory([string]$Path) {
    if ([string]::IsNullOrEmpty($Path) -or -not [IO.Directory]::Exists($Path)) { return $false }
    return (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -eq 0)
}

function Test-AvibeRealFile([string]$Path) {
    if ([string]::IsNullOrEmpty($Path) -or -not [IO.File]::Exists($Path)) { return $false }
    return (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -eq 0)
}

function Remove-AvibePathNoFollow([string]$Path) {
    if ([string]::IsNullOrEmpty($Path)) { return }
    $isDir = [IO.Directory]::Exists($Path)
    $isFile = [IO.File]::Exists($Path)
    if (-not $isDir -and -not $isFile) { return }
    $attrs = [IO.File]::GetAttributes($Path)
    if (($attrs -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        if ($isDir) { [IO.Directory]::Delete($Path, $false) } else { [IO.File]::Delete($Path) }
        return
    }
    if ($isDir) {
        foreach ($entry in [IO.Directory]::GetFileSystemEntries($Path)) {
            Remove-AvibePathNoFollow $entry
        }
        if (($attrs -band [IO.FileAttributes]::ReadOnly) -ne 0) {
            [IO.File]::SetAttributes($Path, ($attrs -band (-bnot [IO.FileAttributes]::ReadOnly)))
        }
        [IO.Directory]::Delete($Path, $false)
    } else {
        if (($attrs -band [IO.FileAttributes]::ReadOnly) -ne 0) {
            [IO.File]::SetAttributes($Path, ($attrs -band (-bnot [IO.FileAttributes]::ReadOnly)))
        }
        [IO.File]::Delete($Path)
    }
}

function Clear-AvibeDirectoryContentsNoFollow([string]$Directory, [switch]$AllowTopLevelJunction) {
    $ok = if ($AllowTopLevelJunction) { [IO.Directory]::Exists($Directory) } else { Test-AvibeRealDirectory $Directory }
    if (-not $ok) {
        throw "Refusing to clear non-real directory: $Directory"
    }
    foreach ($entry in [IO.Directory]::GetFileSystemEntries($Directory)) {
        Remove-AvibePathNoFollow $entry
    }
}

function Copy-AvibeDirectoryContentsNoFollow(
    [string]$Source,
    [string]$Destination,
    [switch]$AllowTopLevelSourceJunction,
    [switch]$AllowTopLevelDestinationJunction
) {
    $srcOk = if ($AllowTopLevelSourceJunction) { [IO.Directory]::Exists($Source) } else { Test-AvibeRealDirectory $Source }
    if (-not $srcOk) {
        throw "Copy source is not a real directory: $Source"
    }
    if (-not [IO.Directory]::Exists($Destination)) {
        [IO.Directory]::CreateDirectory($Destination) | Out-Null
    } else {
        $dstOk = if ($AllowTopLevelDestinationJunction) { [IO.Directory]::Exists($Destination) } else { Test-AvibeRealDirectory $Destination }
        if (-not $dstOk) {
            throw "Copy destination is not a real directory: $Destination"
        }
    }
    foreach ($entry in [IO.Directory]::GetFileSystemEntries($Source)) {
        $attrs = [IO.File]::GetAttributes($entry)
        if (($attrs -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing to follow reparse point during copy: $entry"
        }
        $target = Join-Path $Destination ([IO.Path]::GetFileName($entry))
        if (($attrs -band [IO.FileAttributes]::Directory) -ne 0) {
            Copy-AvibeDirectoryContentsNoFollow $entry $target
        } else {
            [IO.File]::Copy($entry, $target, $true)
        }
    }
}

function Move-AvibeDirRetry([string]$Source, [string]$Destination, [int]$Retries = 30, [int]$DelayMs = 200) {
    for ($i = 0; $i -lt $Retries; $i++) {
        try {
            [IO.Directory]::Move($Source, $Destination)
            return
        } catch {
            if ($i -eq ($Retries - 1)) { throw }
            Start-Sleep -Milliseconds $DelayMs
        }
    }
}

function Release-AvibeDirectoryCwd([string[]]$ProtectedDirs) {
    $cwd = [Environment]::CurrentDirectory.TrimEnd('\')
    foreach ($dir in $ProtectedDirs) {
        if ([string]::IsNullOrEmpty($dir)) { continue }
        $norm = $dir.TrimEnd('\')
        if ($cwd.Equals($norm, [StringComparison]::OrdinalIgnoreCase) -or
            $cwd.StartsWith($norm + '\', [StringComparison]::OrdinalIgnoreCase)) {
            [Environment]::CurrentDirectory = [IO.Path]::GetTempPath()
            return
        }
    }
}

function Invoke-AvibeSwapDirectory([string]$InstallDir, [string]$SourceDir, [string]$DisplacedDir) {
    if (-not (Test-AvibeRealDirectory $SourceDir)) { throw 'Swap source is not a real directory' }
    Release-AvibeDirectoryCwd @($InstallDir, $SourceDir, $DisplacedDir)
    Remove-AvibePathNoFollow $DisplacedDir
    $displaced = $false
    if ([IO.Directory]::Exists($InstallDir)) {
        if (-not (Test-AvibeRealDirectory $InstallDir)) { throw 'Install directory is not a real directory' }
        # R4: retry ONLY before $InstallDir moves.
        Move-AvibeDirRetry $InstallDir $DisplacedDir
        $displaced = $true
    }
    # R5: single immediate move with zero retry/delay; restore $DisplacedDir with retries on error.
    try {
        [IO.Directory]::Move($SourceDir, $InstallDir)
    } catch {
        $swapFailure = $_
        if ($displaced) {
            Move-AvibeDirRetry $DisplacedDir $InstallDir
        }
        throw $swapFailure
    }
    # R6: best-effort cleanup of the displaced tree.
    try { Remove-AvibePathNoFollow $DisplacedDir } catch { }
}

function Test-AvibeAuthenticode([string]$FilePath) {
    if (-not (Test-AvibeRealFile $FilePath)) {
        throw "Missing or non-real executable: $FilePath"
    }
    $sig = Get-AuthenticodeSignature -LiteralPath $FilePath
    if ($sig.Status -ne 'Valid' -or $sig.SignatureType -ne 'Authenticode' -or $null -eq $sig.SignerCertificate) {
        throw "Authenticode signature invalid: $FilePath ($($sig.Status))"
    }
    $cert = $sig.SignerCertificate
    if ($cert.GetNameInfo('SimpleName', $false) -cne 'YUHAO CHEN') {
        throw 'Unexpected Authenticode publisher'
    }
    $eku = @($cert.Extensions |
        Where-Object { $_.Oid.Value -eq '2.5.29.37' } |
        ForEach-Object { $_.EnhancedKeyUsages } |
        Where-Object { $_.Value -eq '1.3.6.1.5.5.7.3.3' })
    if ($eku.Count -eq 0) {
        throw 'Missing code-signing EKU'
    }
}

function Test-AvibeRollbackTree(
    [string]$TreeDir,
    [string]$ExeName,
    [string]$ExpectedVersion,
    [string]$ExpectedRuntimeId
) {
    if (-not (Test-AvibeRealDirectory $TreeDir)) { throw 'Rollback tree is not a real directory' }
    if ($ExpectedRuntimeId -cnotmatch '^[a-f0-9]{64}$') { throw 'Invalid expected runtime identity' }
    $exePath = Join-Path $TreeDir $ExeName
    if (-not (Test-AvibeRealFile $exePath)) { throw 'Rollback executable missing or non-real' }
    $info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($exePath)
    if ($info.ProductName -cne 'Avibe' -or $info.ProductVersion -cne $ExpectedVersion) {
        throw 'Rollback version mismatch'
    }
    Test-AvibeAuthenticode $exePath
    $cuDir = Join-Path $TreeDir 'computer-use'
    $cuDriver = Join-Path $cuDir 'cua-driver.exe'
    if ([IO.Directory]::Exists($cuDir) -or [IO.File]::Exists($cuDir)) {
        if (-not (Test-AvibeRealDirectory $cuDir)) { throw 'Rollback computer-use directory is not real' }
    }
    # Computer Use is optional (e.g. antivirus removed it before update): absence
    # never blocks rollback, while any entry present at cua-driver.exe must be signed.
    $cuDriverPresent = [IO.File]::Exists($cuDriver) -or [IO.Directory]::Exists($cuDriver)
    if (-not $cuDriverPresent) {
        try {
            $null = [IO.File]::GetAttributes($cuDriver)
            $cuDriverPresent = $true
        } catch {
            $ex = $_.Exception
            $notFound = $false
            while ($null -ne $ex) {
                if ($ex -is [IO.FileNotFoundException] -or $ex -is [IO.DirectoryNotFoundException]) {
                    $notFound = $true
                    break
                }
                $ex = $ex.InnerException
            }
            if (-not $notFound) { throw }
        }
    }
    if ($cuDriverPresent) {
        Test-AvibeAuthenticode $cuDriver
    }
    $rtDir = Join-Path $TreeDir 'runtime'
    if (-not (Test-AvibeRealDirectory $rtDir)) { throw 'Rollback runtime directory is not real' }
    $manifestPath = Join-Path $rtDir 'runtime-manifest.json'
    if (-not (Test-AvibeRealFile $manifestPath)) { throw 'Rollback runtime manifest missing or non-real' }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ([string]$manifest.archive_sha256 -cne $ExpectedRuntimeId) {
        throw 'Rollback runtime manifest identity mismatch'
    }
    $archiveName = [string]$manifest.archive
    if ([string]::IsNullOrEmpty($archiveName) -or $archiveName.Contains('\') -or $archiveName.Contains('/') -or $archiveName -in @('.', '..')) {
        throw 'Rollback runtime archive name invalid'
    }
    $archivePath = Join-Path $rtDir $archiveName
    if (-not (Test-AvibeRealFile $archivePath)) { throw 'Rollback runtime archive missing or non-real' }
    $actualHash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash
    if ($actualHash -ine $ExpectedRuntimeId) {
        throw 'Rollback runtime archive hash mismatch'
    }
}

# The signed shell creates a fresh private directory per install. Never reuse a
# ticket or infer ownership from a PID, a public HTTP endpoint, or a missing ack.
function Get-AvibeUpdateAppData {
    # Same Windows known folder and bundle identifier as Tauri app_local_data_dir.
    return Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'bot.avibe.desktop'
}

function New-AvibeUpdateHandoff($requestData) {
    if (-not $requestData.PSObject.Properties['handoff'] -or
        [string]::IsNullOrEmpty([string]$requestData.handoff)) { return $null }
    $directory = ConvertFrom-AvibeVerbatimPath ([string]$requestData.handoff)
    if (-not [IO.Path]::IsPathRooted($directory) -or -not (Test-AvibeRealDirectory $directory)) {
        throw 'Invalid update handoff directory'
    }
    $appData = Get-AvibeUpdateAppData
    $root = Join-Path $appData 'update-handoff'
    if (-not (Test-AvibeRealDirectory $appData) -or -not (Test-AvibeRealDirectory $root) -or
        [IO.Path]::GetFullPath([IO.Path]::GetDirectoryName($directory)) -ine [IO.Path]::GetFullPath($root)) {
        throw 'Update handoff is outside the app-local-data directory'
    }
    return @{
        Directory = $directory; Ticket = $null; TicketJson = $null; Clock = [Diagnostics.Stopwatch]::StartNew()
        AppData = $appData; TicketReadPending = $false
        NextRenew = 0; SuccessorStarted = $false; Acknowledged = $false; Finished = $false
        Disabled = $false; ReleaseAttempted = $false; LeaseUntil = 0; ValidTicket = $false
        Successor = $null; AckUntil = 0
    }
}

function Read-AvibeUpdateText([string]$Path, [int]$MaxBytes) {
    if (-not (Test-AvibeRealFile $Path)) { throw 'Update metadata must be a regular non-reparse file' }
    $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        if ($stream.Length -gt $MaxBytes) { throw 'Update metadata exceeds size limit' }
        $reader = [IO.StreamReader]::new($stream)
        try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Assert-AvibeUpdatePointer($handoff, $ticket) {
    # Match Rust's Ticket::read and trampoline pointer usability at acceptance.
    # Do not derive this path from ticket.home or ticket.runtime_root.
    $pointer = (Read-AvibeUpdateText (Join-Path $handoff.AppData 'current-runtime.json') 65536) | ConvertFrom-Json
    if (($pointer.schema_version -isnot [int] -and $pointer.schema_version -isnot [long]) -or
        $pointer.schema_version -ne 1) { throw 'Invalid Runtime pointer schema' }
    foreach ($name in @('runtime_version', 'runtime_id', 'runtime_root', 'python', 'node', 'npm_cli', 'backends_root', 'updated_at')) {
        if ($pointer.$name -isnot [string]) { throw 'Invalid Runtime pointer field' }
    }
    if ($pointer.runtime_id -cnotmatch '^[0-9a-f]{64}$' -or
        [string]::IsNullOrWhiteSpace($pointer.runtime_version) -or $pointer.runtime_version -match '[\r\n"\\]') {
        throw 'Invalid Runtime pointer identity'
    }
    # Compare the original strings, before stripping verbatim prefixes for
    # Win32 calls. Identity-only fallback must republish those original paths.
    foreach ($name in @('runtime_id', 'runtime_root', 'python')) {
        if (-not [string]::Equals($ticket.$name, $pointer.$name, [StringComparison]::Ordinal)) {
            throw 'Update ticket does not match the current Runtime pointer'
        }
    }
    $paths = @('runtime_root', 'python', 'node', 'npm_cli', 'backends_root')
    if ($null -ne $pointer.app_bundle_dir) { $paths += 'app_bundle_dir' }
    foreach ($name in $paths) {
        if ($pointer.$name -isnot [string] -or $pointer.$name -match '[\x00\r\n"%&|<>^!]') {
            throw 'Invalid Runtime pointer path'
        }
        $path = ConvertFrom-AvibeVerbatimPath $pointer.$name
        if ($path -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+(?:[\\/]|$))') {
            throw 'Runtime pointer path must be absolute'
        }
    }
    $runtimeRoot = [IO.Path]::GetFullPath((ConvertFrom-AvibeVerbatimPath $pointer.runtime_root)).TrimEnd('\')
    $python = [IO.Path]::GetFullPath((ConvertFrom-AvibeVerbatimPath $pointer.python))
    if (-not (Test-AvibeRealDirectory $runtimeRoot) -or
        -not (Test-AvibeRealFile (Join-Path $runtimeRoot '.avibe-runtime.json')) -or
        -not $python.StartsWith($runtimeRoot + '\', [StringComparison]::Ordinal) -or
        -not (Test-AvibeRealFile $python)) { throw 'Runtime pointer is not usable' }
    # Reject junctions/symlinks between the trusted root and the launcher too.
    $parent = [IO.Path]::GetDirectoryName($python)
    while ($parent -ine $runtimeRoot) {
        if (-not (Test-AvibeRealDirectory $parent)) { throw 'Runtime launcher traverses a reparse directory' }
        $parent = [IO.Path]::GetDirectoryName($parent)
    }
}

function Read-AvibeUpdateTicket($handoff, $requestData) {
    if ($null -eq $handoff -or $null -ne $handoff.Ticket) { return }
    $handoff.TicketReadPending = $false
    try {
        Read-AvibeUpdateTicketOnce $handoff $requestData
    } catch {
        # .NET invocation exceptions wrap IOExceptions on Windows PowerShell.
        # Only unsuccessful IO is retryable; parsed malformed content is final.
        $exception = $_.Exception
        while ($null -ne $exception) {
            if ($exception -is [IO.IOException] -and $exception -isnot [IO.PathTooLongException]) {
                $handoff.TicketReadPending = $true
                return
            }
            $exception = $exception.InnerException
        }
        throw
    }
}

function Read-AvibeUpdateTicketOnce($handoff, $requestData) {
    $path = Join-Path $handoff.Directory 'ticket.json'
    if (-not [IO.File]::Exists($path)) { return }
    $ticketJson = Read-AvibeUpdateText $path 16384
    $ticket = $ticketJson | ConvertFrom-Json
    if (-not $ticket.PSObject.Properties['lease_confirmed'] -or
        $ticket.lease_confirmed -isnot [bool]) { throw 'Invalid update handoff lease flag' }
    if ($ticket.PSObject.Properties['prepare_at_cut'] -and
        ($ticket.prepare_at_cut -isnot [bool] -or ($ticket.prepare_at_cut -and $ticket.lease_confirmed))) {
        throw 'Invalid update handoff timing'
    }
    foreach ($name in @('selector', 'token', 'instance', 'runtime_id', 'home', 'python', 'runtime_root',
                        'worker_holder', 'successor_holder', 'target_version', 'target_executable')) {
        if (-not $ticket.PSObject.Properties[$name] -or
            $ticket.$name -isnot [string] -or [string]::IsNullOrWhiteSpace($ticket.$name) -or
            $ticket.$name -match '[\x00-\x1f"]') { throw 'Invalid update handoff field' }
    }
    Assert-AvibeUpdatePointer $handoff $ticket
    # Freeze this accepted launcher for later IPC; Ready/adoption may republish
    # the pointer while the worker still needs to release its exact old holder.
    foreach ($name in @('home', 'python', 'runtime_root', 'target_executable')) {
        $ticket.$name = ConvertFrom-AvibeVerbatimPath $ticket.$name
        if (-not [IO.Path]::IsPathRooted($ticket.$name)) { throw 'Update handoff path must be absolute' }
    }
    if (-not (Test-AvibeRealFile $ticket.python) -or
        -not (Test-AvibeRealDirectory $ticket.runtime_root)) { throw 'Invalid update handoff launcher' }
    if ($ticket.selector -cne ([IO.DirectoryInfo]::new($handoff.Directory)).Name -or
        $ticket.target_version -cne $requestData.version -or
        [IO.Path]::GetFullPath($ticket.target_executable) -ine [IO.Path]::GetFullPath($requestData.executable) -or
        [IO.File]::Exists((Join-Path $handoff.Directory 'ack')) -or
        [IO.File]::Exists((Join-Path $handoff.Directory 'finished'))) {
        throw 'Update handoff does not match this installation'
    }
    $handoff.Ticket = $ticket
    $handoff.TicketJson = $ticketJson
    $handoff.ValidTicket = $true
}

function New-AvibeDrainStartInfo($ticket, [ValidateSet('renew', 'abort')][string]$operation) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $ticket.python
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $ticket.runtime_root
    # PS 5.1 has no ArgumentList. Quote each Windows argv value, including
    # trailing backslashes; ticket validation rejects embedded quotes/controls.
    $arguments = @('-I', '-B', '-m', 'vibe', '__desktop-update-drain', $operation,
                   $ticket.token, $ticket.runtime_id, $ticket.worker_holder, $ticket.instance)
    $info.Arguments = ($arguments | ForEach-Object {
        '"' + [regex]::Replace($_, '(\\+)$', '$1$1') + '"'
    }) -join ' '
    $info.EnvironmentVariables.Clear()
    foreach ($name in @('SystemRoot', 'WINDIR', 'TEMP', 'TMP')) {
        $value = [Environment]::GetEnvironmentVariable($name)
        if ($null -ne $value) { $info.EnvironmentVariables[$name] = $value }
    }
    $info.EnvironmentVariables['AVIBE_HOME'] = $ticket.home
    $info.EnvironmentVariables['AVIBE_DESKTOP_MANAGED_RUNTIME'] = '1'
    $info.EnvironmentVariables['AVIBE_DESKTOP_RUNTIME_ID'] = $ticket.runtime_id
    $info.EnvironmentVariables['AVIBE_DESKTOP_RUNTIME_ROOT'] = $ticket.runtime_root
    $info.EnvironmentVariables['AVIBE_DESKTOP_SHELL'] = '1'
    return $info
}

function Invoke-AvibeDrainReceipt(
    $handoff, [ValidateSet('renew', 'abort')][string]$operation,
    [ValidateRange(1, 5000)][int]$TimeoutMs = 5000
) {
    # 0 confirmed, 3 refusal, 2/4 unsupported, 5 ambiguous transport/timeout.
    # Abort gets its own short budget after renewal/ACK monitoring expires.
    $remaining = $TimeoutMs
    if ($operation -eq 'renew') {
        $remaining = [Math]::Min($remaining, 900000 - $handoff.Clock.ElapsedMilliseconds)
        if ($handoff.SuccessorStarted) {
            $remaining = [Math]::Min($remaining, $handoff.AckUntil - $handoff.Clock.ElapsedMilliseconds)
        }
    }
    if ($remaining -le 0) { return 5 }
    $process = [Diagnostics.Process]::new()
    try {
        $process.StartInfo = New-AvibeDrainStartInfo $handoff.Ticket $operation
        if (-not $process.Start()) { return 5 }
        if (-not $process.WaitForExit([int]$remaining)) {
            try { $process.Kill() } catch { }
            return 5
        }
        return $process.ExitCode
    } catch {
        return 5
    } finally {
        $process.Dispose()
    }
}

function Test-AvibeUpdateHandoffComplete($handoff) {
    if ($handoff.SuccessorStarted -and
        (Test-AvibeRealFile (Join-Path $handoff.Directory 'ack'))) {
        $handoff.Acknowledged = $true
    }
    if ($handoff.SuccessorStarted -and
        (Test-AvibeRealFile (Join-Path $handoff.Directory 'finished'))) {
        # Ready is terminal even if the old Controller vanished before attach.
        # It is deliberately not recorded as a drain/transfer acknowledgement.
        $handoff.Finished = $true
    }
    return ($handoff.Acknowledged -or $handoff.Finished)
}

function Stop-AvibeUpdateHandoff($handoff) {
    if ($null -ne $handoff -and $null -ne $handoff.Ticket -and
        $handoff.Ticket.lease_confirmed -and -not $handoff.ReleaseAttempted) {
        $handoff.ReleaseAttempted = $true
        # The server matches token + runtime + Controller instance + holder.
        # This cannot clear ownership already transferred to the successor.
        try {
            $null = Test-AvibeUpdateHandoffComplete $handoff
            # Ready alone does not transfer the fence (e.g. same-Runtime
            # adoption). Only ACK exempts this worker from releasing its holder.
            if (-not $handoff.Acknowledged) {
                $null = Invoke-AvibeDrainReceipt $handoff 'abort' -TimeoutMs 2000
            }
        } catch {
            # Optional drain transport must not change installation recovery.
            # Its server lease expires even when this last attempt cannot run.
        }
    }
}

function Write-AvibeHandoffUnconfirmed($handoff, [string]$reason) {
    $message = "Desktop update drain not confirmed ($reason); continuing the verified update."
    Write-Warning $message -WarningAction Continue
    if ($null -ne $handoff) {
        try {
            if (Test-AvibeRealDirectory $handoff.Directory) {
                [IO.File]::AppendAllText((Join-Path $handoff.Directory 'worker.log'),
                    ([DateTime]::UtcNow.ToString('o') + ' ' + $message + [Environment]::NewLine))
            }
        } catch { } # Diagnostic IO is not an installation failure.
    }
}

function Disable-AvibeUpdateHandoff($handoff, [string]$reason) {
    if ($null -eq $handoff -or $handoff.Disabled) { return }
    $handoff.Disabled = $true
    Write-AvibeHandoffUnconfirmed $handoff $reason
    Stop-AvibeUpdateHandoff $handoff
    if ($handoff.ValidTicket -and $handoff.Ticket.lease_confirmed) {
        # Keep the exact old generation pin available to the successor even
        # without a lease. Publication is atomic; the successor also tolerates
        # a failed attach if it read the earlier armed ticket before this write.
        $handoff.Ticket.lease_confirmed = $false
        $temporary = Join-Path $handoff.Directory ([Guid]::NewGuid().ToString() + '.tmp')
        try {
            # Do not republish Win32 path normalizations made for this worker.
            # The Rust successor checks the exact paths from the Runtime pointer.
            $identityTicket = $handoff.TicketJson | ConvertFrom-Json
            $identityTicket.lease_confirmed = $false
            [IO.File]::WriteAllText($temporary, ($identityTicket | ConvertTo-Json))
            [IO.File]::Replace($temporary, (Join-Path $handoff.Directory 'ticket.json'), "$temporary.previous")
        } catch {
            Write-AvibeHandoffUnconfirmed $handoff 'identity-only ticket publication unavailable'
        } finally {
            try { Remove-AvibePathNoFollow $temporary } catch { }
            try { Remove-AvibePathNoFollow "$temporary.previous" } catch { }
        }
    }
}

function Update-AvibeHandoff($handoff, $requestData) {
    if ($null -eq $handoff -or $handoff.Disabled) { return }
    try {
        Read-AvibeUpdateTicket $handoff $requestData
        if ($null -eq $handoff.Ticket -or $handoff.Ticket.prepare_at_cut -eq $true) { return }
        if (-not $handoff.Ticket.lease_confirmed) {
            Disable-AvibeUpdateHandoff $handoff 'identity-only ticket'
            return
        }
        if (Test-AvibeUpdateHandoffComplete $handoff) { return }
        if ($handoff.Clock.ElapsedMilliseconds -ge 900000) {
            Disable-AvibeUpdateHandoff $handoff 'lease monitoring deadline'
            return
        }
        if ($handoff.Clock.ElapsedMilliseconds -lt $handoff.NextRenew) { return }
        $attemptStarted = $handoff.Clock.ElapsedMilliseconds
        $result = Invoke-AvibeDrainReceipt $handoff 'renew'
        if ($handoff.SuccessorStarted) {
            if (Test-AvibeUpdateHandoffComplete $handoff) { return }
            if ($handoff.Successor.HasExited) {
                Disable-AvibeUpdateHandoff $handoff 'successor exited without confirmation'
                return
            }
        }
        # Retry ambiguity only within the last definitely confirmed 10s lease.
        # Starting time is conservative: the server renewed after launch.
        # Never retry refusal/unsupported, nor mint or revive a lease here.
        if ($result -eq 5) {
            $retryMs = [Math]::Min(5000, $handoff.LeaseUntil - $handoff.Clock.ElapsedMilliseconds - 100)
            if ($retryMs -gt 0) {
                $attemptStarted = $handoff.Clock.ElapsedMilliseconds
                $result = Invoke-AvibeDrainReceipt $handoff 'renew' -TimeoutMs ([int]$retryMs)
            }
        }
        if ($result -eq 0) {
            $handoff.LeaseUntil = $attemptStarted + 10000
            $handoff.NextRenew = $handoff.Clock.ElapsedMilliseconds + 3000
            return
        }
        # Transfer may precede the marker. Keep only a short observation window,
        # bounded also by the independent 15s successor wait and process exit.
        if ($handoff.SuccessorStarted) {
            $until = [Math]::Min($handoff.AckUntil, $handoff.Clock.ElapsedMilliseconds + 5000)
            while ($handoff.Clock.ElapsedMilliseconds -lt $until) {
                if (Test-AvibeUpdateHandoffComplete $handoff) { return }
                if ($handoff.Successor.HasExited) { break }
                Start-Sleep -Milliseconds 100
            }
            if (Test-AvibeUpdateHandoffComplete $handoff) { return }
        }
        Disable-AvibeUpdateHandoff $handoff "renew exit $result"
    } catch {
        Disable-AvibeUpdateHandoff $handoff 'invalid or unavailable receipt'
    }
}

function Wait-AvibeUpdateSuccessor($handoff, $requestData) {
    try {
        while (-not $handoff.Disabled) {
            # The exact launched process may exit after publishing a terminal
            # marker. Check markers first; never find a successor by PID/name.
            if (Test-AvibeUpdateHandoffComplete $handoff) {
                if (-not $handoff.Acknowledged) { Stop-AvibeUpdateHandoff $handoff }
                try { Remove-AvibePathNoFollow $handoff.Directory } catch { }
                return
            }
            if ($handoff.Successor.HasExited) {
                Disable-AvibeUpdateHandoff $handoff 'successor exited without confirmation'
                return
            }
            if ($handoff.Clock.ElapsedMilliseconds -ge $handoff.AckUntil) {
                Disable-AvibeUpdateHandoff $handoff 'successor confirmation deadline'
                return
            }
            Update-AvibeHandoff $handoff $requestData
            if (-not $handoff.Disabled) { Start-Sleep -Milliseconds 100 }
        }
    } catch {
        Disable-AvibeUpdateHandoff $handoff 'successor confirmation unavailable'
    }
}

function Wait-AvibeUpdateProcess($process, $handoff, $requestData) {
    $exitedAt = $null
    while ($true) {
        $exited = $null -eq $process -or $process.HasExited
        if ($exited -and $null -eq $exitedAt -and $null -ne $handoff) {
            $exitedAt = $handoff.Clock.ElapsedMilliseconds
        }
        Update-AvibeHandoff $handoff $requestData
        if ($exited -and ($null -eq $handoff -or $handoff.Disabled -or -not $handoff.TicketReadPending -or
            $handoff.Clock.ElapsedMilliseconds -ge $exitedAt + 2000)) { return }
        Start-Sleep -Milliseconds 100
    }
}

function Start-AvibeUpdateInstaller($requestData) {
    # Windows Start-Process -Wait covers descendants, unlike Process.HasExited.
    # Keep that existing wait in a runspace within this worker so the calling
    # thread can renew. No extra worker process or independently owned lifecycle.
    $pipeline = [PowerShell]::Create()
    $null = $pipeline.AddScript({
        param($installer, $directory)
        $ErrorActionPreference = 'Stop'
        try { Import-Module -Name "$PSHOME\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1" } catch { }
        $process = Start-Process -FilePath $installer -ArgumentList @('/S', '/UPDATE', "/D=$directory") -Wait -PassThru
        $process.WaitForExit()
        [pscustomobject]@{ ExitCode = $process.ExitCode }
    }).AddArgument($requestData.installer).AddArgument($requestData.directory)
    try {
        $pending = $pipeline.BeginInvoke()
    } catch {
        $pipeline.Dispose()
        throw
    }
    return @{ Pipeline = $pipeline; Pending = $pending; SafeToRestore = $false; ExitCode = $null }
}

function Wait-AvibeUpdateInstaller($installer, $handoff, $requestData) {
    while (-not $installer.Pending.IsCompleted) {
        Update-AvibeHandoff $handoff $requestData
        Start-Sleep -Milliseconds 100
    }
    try {
        $result = @($installer.Pipeline.EndInvoke($installer.Pending))
        if ($installer.Pipeline.HadErrors -or $result.Count -ne 1 -or
            $null -eq $result[0].ExitCode) { throw 'Installer completion not proven' }
        $installer.ExitCode = $result[0].ExitCode
        $installer.SafeToRestore = $true
    } finally {
        $installer.Pipeline.Dispose()
    }
    Update-AvibeHandoff $handoff $requestData
}

function Invoke-AvibeReplacement($requestData) {
    $hasRollbackBackup = $requestData.PSObject.Properties['rollbackBackup'] -and -not [string]::IsNullOrEmpty([string]$requestData.rollbackBackup)
    $backup = if ($hasRollbackBackup) { [string]$requestData.rollbackBackup } else { Join-Path $requestData.staging 'previous' }
    $ready = Join-Path $requestData.staging 'ready'
    $started = $false
    $handoff = $null
    $installerWait = $null
    $installerMayWrite = $false
    $successorStarted = $false
    $installationVerified = $false
    try {
        # Check installer identity before asking the running app to exit.
        $info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($requestData.installer)
        if ($info.ProductName -ne 'Avibe') { throw 'Installer product mismatch' }
        if ($info.ProductVersion -ne $requestData.version) { throw 'Installer version mismatch' }
        # Per-user NSIS installs are writable. Refuse elevation or a different scope.
        $probe = Join-Path $requestData.directory ([Guid]::NewGuid().ToString() + '.probe')
        try {
            [IO.File]::WriteAllText($probe, '')
            Remove-Item -LiteralPath $probe
        } catch {
            [IO.File]::WriteAllText((Join-Path $requestData.staging 'requires-host'), 'requires_host')
            throw 'requires_host'
        }
        if ($hasRollbackBackup) {
            if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory is not a real directory' }
            $parent = [IO.Path]::GetDirectoryName($requestData.directory)
            if (-not (Test-AvibeRealDirectory $parent)) { throw 'Install parent directory is not real' }
            if ([IO.Path]::GetDirectoryName($backup).TrimEnd('\') -ine $parent.TrimEnd('\')) {
                throw 'Rollback backup must reside beside the installation directory'
            }
            $backupStaging = "$backup.staging"
            Remove-AvibePathNoFollow $backupStaging
            try {
                Copy-AvibeDirectoryContentsNoFollow $requestData.directory $backupStaging
            } catch {
                # Disk full / IO error: delete partial copy before touching installation or ready.
                try { Remove-AvibePathNoFollow $backupStaging } catch { }
                throw
            }
            Remove-AvibePathNoFollow $backup
            Move-AvibeDirRetry $backupStaging $backup
        } else {
            Remove-AvibePathNoFollow $backup
            try {
                Copy-AvibeDirectoryContentsNoFollow $requestData.directory $backup -AllowTopLevelSourceJunction
            } catch {
                try { Remove-AvibePathNoFollow $backup } catch { }
                throw
            }
        }
        try { $handoff = New-AvibeUpdateHandoff $requestData } catch {
            Write-AvibeHandoffUnconfirmed $null 'invalid handoff directory'
        }
        [IO.File]::WriteAllText($ready, 'ready')
        if ($null -eq $handoff) {
            Wait-Process -Id $requestData.pid -ErrorAction SilentlyContinue
        } else {
            $oldShell = Get-Process -Id $requestData.pid -ErrorAction SilentlyContinue
            Wait-AvibeUpdateProcess $oldShell $handoff $requestData
            # Rust publishes before exiting. Absence now is explicitly the
            # unsupported old-controller path, never a claim that it drained.
            if ($null -eq $handoff.Ticket) { Disable-AvibeUpdateHandoff $handoff 'ticket absent after shell exit' }
        }
        $started = $true
        # /D is the final NSIS argument, with its entire remainder as the path.
        # No /R: this helper alone decides which application to restart.
        if ($null -eq $handoff -or $handoff.Disabled) {
            $installerProcess = Start-Process -FilePath $requestData.installer -ArgumentList @('/S', '/UPDATE', "/D=$($requestData.directory)") -Wait -PassThru
            $installerExitCode = $installerProcess.ExitCode
        } else {
            $installerMayWrite = $true
            $installerWait = Start-AvibeUpdateInstaller $requestData
            Wait-AvibeUpdateInstaller $installerWait $handoff $requestData
            $installerMayWrite = $false
            $installerExitCode = $installerWait.ExitCode
        }
        if ($installerExitCode -ne 0) { throw 'Installer failed' }
        if (-not (Test-Path -LiteralPath $requestData.executable)) { throw 'Installed executable missing' }
        $installed = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($requestData.executable)
        if ($installed.ProductVersion -ne $requestData.version) { throw 'Installed version mismatch' }
        $installationVerified = $true
        Update-AvibeHandoff $handoff $requestData
        if ($null -eq $handoff -or -not $handoff.ValidTicket) {
            Start-Process -FilePath $requestData.executable
            $successorStarted = $true
        } else {
            $quotedSelector = '"' + [regex]::Replace($handoff.Ticket.selector, '(\\+)$', '$1$1') + '"'
            $handoff.Successor = Start-Process -FilePath $handoff.Ticket.target_executable -ArgumentList @('--update-handoff', $quotedSelector) -PassThru
            $successorStarted = $true
            $handoff.SuccessorStarted = $true
            if (-not $handoff.Disabled -and $handoff.Ticket.prepare_at_cut -ne $true) {
                $handoff.AckUntil = $handoff.Clock.ElapsedMilliseconds + 15000
                Wait-AvibeUpdateSuccessor $handoff $requestData
            }
            # Unleased tickets remain until the successor reads its pin.
            # There is no worker lease to preserve or abort by waiting here.
        }
    } catch {
        $failure = $_
        Stop-AvibeUpdateHandoff $handoff
        if (-not $installationVerified -and $null -ne $handoff -and $null -ne $handoff.Ticket -and
            $handoff.Ticket.prepare_at_cut -eq $true) {
            # No lease was created. Discard the unused pin before restoring.
            try { Remove-AvibePathNoFollow $handoff.Directory } catch { }
        }
        # Only installation failure permits restoration. A verified app remains
        # installed even if launching it or optional handoff observation fails.
        # Receipt loss itself never interrupts the existing descendant wait.
        # Do not stop/dispose an unfinished wait pipeline: that is not evidence
        # that its installer descendants stopped. On failure the entry exits
        # this worker and leaves the installer and recovery artifacts intact.
        $installerActive = $installerMayWrite -and
            ($null -eq $installerWait -or -not $installerWait.SafeToRestore)
        if ($started -and -not $installerActive -and -not $successorStarted -and -not $installationVerified) {
            try {
                if (-not (Test-AvibeRealDirectory $backup)) { throw 'Complete backup missing; leaving installation untouched' }
                if ($hasRollbackBackup) {
                    # B2: sibling backup goes straight into $INSTDIR by rename (zero copy, zero disk-full risk).
                    $parent = [IO.Path]::GetDirectoryName($requestData.directory)
                    $displacedDir = Join-Path $parent '.avibe-rollback-displaced'
                    Invoke-AvibeSwapDirectory $requestData.directory $backup $displacedDir
                } else {
                    # B3/B4: parent may not be writable or $INSTDIR may be a top-level junction;
                    # empty $INSTDIR in place without deleting $INSTDIR itself.
                    if ([IO.Directory]::Exists($requestData.directory)) {
                        Clear-AvibeDirectoryContentsNoFollow $requestData.directory -AllowTopLevelJunction
                    } else {
                        [IO.Directory]::CreateDirectory($requestData.directory) | Out-Null
                    }
                    Copy-AvibeDirectoryContentsNoFollow $backup $requestData.directory -AllowTopLevelDestinationJunction
                }
                Start-Process -FilePath $requestData.executable
            } catch {
                $_ | Out-String | Set-Content -LiteralPath (Join-Path $requestData.staging 'restore-error.txt')
            }
        }
        throw $failure
    }
}

function Invoke-AvibeRollback($requestData) {
    $ready = Join-Path $requestData.staging 'ready'
    $backup = [string]$requestData.backup
    $expectedRuntimeId = if ($requestData.PSObject.Properties['expectedRuntimeId']) { [string]$requestData.expectedRuntimeId } else { '' }
    $parent = [IO.Path]::GetDirectoryName($requestData.directory)
    $exeName = [IO.Path]::GetFileName($requestData.executable)
    $started = $false
    $swapped = $false
    try {
        if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory is not a real directory' }
        if (-not (Test-AvibeRealDirectory $parent)) { throw 'Install parent directory is not real' }
        if ([IO.Path]::GetDirectoryName($backup).TrimEnd('\') -ine $parent.TrimEnd('\')) {
            throw 'Rollback backup must reside beside the installation directory'
        }
        # Check 1 (before ready): verify running binary + backup tree fail-closed.
        Test-AvibeAuthenticode $requestData.executable
        Test-AvibeRollbackTree $backup $exeName $requestData.version $expectedRuntimeId
        $probe = Join-Path $parent ('.avibe-rb-' + [Guid]::NewGuid().ToString() + '.probe')
        [IO.File]::WriteAllText($probe, '')
        Remove-Item -LiteralPath $probe
        [IO.File]::WriteAllText($ready, 'ready')
        Wait-Process -Id $requestData.pid -ErrorAction SilentlyContinue
        $started = $true
        # Check 2 (after wait, immediately before swap): re-verify install dir, parent, running exe, and backup.
        if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory changed before swap' }
        if (-not (Test-AvibeRealDirectory $parent)) { throw 'Install parent directory changed before swap' }
        Test-AvibeAuthenticode $requestData.executable
        Test-AvibeRollbackTree $backup $exeName $requestData.version $expectedRuntimeId
        $displacedDir = Join-Path $parent '.avibe-rollback-displaced'
        Invoke-AvibeSwapDirectory $requestData.directory $backup $displacedDir
        $swapped = $true
        # Check 3 (after swap, immediately before start): verify the installed restored tree before launching it.
        Test-AvibeRollbackTree $requestData.directory $exeName $requestData.version $expectedRuntimeId
        Start-Process -FilePath $requestData.executable
    } catch {
        $failure = $_
        if ($started -and (-not $swapped) -and (Test-AvibeRealFile $requestData.executable)) {
            try {
                Test-AvibeAuthenticode $requestData.executable
                Start-Process -FilePath $requestData.executable
            } catch { }
        }
        throw $failure
    }
}

# The transaction is dot-sourceable for hermetic native CI fixtures. The entry
# point, not the transaction, owns user dialogs and the temporary directory.
if ($MyInvocation.InvocationName -eq '.') { return }
$requestData = Get-Content -LiteralPath $Request -Raw -Encoding UTF8 | ConvertFrom-Json
foreach ($name in @('directory', 'executable', 'installer', 'staging', 'backup', 'rollbackBackup')) {
    if ($requestData.PSObject.Properties[$name] -and -not [string]::IsNullOrEmpty([string]$requestData.$name)) {
        $requestData.$name = ConvertFrom-AvibeVerbatimPath ([string]$requestData.$name)
    }
}
$action = if ($requestData.PSObject.Properties['action']) { [string]$requestData.action } else { 'install' }
[Environment]::CurrentDirectory = [IO.Path]::GetTempPath()
try {
    if ($action -eq 'rollback') {
        Invoke-AvibeRollback $requestData
    } else {
        Invoke-AvibeReplacement $requestData
    }
    Remove-AvibePathNoFollow $requestData.staging
} catch {
    $_ | Out-String | Set-Content -LiteralPath (Join-Path $requestData.staging 'error.txt')
    if ($action -ne 'rollback' -and (Test-Path -LiteralPath (Join-Path $requestData.staging 'ready'))) {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show($requestData.errorMessage, $requestData.errorTitle) | Out-Null
    }
    exit 1
}
