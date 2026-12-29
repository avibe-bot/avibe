# Native installer & rollback transaction. The signed app owns this script and request.
# Only the app installation directory is copied/swapped; user/Runtime data is outside it.
param([string]$Request)
$ErrorActionPreference = 'Stop'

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
    [string]$ExpectedRuntimeId,
    [bool]$RequireDriver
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
    if ($RequireDriver -or [IO.File]::Exists($cuDriver) -or [IO.Directory]::Exists($cuDriver)) {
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

function Invoke-AvibeReplacement($requestData) {
    $hasRollbackBackup = $requestData.PSObject.Properties['rollbackBackup'] -and -not [string]::IsNullOrEmpty([string]$requestData.rollbackBackup)
    $backup = if ($hasRollbackBackup) { [string]$requestData.rollbackBackup } else { Join-Path $requestData.staging 'previous' }
    $ready = Join-Path $requestData.staging 'ready'
    $started = $false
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
        [IO.File]::WriteAllText($ready, 'ready')
        Wait-Process -Id $requestData.pid -ErrorAction SilentlyContinue
        $started = $true
        # /D is the final NSIS argument, with its entire remainder as the path.
        # No /R: this helper alone decides which application to restart.
        $installerProcess = Start-Process -FilePath $requestData.installer -ArgumentList @('/S', '/UPDATE', "/D=$($requestData.directory)") -Wait -PassThru
        if ($installerProcess.ExitCode -ne 0) { throw 'Installer failed' }
        if (-not (Test-Path -LiteralPath $requestData.executable)) { throw 'Installed executable missing' }
        $installed = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($requestData.executable)
        if ($installed.ProductVersion -ne $requestData.version) { throw 'Installed version mismatch' }
        Start-Process -FilePath $requestData.executable
    } catch {
        $failure = $_
        if ($started) {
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
    $serviceLock = if ($requestData.PSObject.Properties['serviceLock']) { [string]$requestData.serviceLock } else { '' }
    $parent = [IO.Path]::GetDirectoryName($requestData.directory)
    $exeName = [IO.Path]::GetFileName($requestData.executable)
    $started = $false
    $swapped = $false
    $lockStream = $null
    try {
        if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory is not a real directory' }
        if (-not (Test-AvibeRealDirectory $parent)) { throw 'Install parent directory is not real' }
        if ([IO.Path]::GetDirectoryName($backup).TrimEnd('\') -ine $parent.TrimEnd('\')) {
            throw 'Rollback backup must reside beside the installation directory'
        }
        $requireDriver = [IO.File]::Exists((Join-Path $requestData.directory 'computer-use\cua-driver.exe'))
        # Check 1 (before ready): verify running binary + backup tree fail-closed.
        Test-AvibeAuthenticode $requestData.executable
        Test-AvibeRollbackTree $backup $exeName $requestData.version $expectedRuntimeId $requireDriver
        $probe = Join-Path $parent ('.avibe-rb-' + [Guid]::NewGuid().ToString() + '.probe')
        [IO.File]::WriteAllText($probe, '')
        Remove-Item -LiteralPath $probe
        # Acquire the home service.lock exclusively BEFORE signaling ready so the
        # parent can run its final DB/absence checks under this lock and no external
        # start or migration can interleave before replacement completes.
        if (-not [string]::IsNullOrEmpty($serviceLock)) {
            $lockDir = [IO.Path]::GetDirectoryName($serviceLock)
            if (-not [string]::IsNullOrEmpty($lockDir) -and -not [IO.Directory]::Exists($lockDir)) {
                [IO.Directory]::CreateDirectory($lockDir) | Out-Null
            }
            $lockStream = [IO.File]::Open($serviceLock, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        }
        [IO.File]::WriteAllText($ready, 'ready')
        Wait-Process -Id $requestData.pid -ErrorAction SilentlyContinue
        $started = $true
        # Check 2 (after wait, immediately before swap): re-verify install dir, parent, running exe, and backup.
        if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory changed before swap' }
        if (-not (Test-AvibeRealDirectory $parent)) { throw 'Install parent directory changed before swap' }
        Test-AvibeAuthenticode $requestData.executable
        Test-AvibeRollbackTree $backup $exeName $requestData.version $expectedRuntimeId $requireDriver
        $displacedDir = Join-Path $parent '.avibe-rollback-displaced'
        Invoke-AvibeSwapDirectory $requestData.directory $backup $displacedDir
        $swapped = $true
        # Check 3 (after swap, immediately before start): verify the installed restored tree before launching it.
        Test-AvibeRollbackTree $requestData.directory $exeName $requestData.version $expectedRuntimeId $requireDriver
        if ($null -ne $lockStream) {
            $lockStream.Dispose()
            $lockStream = $null
        }
        Start-Process -FilePath $requestData.executable
    } catch {
        $failure = $_
        if ($null -ne $lockStream) {
            try { $lockStream.Dispose() } catch { }
            $lockStream = $null
        }
        if ($started -and (-not $swapped) -and (Test-AvibeRealFile $requestData.executable)) {
            try {
                Test-AvibeAuthenticode $requestData.executable
                Start-Process -FilePath $requestData.executable
            } catch { }
        }
        throw $failure
    } finally {
        if ($null -ne $lockStream) {
            try { $lockStream.Dispose() } catch { }
        }
    }
}

# The transaction is dot-sourceable for hermetic native CI fixtures. The entry
# point, not the transaction, owns user dialogs and the temporary directory.
if ($MyInvocation.InvocationName -eq '.') { return }
$requestData = Get-Content -LiteralPath $Request -Raw -Encoding UTF8 | ConvertFrom-Json
foreach ($name in @('directory', 'executable', 'installer', 'staging', 'backup', 'rollbackBackup', 'serviceLock')) {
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
