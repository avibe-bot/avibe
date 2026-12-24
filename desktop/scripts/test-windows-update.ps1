# Hermetic Windows process/filesystem acceptance of the real install supervisor.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../src-tauri/src/update_windows.ps1"
$root = Join-Path ([IO.Path]::GetTempPath()) ('avibe-update-test-' + [Guid]::NewGuid())
[IO.Directory]::CreateDirectory($root) | Out-Null
$fixtureProcesses = [Collections.Generic.List[Diagnostics.Process]]::new()
$assertionsPassed = $false

# Observe the real supervisor's launches without changing its asynchronous app
# relaunch or its synchronous installer/ExitCode contract. Retain process handles,
# not process-name searches (or PIDs looked up later, which could be reused).
function Start-Process {
    [CmdletBinding()]
    param([string]$FilePath, [string[]]$ArgumentList, [switch]$Wait, [switch]$PassThru)
    $returnProcess = $PassThru
    $PSBoundParameters['PassThru'] = $true
    $process = Microsoft.PowerShell.Management\Start-Process @PSBoundParameters
    $fixtureProcesses.Add($process)
    if ($returnProcess) { return $process }
}

# Check literal outputs, including preservation of ordinary paths. No UNC share
# is accessed: only the production string conversion runs in these cases.
function Test-PathNormalization {
    $cases = @(
        @{ input='\\?\C:\Avibe space 中文\app.exe'; expected='C:\Avibe space 中文\app.exe' },
        @{ input='\\?\UNC\server\share\Avibe space 中文\app.exe'; expected='\\server\share\Avibe space 中文\app.exe' },
        @{ input='\\?\unc\server\share\app.exe'; expected='\\server\share\app.exe' },
        @{ input='C:\Avibe space 中文\app.exe'; expected='C:\Avibe space 中文\app.exe' },
        @{ input='\\server\share\Avibe space 中文\app.exe'; expected='\\server\share\Avibe space 中文\app.exe' },
        @{ input=''; expected='' }
    )
    foreach ($case in $cases) {
        $actual = ConvertFrom-AvibeVerbatimPath $case.input
        if ($actual -cne $case.expected) {
            throw "Path normalization mismatch for '$($case.input)': '$actual' != '$($case.expected)'"
        }
    }
}

try {
    Test-PathNormalization
    function Build-App($path, $version, $marker, $class) {
        $source = @"
using System;
using System.IO;
using System.Reflection;
[assembly: AssemblyProduct("Avibe")]
[assembly: AssemblyInformationalVersion("$version")]
public class $class {
    public static void Main() {
        File.WriteAllText(Path.Combine(Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location), "$marker"), "started");
        // A launch marker is not an exit signal. Keep the executable mapped
        // briefly so the fixture exercises the cleanup wait rather than racing it.
        System.Threading.Thread.Sleep(500);
    }
}
"@
        Add-Type -TypeDefinition $source -OutputAssembly $path -OutputType ConsoleApplication
    }
    $old = Join-Path $root 'old.exe'
    $next = Join-Path $root 'next.exe'
    Build-App $old '3.1.1' 'ran-old' 'OldApp'
    Build-App $next '3.1.2' 'ran-new' 'NewApp'
    $installer = Join-Path $root 'installer.exe'
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Reflection;
[assembly: AssemblyProduct("Avibe")]
[assembly: AssemblyInformationalVersion("3.1.2")]
public class Installer {
    public static int Main(string[] args) {
        var root = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        var joined = String.Join(" ", args);
        var destination = joined.Substring(joined.IndexOf("/D=") + 3);
        var mode = File.ReadAllText(Path.Combine(root, "mode"));
        if (mode == "deleted") {
            Directory.Delete(destination, true);
            return 1;
        }
        if (mode == "partial" || mode == "wrong-version") {
            File.WriteAllText(Path.Combine(destination, "new-only.dll"), "failed version bytes");
            Directory.CreateDirectory(Path.Combine(destination, "new-resources"));
            File.WriteAllText(Path.Combine(destination, "new-resources", "partial.txt"), "partial");
            File.WriteAllText(Path.Combine(destination, "resources.txt"), "damaged resources");
            return mode == "partial" ? 1 : 0;
        }
        File.Copy(Path.Combine(root, "next.exe"), Path.Combine(destination, "app.exe"), true);
        return 0;
    }
}
'@ -OutputAssembly $installer -OutputType ConsoleApplication
    $realSwapBlock = (Get-Item Function:\Invoke-AvibeSwapDirectory).ScriptBlock
    $f4SwapCalls = 0
    function Invoke-AvibeSwapDirectory([string]$InstallDir, [string]$SourceDir, [string]$DisplacedDir) {
        $script:f4SwapCalls++
        & $realSwapBlock $InstallDir $SourceDir $DisplacedDir
    }
    foreach ($mode in @('success', 'verbatim-success', 'deleted', 'partial', 'wrong-version')) {
        $failure = $mode -notin @('success', 'verbatim-success')
        $swapsBefore = $script:f4SwapCalls
        $directory = Join-Path $root ("installation space 中文 " + $mode)
        $staging = Join-Path $root ("stage-" + $mode)
        [IO.Directory]::CreateDirectory($directory) | Out-Null
        [IO.Directory]::CreateDirectory($staging) | Out-Null
        Copy-Item -LiteralPath $old -Destination (Join-Path $directory 'app.exe')
        [IO.File]::WriteAllText((Join-Path $directory 'resources.txt'), 'previous resources')
        [IO.File]::WriteAllText((Join-Path $root 'mode'), $mode)
        $requestData = [pscustomobject]@{
            directory=$directory; staging=$staging; executable=(Join-Path $directory 'app.exe');
            installer=$installer; version='3.1.2'; pid=2147483647
        }
        $threw = $false
        try {
            if ($mode -eq 'verbatim-success') {
                # Exercise JSON parsing and the real entry-point normalization,
                # not a fixture-normalized call straight into the transaction.
                foreach ($name in @('directory', 'executable', 'installer', 'staging')) {
                    if ($requestData.$name -notmatch '^[A-Za-z]:\\') {
                        throw 'The drive-path fixture requires an absolute local path'
                    }
                    $requestData.$name = '\\?\' + $requestData.$name
                }
                $requestPath = Join-Path $root 'verbatim-request.json'
                $requestData | ConvertTo-Json | Set-Content -LiteralPath $requestPath -Encoding UTF8
                & {
                    # A regression must fail CI, never wait on a modal dialog.
                    function Add-Type { throw 'Installer entry attempted a failure dialog' }
                    & "$PSScriptRoot/../src-tauri/src/update_windows.ps1" -Request $requestPath
                }
                if (Test-Path -LiteralPath $staging) {
                    throw 'The successful entry point did not release its staging directory'
                }
            } else {
                Invoke-AvibeReplacement $requestData
            }
        } catch { $threw = $true }
        if ($threw -ne $failure) { throw "Unexpected transaction outcome for ${mode}: $threw / $failure" }
        if ($failure -and $script:f4SwapCalls -le $swapsBefore) {
            throw "F4 failure mode '${mode}' must restore via rename-first Invoke-AvibeSwapDirectory"
        }
        $parentDir = [IO.Path]::GetDirectoryName($directory)
        if ((Test-Path -LiteralPath (Join-Path $parentDir '.avibe-rollback-stage')) -or
            (Test-Path -LiteralPath (Join-Path $parentDir '.avibe-rollback-displaced'))) {
            throw "Leftover rollback swap directories after mode '${mode}'"
        }
        $expected = if ($failure) { $old } else { $next }
        if ((Get-FileHash (Join-Path $directory 'app.exe')).Hash -ne (Get-FileHash $expected).Hash) {
            throw 'Application bytes did not match the successful or restored version'
        }
        if ([IO.File]::ReadAllText((Join-Path $directory 'resources.txt')) -ne 'previous resources') {
            throw 'Previous application resources were not preserved'
        }
        if ((Test-Path -LiteralPath (Join-Path $directory 'new-only.dll')) -or
            (Test-Path -LiteralPath (Join-Path $directory 'new-resources'))) {
            throw 'Failed installation left new files mixed into the restored application'
        }
        $marker = Join-Path $directory $(if ($failure) { 'ran-old' } else { 'ran-new' })
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath $marker)) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Application was not relaunched' }
            Start-Sleep -Milliseconds 100
        }
    }

    # --- PR 2 Windows Rollback Fixtures ---
    # 1. Forward install keeps backup OUTSIDE staging, then Invoke-AvibeRollback restores A rename-first.
    $rbParent = Join-Path $root 'rb-happy'
    $rbDir = Join-Path $rbParent 'Avibe'
    $rbBackup = Join-Path $rbParent '.avibe-rollback-previous'
    $rbFwdStage = Join-Path $root 'stage-rb-fwd'
    $rbBackStage = Join-Path $root 'stage-rb-back'
    foreach ($d in @($rbDir, $rbFwdStage, $rbBackStage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $old -Destination (Join-Path $rbDir 'app.exe')
    [IO.File]::WriteAllText((Join-Path $rbDir 'resources.txt'), 'previous resources')
    [IO.File]::WriteAllText((Join-Path $root 'mode'), 'success')
    $fwdReqPath = Join-Path $root 'rb-fwd-request.json'
    [pscustomobject]@{
        action='install'; directory=$rbDir; staging=$rbFwdStage; executable=(Join-Path $rbDir 'app.exe');
        installer=$installer; version='3.1.2'; pid=2147483647; rollbackBackup=$rbBackup
    } | ConvertTo-Json | Set-Content -LiteralPath $fwdReqPath -Encoding UTF8
    & {
        function Add-Type { throw 'Forward install attempted a failure dialog' }
        & "$PSScriptRoot/../src-tauri/src/update_windows.ps1" -Request $fwdReqPath
    }
    if (Test-Path -LiteralPath $rbFwdStage) { throw 'Forward install did not delete staging dir' }
    if (-not (Test-Path -LiteralPath (Join-Path $rbBackup 'app.exe'))) { throw 'Forward install did not keep rollback backup outside staging' }
    if ((Get-FileHash (Join-Path $rbDir 'app.exe')).Hash -ne (Get-FileHash $next).Hash) { throw 'Forward install did not install new version' }
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath (Join-Path $rbDir 'ran-new'))) {
        if ([DateTime]::UtcNow -gt $deadline) { throw 'Forward install did not relaunch new app' }
        Start-Sleep -Milliseconds 100
    }
    $fwdAppProc = $fixtureProcesses[$fixtureProcesses.Count - 1]
    # Now roll back from B (3.1.2) -> A (3.1.1) via the real script entry point,
    # passing the live B process PID so Wait-Process waits for B to release app.exe,
    # and starting with process CWD inside $rbDir to prove the helper releases $INSTDIR before R4.
    $backReqPath = Join-Path $root 'rb-back-request.json'
    [pscustomobject]@{
        action='rollback'; directory=$rbDir; staging=$rbBackStage; executable=(Join-Path $rbDir 'app.exe');
        backup=$rbBackup; version='3.1.1'; pid=$fwdAppProc.Id; errorTitle='Avibe'; errorMessage='Rollback failed'
    } | ConvertTo-Json | Set-Content -LiteralPath $backReqPath -Encoding UTF8
    $savedCwd = [Environment]::CurrentDirectory
    try {
        [Environment]::CurrentDirectory = $rbDir
        & {
            function Add-Type { throw 'Rollback entry attempted a failure dialog' }
            & "$PSScriptRoot/../src-tauri/src/update_windows.ps1" -Request $backReqPath
        }
    } finally {
        [Environment]::CurrentDirectory = $savedCwd
    }
    if (-not $fwdAppProc.WaitForExit(5000)) { throw 'Rollback did not wait for previous target app process to exit' }
    if (Test-Path -LiteralPath $rbBackStage) { throw 'Rollback did not delete staging dir' }
    if ((Get-FileHash (Join-Path $rbDir 'app.exe')).Hash -ne (Get-FileHash $old).Hash) { throw 'Rollback did not restore old executable' }
    if ([IO.File]::ReadAllText((Join-Path $rbDir 'resources.txt')) -ne 'previous resources') { throw 'Rollback did not restore old resources' }
    if ((Test-Path -LiteralPath $rbBackup) -or (Test-Path -LiteralPath (Join-Path $rbParent '.avibe-rollback-displaced'))) {
        throw 'Rollback left backup or displaced directory behind'
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath (Join-Path $rbDir 'ran-old'))) {
        if ([DateTime]::UtcNow -gt $deadline) { throw 'Restored old app was not relaunched after rollback' }
        Start-Sleep -Milliseconds 100
    }

    # 2. Real NTFS R5-failure immediate restore: hold a live OS file handle inside $sourceDir so R4 succeeds
    # and R5 [IO.Directory]::Move($sourceDir, $installDir) fails -> displaced B must be restored immediately.
    $r5Parent = Join-Path $root 'rb-r5-fail'
    $r5Inst = Join-Path $r5Parent 'Avibe'
    $r5Src = Join-Path $r5Parent '.avibe-rollback-previous'
    $r5Displaced = Join-Path $r5Parent '.avibe-rollback-displaced'
    foreach ($d in @($r5Inst, $r5Src)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $next -Destination (Join-Path $r5Inst 'app.exe')
    Copy-Item -LiteralPath $old -Destination (Join-Path $r5Src 'app.exe')
    [IO.File]::WriteAllText((Join-Path $r5Src 'lock.txt'), 'locked')
    $lockStream = [IO.File]::Open((Join-Path $r5Src 'lock.txt'), [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
    $r5Threw = $false
    try {
        & $realSwapBlock $r5Inst $r5Src $r5Displaced
    } catch {
        $r5Threw = $true
    } finally {
        $lockStream.Dispose()
    }
    if (-not $r5Threw) { throw 'Expected R5 swap to fail when source dir has an open handle' }
    if ((Get-FileHash (Join-Path $r5Inst 'app.exe')).Hash -ne (Get-FileHash $next).Hash) {
        throw 'R5 failure did not immediately restore displaced current app'
    }
    if (Test-Path -LiteralPath $r5Displaced) { throw 'R5 restore left displaced directory behind' }

    # 3. Rollback refuses wrong version and NTFS junction BEFORE creating ready marker, and never follows junctions.
    $refParent = Join-Path $root 'rb-refusals'
    $refInst = Join-Path $refParent 'Avibe'
    $refRealTarget = Join-Path $refParent 'real-target'
    $refJunction = Join-Path $refParent '.avibe-rollback-junction'
    $refStageVer = Join-Path $root 'stage-rb-bad-ver'
    $refStageJunc = Join-Path $root 'stage-rb-junction'
    foreach ($d in @($refInst, $refRealTarget, $refStageVer, $refStageJunc)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $next -Destination (Join-Path $refInst 'app.exe')
    Copy-Item -LiteralPath $old -Destination (Join-Path $refRealTarget 'app.exe')
    [IO.File]::WriteAllText((Join-Path $refRealTarget 'keep.txt'), 'must-survive')
    $badVerThrew = $false
    try {
        Invoke-AvibeRollback ([pscustomobject]@{
            directory=$refInst; staging=$refStageVer; executable=(Join-Path $refInst 'app.exe');
            backup=$refRealTarget; version='3.1.9'; pid=2147483647
        })
    } catch { $badVerThrew = $true }
    if (-not $badVerThrew -or (Test-Path -LiteralPath (Join-Path $refStageVer 'ready'))) {
        throw 'Rollback did not refuse version mismatch before ready'
    }
    cmd /c mklink /J "$refJunction" "$refRealTarget" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create NTFS junction for refusal fixture' }
    $juncThrew = $false
    try {
        Invoke-AvibeRollback ([pscustomobject]@{
            directory=$refInst; staging=$refStageJunc; executable=(Join-Path $refInst 'app.exe');
            backup=$refJunction; version='3.1.1'; pid=2147483647
        })
    } catch { $juncThrew = $true }
    if (-not $juncThrew -or (Test-Path -LiteralPath (Join-Path $refStageJunc 'ready'))) {
        throw 'Rollback did not refuse NTFS junction backup before ready'
    }
    Remove-AvibePathNoFollow $refJunction
    if (Test-Path -LiteralPath $refJunction) { throw 'Remove-AvibePathNoFollow did not remove junction' }
    if (-not (Test-Path -LiteralPath (Join-Path $refRealTarget 'keep.txt'))) {
        throw 'Remove-AvibePathNoFollow deleted files inside junction target'
    }

    # 4. Authenticode thumbprint guard refuses unsigned or differently-signed backups when current exe is validly signed.
    & {
        function Get-AuthenticodeSignature([string]$LiteralPath) {
            if ($LiteralPath -eq 'CUR_VALID') { return [pscustomobject]@{ Status='Valid'; SignerCertificate=[pscustomobject]@{ Thumbprint='AAA111' } } }
            if ($LiteralPath -eq 'BAK_SAME') { return [pscustomobject]@{ Status='Valid'; SignerCertificate=[pscustomobject]@{ Thumbprint='aaa111' } } }
            if ($LiteralPath -eq 'BAK_OTHER') { return [pscustomobject]@{ Status='Valid'; SignerCertificate=[pscustomobject]@{ Thumbprint='BBB222' } } }
            return [pscustomobject]@{ Status='NotSigned'; SignerCertificate=$null }
        }
        Test-AvibeAuthenticodeMatch 'BAK_SAME' 'CUR_VALID'
        foreach ($bad in @('BAK_OTHER', 'BAK_UNSIGNED')) {
            $sigThrew = $false
            try { Test-AvibeAuthenticodeMatch $bad 'CUR_VALID' } catch { $sigThrew = $true }
            if (-not $sigThrew) { throw "Authenticode check accepted $bad against signed current exe" }
        }
    }

    $assertionsPassed = $true
    Write-Output 'Native Windows update path normalization, success, rename-first restore and rollback fixtures passed.'
} finally {
    $processCleanupErrors = @()
    foreach ($process in $fixtureProcesses) {
        try {
            if (-not $process.WaitForExit(10000)) {
                Write-Warning "Stopping fixture process PID $($process.Id) after a 10-second exit wait."
                # Stop only this retained process, never unrelated app.exe instances.
                Stop-Process -InputObject $process -Force -ErrorAction Stop
                if (-not $process.WaitForExit(5000)) {
                    throw "Fixture process PID $($process.Id) did not exit after being stopped."
                }
            }
        } catch {
            $processCleanupErrors += $_
        } finally {
            $process.Dispose()
        }
    }
    # Failure to stop our processes remains fatal, even when assertions passed.
    if ($processCleanupErrors.Count -gt 0) { throw $processCleanupErrors[0] }
    try {
        Remove-Item -LiteralPath $root -Recurse -Force
    } catch {
        if (-not $assertionsPassed) { throw }
        Write-Warning "Fixtures passed, but temporary directory cleanup failed for '${root}': $_"
    }
}
