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

function Remove-AvibePathNoFollow([string]$Path) {
    if ([string]::IsNullOrEmpty($Path)) { return }
    $isDir = [IO.Directory]::Exists($Path)
    $isFile = [IO.File]::Exists($Path)
    if (-not $isDir -and -not $isFile) { return }
    if (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        if ($isDir) { [IO.Directory]::Delete($Path) } else { [IO.File]::Delete($Path) }
    } elseif ($isDir) {
        Remove-Item -LiteralPath $Path -Recurse -Force
    } else {
        [IO.File]::Delete($Path)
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
        # R4: retry ONLY before $InstallDir moves.
        Move-AvibeDirRetry $InstallDir $DisplacedDir
        $displaced = $true
    }
    # R5: single immediate move with zero retry/delay; restore $DisplacedDir at once on any error.
    try {
        [IO.Directory]::Move($SourceDir, $InstallDir)
    } catch {
        $swapFailure = $_
        if ($displaced) {
            try { [IO.Directory]::Move($DisplacedDir, $InstallDir) } catch { }
        }
        throw $swapFailure
    }
    # R6: best-effort cleanup of the displaced tree.
    try { Remove-AvibePathNoFollow $DisplacedDir } catch { }
}

function Test-AvibeAuthenticodeMatch([string]$BackupExe, [string]$CurrentExe) {
    $cur = Get-AuthenticodeSignature -LiteralPath $CurrentExe
    if ($cur.Status -eq 'Valid' -and $cur.SignerCertificate) {
        $bak = Get-AuthenticodeSignature -LiteralPath $BackupExe
        if ($bak.Status -ne 'Valid' -or -not $bak.SignerCertificate -or
            $bak.SignerCertificate.Thumbprint -ine $cur.SignerCertificate.Thumbprint) {
            throw 'Rollback signature mismatch'
        }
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
            $backupParent = [IO.Path]::GetDirectoryName($backup)
            [IO.Directory]::CreateDirectory($backupParent) | Out-Null
            $backupStaging = "$backup.staging"
            Remove-AvibePathNoFollow $backupStaging
            Copy-Item -LiteralPath $requestData.directory -Destination $backupStaging -Recurse
            Remove-AvibePathNoFollow $backup
            Move-AvibeDirRetry $backupStaging $backup
        } else {
            Copy-Item -LiteralPath $requestData.directory -Destination $backup -Recurse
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
                # Copy the kept backup to a same-volume stage and restore rename-first
                # so the backup stays intact and no partial files from the failed installer mix in.
                $parent = [IO.Path]::GetDirectoryName($requestData.directory)
                $stageDir = Join-Path $parent '.avibe-rollback-stage'
                $displacedDir = Join-Path $parent '.avibe-rollback-displaced'
                $staged = $false
                try {
                    Remove-AvibePathNoFollow $stageDir
                    Copy-Item -LiteralPath $backup -Destination $stageDir -Recurse
                    $staged = $true
                } catch {
                    $staged = $false
                }
                if ($staged) {
                    try {
                        Invoke-AvibeSwapDirectory $requestData.directory $stageDir $displacedDir
                    } finally {
                        try { Remove-AvibePathNoFollow $stageDir } catch { }
                    }
                } else {
                    if (Test-Path -LiteralPath $requestData.directory) {
                        Remove-Item -LiteralPath $requestData.directory -Recurse -Force
                    }
                    Copy-Item -LiteralPath $backup -Destination $requestData.directory -Recurse -Force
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
    $parent = [IO.Path]::GetDirectoryName($requestData.directory)
    $started = $false
    $crossVolumeStage = $null
    try {
        if (-not (Test-AvibeRealDirectory $requestData.directory)) { throw 'Install directory is not a real directory' }
        if (-not (Test-AvibeRealDirectory $backup)) { throw 'Rollback backup is not a real directory' }
        $backupExe = Join-Path $backup ([IO.Path]::GetFileName($requestData.executable))
        if (-not [IO.File]::Exists($backupExe)) { throw 'Rollback executable missing' }
        if (([IO.File]::GetAttributes($backupExe) -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'Rollback executable is a reparse point'
        }
        $info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($backupExe)
        if ($info.ProductName -cne 'Avibe' -or $info.ProductVersion -cne $requestData.version) {
            throw 'Rollback version mismatch'
        }
        Test-AvibeAuthenticodeMatch $backupExe $requestData.executable
        $probe = Join-Path $parent ('.avibe-rb-' + [Guid]::NewGuid().ToString() + '.probe')
        [IO.File]::WriteAllText($probe, '')
        Remove-Item -LiteralPath $probe
        if ([IO.Path]::GetPathRoot($backup) -ine [IO.Path]::GetPathRoot($requestData.directory)) {
            $crossVolumeStage = Join-Path $parent '.avibe-rollback-stage'
            Remove-AvibePathNoFollow $crossVolumeStage
            Copy-Item -LiteralPath $backup -Destination $crossVolumeStage -Recurse
        }
        $swapSource = if ($crossVolumeStage) { $crossVolumeStage } else { $backup }
        [IO.File]::WriteAllText($ready, 'ready')
        Wait-Process -Id $requestData.pid -ErrorAction SilentlyContinue
        $started = $true
        $displacedDir = Join-Path $parent '.avibe-rollback-displaced'
        Invoke-AvibeSwapDirectory $requestData.directory $swapSource $displacedDir
        if ($crossVolumeStage) {
            try { Remove-AvibePathNoFollow $backup } catch { }
        }
        Start-Process -FilePath $requestData.executable
    } catch {
        $failure = $_
        if (-not $started -and $crossVolumeStage) {
            try { Remove-AvibePathNoFollow $crossVolumeStage } catch { }
        }
        if ($started -and [IO.File]::Exists($requestData.executable)) {
            try { Start-Process -FilePath $requestData.executable } catch { }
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
    Remove-Item -LiteralPath $requestData.staging -Recurse -Force
} catch {
    $_ | Out-String | Set-Content -LiteralPath (Join-Path $requestData.staging 'error.txt')
    if ($action -ne 'rollback' -and (Test-Path -LiteralPath (Join-Path $requestData.staging 'ready'))) {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show($requestData.errorMessage, $requestData.errorTitle) | Out-Null
    }
    exit 1
}
