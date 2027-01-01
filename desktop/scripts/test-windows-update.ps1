# Hermetic Windows process/filesystem acceptance of the real install & rollback supervisor.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../src-tauri/src/update_windows.ps1"
$root = Join-Path ([IO.Path]::GetTempPath()) ('avibe-update-test-' + [Guid]::NewGuid())
[IO.Directory]::CreateDirectory($root) | Out-Null
$fixtureProcesses = [Collections.Generic.List[Diagnostics.Process]]::new()
$createdCerts = [Collections.Generic.List[System.Security.Cryptography.X509Certificates.X509Certificate2]]::new()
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

$isDisposableCiRunner = ($env:GITHUB_ACTIONS -eq 'true' -and $env:RUNNER_ENVIRONMENT -eq 'github-hosted')

function New-TrustedTestCodeSignCert([string]$SubjectCn) {
    if (-not $isDisposableCiRunner) {
        throw 'Refusing to modify host certificate stores outside a disposable GitHub-hosted CI runner'
    }
    $cert = New-SelfSignedCertificate `
        -Type CodeSigningCert `
        -Subject "CN=$SubjectCn" `
        -KeyExportPolicy Exportable `
        -CertStoreLocation 'Cert:\CurrentUser\My' `
        -NotAfter (Get-Date).AddHours(1)
    # Register before opening LocalMachine\Root so CurrentUser\My is always cleaned on error.
    $createdCerts.Add($cert)
    $rootStore = [System.Security.Cryptography.X509Certificates.X509Store]::new('Root', 'LocalMachine')
    $rootStore.Open('ReadWrite')
    try { $rootStore.Add($cert) } finally { $rootStore.Close() }
    return $cert
}

function Set-TestPeSignature([string]$Path, $Cert) {
    $res = Set-AuthenticodeSignature -LiteralPath $Path -Certificate $Cert -HashAlgorithm SHA256
    if ($res.Status -ne 'Valid') {
        throw "Failed to sign fixture PE '$Path': status=$($res.Status) msg=$($res.StatusMessage)"
    }
}

function Write-TestRuntimeBundle([string]$Dir, [string]$PayloadText) {
    $rtDir = Join-Path $Dir 'runtime'
    [IO.Directory]::CreateDirectory($rtDir) | Out-Null
    $zipPath = Join-Path $rtDir 'runtime.zip'
    [IO.File]::WriteAllText($zipPath, $PayloadText)
    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $manifest = @{
        schema_version = 2
        runtime_version = '3.1.1'
        archive = 'runtime.zip'
        archive_sha256 = $hash
    } | ConvertTo-Json
    [IO.File]::WriteAllText((Join-Path $rtDir 'runtime-manifest.json'), $manifest)
    return $hash
}

function New-TestJunction([string]$LinkPath, [string]$TargetPath) {
    cmd /c mklink /J "$LinkPath" "$TargetPath" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "mklink /J failed for '$LinkPath' -> '$TargetPath'" }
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

    # Build real executables; real Authenticode host-store signing runs ONLY on disposable GitHub-hosted CI runners.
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
    $oldUnsigned = Join-Path $root 'old-unsigned.exe'
    $nextUnsigned = Join-Path $root 'next-unsigned.exe'
    $driverUnsigned = Join-Path $root 'cua-driver-unsigned.exe'
    Build-App $oldUnsigned '3.1.1' 'ran-old' 'OldApp'
    Build-App $nextUnsigned '3.1.2' 'ran-new' 'NewApp'
    Build-App $driverUnsigned '3.1.1' 'ran-drv' 'DriverApp'

    $old = Join-Path $root 'old.exe'
    $next = Join-Path $root 'next.exe'
    $driver = Join-Path $root 'cua-driver.exe'
    $oldWrongPub = Join-Path $root 'old-wrong-pub.exe'
    $driverWrongPub = Join-Path $root 'cua-driver-wrong-pub.exe'
    Copy-Item -LiteralPath $oldUnsigned -Destination $old
    Copy-Item -LiteralPath $nextUnsigned -Destination $next
    Copy-Item -LiteralPath $driverUnsigned -Destination $driver
    Copy-Item -LiteralPath $oldUnsigned -Destination $oldWrongPub
    Copy-Item -LiteralPath $driverUnsigned -Destination $driverWrongPub
    if ($isDisposableCiRunner) {
        $goodCert = New-TrustedTestCodeSignCert 'YUHAO CHEN'
        $wrongPubCert = New-TrustedTestCodeSignCert 'Other Publisher'
        Set-TestPeSignature $old $goodCert
        Set-TestPeSignature $next $goodCert
        Set-TestPeSignature $driver $goodCert
        Set-TestPeSignature $oldWrongPub $wrongPubCert
        Set-TestPeSignature $driverWrongPub $wrongPubCert
    }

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

    & "$PSScriptRoot/test-windows-update-handoff.ps1" -Root $root -Old $old -Next $next -Installer $installer
    & "$PSScriptRoot/test-windows-driver-hook.ps1" -Root $root -Old $old -IsDisposableCiRunner $isDisposableCiRunner -GoodCert $goodCert

    # --- Forward update fixtures (without sibling backup -> B3 in-place empty & copy) ---
    foreach ($mode in @('success', 'verbatim-success', 'deleted', 'partial', 'wrong-version')) {
        $failure = $mode -notin @('success', 'verbatim-success')
        $directory = Join-Path $root ("installation space 中文 " + $mode)
        $staging = Join-Path $root ("stage-" + $mode)
        [IO.Directory]::CreateDirectory($directory) | Out-Null
        [IO.Directory]::CreateDirectory($staging) | Out-Null
        Copy-Item -LiteralPath $old -Destination (Join-Path $directory 'app.exe')
        [IO.File]::WriteAllText((Join-Path $directory 'resources.txt'), 'previous resources')
        if ($mode -eq 'partial') {
            # B3: prove the installation directory itself is emptied in place, never deleted/recreated.
            ([IO.DirectoryInfo]$directory).CreationTimeUtc = [DateTime]::SpecifyKind([DateTime]'2020-01-01T00:00:00', 'Utc')
        }
        [IO.File]::WriteAllText((Join-Path $root 'mode'), $mode)
        $requestData = [pscustomobject]@{
            directory=$directory; staging=$staging; executable=(Join-Path $directory 'app.exe');
            installer=$installer; version='3.1.2'; pid=2147483647
        }
        $threw = $false
        try {
            if ($mode -eq 'verbatim-success') {
                foreach ($name in @('directory', 'executable', 'installer', 'staging')) {
                    if ($requestData.$name -notmatch '^[A-Za-z]:\\') {
                        throw 'The drive-path fixture requires an absolute local path'
                    }
                    $requestData.$name = '\\?\' + $requestData.$name
                }
                $requestPath = Join-Path $root 'verbatim-request.json'
                $requestData | ConvertTo-Json | Set-Content -LiteralPath $requestPath -Encoding UTF8
                & {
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
        if ($mode -eq 'partial' -and ([IO.DirectoryInfo]$directory).CreationTimeUtc.Year -ne 2020) {
            throw 'B3: failed installation without sibling backup deleted and recreated $INSTDIR instead of emptying in place'
        }
        $marker = Join-Path $directory $(if ($failure) { 'ran-old' } else { 'ran-new' })
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath $marker)) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Application was not relaunched' }
            Start-Sleep -Milliseconds 100
        }
    }

    # --- B4 / staging-only forward update on a top-level NTFS junction $INSTDIR (keeps junction intact, still refuses nested junctions) ---
    foreach ($jMode in @('success', 'partial')) {
        $jExpectFail = ($jMode -eq 'partial')
        $jTarget = Join-Path $root ("junc-inst-target-" + $jMode)
        $jLink = Join-Path $root ("junc-inst-link-" + $jMode)
        $jStage = Join-Path $root ("stage-junc-inst-" + $jMode)
        foreach ($d in @($jTarget, $jStage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
        Copy-Item -LiteralPath $old -Destination (Join-Path $jTarget 'app.exe')
        [IO.File]::WriteAllText((Join-Path $jTarget 'resources.txt'), 'previous resources')
        New-TestJunction $jLink $jTarget
        [IO.File]::WriteAllText((Join-Path $root 'mode'), $jMode)
        $jThrew = $false
        try {
            Invoke-AvibeReplacement ([pscustomobject]@{
                action='install'; directory=$jLink; staging=$jStage; executable=(Join-Path $jLink 'app.exe');
                installer=$installer; version='3.1.2'; pid=2147483647
            })
        } catch { $jThrew = $true }
        if ($jThrew -ne $jExpectFail) { throw "Junction staging-only update mode '$jMode' unexpected outcome: $jThrew / $jExpectFail" }
        if (([IO.File]::GetAttributes($jLink) -band [IO.FileAttributes]::ReparsePoint) -eq 0) {
            throw "Junction staging-only update mode '$jMode' destroyed the top-level junction"
        }
        $jExpectedExe = if ($jExpectFail) { $old } else { $next }
        if ((Get-FileHash (Join-Path $jTarget 'app.exe')).Hash -ne (Get-FileHash $jExpectedExe).Hash) {
            throw "Junction staging-only update mode '$jMode' produced unexpected executable bytes"
        }
        if ([IO.File]::ReadAllText((Join-Path $jTarget 'resources.txt')) -ne 'previous resources') {
            throw "Junction staging-only update mode '$jMode' did not preserve resources"
        }
        if (Test-Path -LiteralPath (Join-Path $jTarget 'new-only.dll')) {
            throw "Junction staging-only update mode '$jMode' leaked partial installer files"
        }
        $jMarker = Join-Path $jTarget $(if ($jExpectFail) { 'ran-old' } else { 'ran-new' })
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath $jMarker)) {
            if ([DateTime]::UtcNow -gt $deadline) { throw "Junction staging-only update mode '$jMode' did not relaunch app" }
            Start-Sleep -Milliseconds 100
        }
        Remove-AvibePathNoFollow $jLink
    }
    # Nested junction INSIDE a top-level junction $INSTDIR must still be refused during staging-only copy.
    $jNestTarget = Join-Path $root 'junc-nest-target'
    $jNestLink = Join-Path $root 'junc-nest-link'
    $jNestExt = Join-Path $root 'junc-nest-external'
    $jNestStage = Join-Path $root 'stage-junc-nest'
    foreach ($d in @($jNestTarget, $jNestExt, $jNestStage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $old -Destination (Join-Path $jNestTarget 'app.exe')
    [IO.File]::WriteAllText((Join-Path $jNestExt 'secret.txt'), 'never-copy')
    New-TestJunction (Join-Path $jNestTarget 'nested') $jNestExt
    New-TestJunction $jNestLink $jNestTarget
    $jNestThrew = $false
    try {
        Invoke-AvibeReplacement ([pscustomobject]@{
            action='install'; directory=$jNestLink; staging=$jNestStage; executable=(Join-Path $jNestLink 'app.exe');
            installer=$installer; version='3.1.2'; pid=2147483647
        })
    } catch { $jNestThrew = $true }
    if (-not $jNestThrew -or (Test-Path -LiteralPath (Join-Path $jNestStage 'ready'))) {
        throw 'Nested junction inside top-level junction $INSTDIR was not refused'
    }
    Remove-AvibePathNoFollow $jNestLink
    Remove-AvibePathNoFollow (Join-Path $jNestTarget 'nested')

    # --- Item 6 / B2: F4 failure WITH kept sibling backup restores by DIRECT RENAME (no copy, no .avibe-rollback-stage) ---
    $realSwapBlock = (Get-Item Function:\Invoke-AvibeSwapDirectory).ScriptBlock
    $f4SwapCalls = 0
    function Invoke-AvibeSwapDirectory([string]$InstallDir, [string]$SourceDir, [string]$DisplacedDir) {
        $script:f4SwapCalls++
        & $realSwapBlock $InstallDir $SourceDir $DisplacedDir
    }
    foreach ($mode in @('deleted', 'partial', 'wrong-version')) {
        $f4Parent = Join-Path $root ("f4-b2-" + $mode)
        $f4Dir = Join-Path $f4Parent 'Avibe'
        $f4Backup = Join-Path $f4Parent '.avibe-rollback-previous'
        $f4Stage = Join-Path $root ("stage-f4-b2-" + $mode)
        foreach ($d in @($f4Dir, $f4Stage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
        Copy-Item -LiteralPath $old -Destination (Join-Path $f4Dir 'app.exe')
        [IO.File]::WriteAllText((Join-Path $f4Dir 'resources.txt'), 'previous resources')
        [IO.File]::WriteAllText((Join-Path $root 'mode'), $mode)
        $swapsBefore = $script:f4SwapCalls
        $threw = $false
        try {
            Invoke-AvibeReplacement ([pscustomobject]@{
                action='install'; directory=$f4Dir; staging=$f4Stage; executable=(Join-Path $f4Dir 'app.exe');
                installer=$installer; version='3.1.2'; pid=2147483647; rollbackBackup=$f4Backup
            })
        } catch { $threw = $true }
        if (-not $threw) { throw "Expected F4 B2 mode '$mode' to throw" }
        if ($script:f4SwapCalls -le $swapsBefore) { throw "F4 B2 mode '$mode' did not restore via direct rename Invoke-AvibeSwapDirectory" }
        if ((Test-Path -LiteralPath $f4Backup) -or (Test-Path -LiteralPath (Join-Path $f4Parent '.avibe-rollback-displaced')) -or (Test-Path -LiteralPath (Join-Path $f4Parent '.avibe-rollback-stage'))) {
            throw "F4 B2 mode '$mode' left backup, stage, or displaced dir behind"
        }
        if ((Get-FileHash (Join-Path $f4Dir 'app.exe')).Hash -ne (Get-FileHash $old).Hash) {
            throw "F4 B2 mode '$mode' did not restore old executable"
        }
        if ((Test-Path -LiteralPath (Join-Path $f4Dir 'new-only.dll'))) {
            throw "F4 B2 mode '$mode' leaked failed installer files"
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath (Join-Path $f4Dir 'ran-old'))) {
            if ([DateTime]::UtcNow -gt $deadline) { throw "F4 B2 mode '$mode' did not relaunch old app" }
            Start-Sleep -Milliseconds 100
        }
    }

    # --- Item 6 (disk-full / partial copy cleanup before touching installation) ---
    $dfParent = Join-Path $root 'f0-partial-copy'
    $dfDir = Join-Path $dfParent 'Avibe'
    $dfBackup = Join-Path $dfParent '.avibe-rollback-previous'
    $dfStage = Join-Path $root 'stage-f0-partial'
    foreach ($d in @($dfDir, $dfStage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $old -Destination (Join-Path $dfDir 'app.exe')
    [IO.File]::WriteAllText((Join-Path $dfDir 'a-first.txt'), 'copied before failure')
    [IO.File]::WriteAllText((Join-Path $dfDir 'z-locked.txt'), 'unreadable')
    $unreadable = [IO.File]::Open((Join-Path $dfDir 'z-locked.txt'), [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    $dfThrew = $false
    try {
        Invoke-AvibeReplacement ([pscustomobject]@{
            action='install'; directory=$dfDir; staging=$dfStage; executable=(Join-Path $dfDir 'app.exe');
            installer=$installer; version='3.1.2'; pid=2147483647; rollbackBackup=$dfBackup
        })
    } catch { $dfThrew = $true } finally { $unreadable.Dispose() }
    if (-not $dfThrew) { throw 'Expected mid-copy backup failure to throw' }
    if (Test-Path -LiteralPath (Join-Path $dfStage 'ready')) { throw 'Partial backup copy must never signal ready' }
    if ((Test-Path -LiteralPath "$dfBackup.staging") -or (Test-Path -LiteralPath $dfBackup)) {
        throw 'Partial backup staging directory was not removed on copy failure'
    }
    if ((Get-FileHash (Join-Path $dfDir 'app.exe')).Hash -ne (Get-FileHash $old).Hash) {
        throw 'Installation was modified when backup copy failed'
    }

    # --- Items 1, 2, 4, B5, C: Real Authenticode-signed rollback & tamper fixtures (disposable CI runner only; hermetic unsigned fail-closed always runs) ---
    function New-SignedRollbackCase([string]$Name) {
        $p = Join-Path $root "rb-neg-$Name"
        $inst = Join-Path $p 'Avibe'
        $bak = Join-Path $p '.avibe-rollback-previous'
        $stg = Join-Path $root "stage-neg-$Name"
        foreach ($d in @($inst, (Join-Path $inst 'computer-use'), $bak, (Join-Path $bak 'computer-use'), $stg)) {
            [IO.Directory]::CreateDirectory($d) | Out-Null
        }
        Copy-Item -LiteralPath $next -Destination (Join-Path $inst 'app.exe')
        Copy-Item -LiteralPath $driver -Destination (Join-Path $inst 'computer-use\cua-driver.exe')
        Copy-Item -LiteralPath $old -Destination (Join-Path $bak 'app.exe')
        Copy-Item -LiteralPath $driver -Destination (Join-Path $bak 'computer-use\cua-driver.exe')
        $rtId = Write-TestRuntimeBundle $bak "bundle-$Name"
        return @{ Parent=$p; Inst=$inst; Bak=$bak; Stage=$stg; RtId=$rtId }
    }

    if ($isDisposableCiRunner) {
        $rbParent = Join-Path $root 'rb-happy'
        $rbDir = Join-Path $rbParent 'Avibe'
        $rbBackup = Join-Path $rbParent '.avibe-rollback-previous'
        $rbFwdStage = Join-Path $root 'stage-rb-fwd'
        $rbBackStage = Join-Path $root 'stage-rb-back'
        foreach ($d in @($rbDir, (Join-Path $rbDir 'computer-use'), $rbFwdStage, $rbBackStage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
        Copy-Item -LiteralPath $old -Destination (Join-Path $rbDir 'app.exe')
        Copy-Item -LiteralPath $driver -Destination (Join-Path $rbDir 'computer-use\cua-driver.exe')
        [IO.File]::WriteAllText((Join-Path $rbDir 'resources.txt'), 'previous resources')
        $rbRuntimeId = Write-TestRuntimeBundle $rbDir 'old-runtime-zip-bytes'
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
        if (-not (Test-Path -LiteralPath (Join-Path $rbBackup 'app.exe'))) { throw 'Forward install did not keep rollback backup' }
        if ((Get-FileHash (Join-Path $rbDir 'app.exe')).Hash -ne (Get-FileHash $next).Hash) { throw 'Forward install did not install new version' }
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath (Join-Path $rbDir 'ran-new'))) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Forward install did not relaunch new app' }
            Start-Sleep -Milliseconds 100
        }
        $fwdAppProc = $fixtureProcesses[$fixtureProcesses.Count - 1]
        $backReqPath = Join-Path $root 'rb-back-request.json'
        [pscustomobject]@{
            action='rollback'; directory=$rbDir; staging=$rbBackStage; executable=(Join-Path $rbDir 'app.exe');
            backup=$rbBackup; version='3.1.1'; expectedRuntimeId=$rbRuntimeId; pid=$fwdAppProc.Id;
            errorTitle='Avibe'; errorMessage='Rollback failed'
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
        if (-not $fwdAppProc.WaitForExit(5000)) { throw 'Rollback did not wait for target app process to exit' }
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

        # Rollback must succeed when the new app has a signed driver but the saved backup lacks one
        # (e.g. antivirus removed cua-driver.exe before the update).
        $rbNoDrv = New-SignedRollbackCase 'absent-backup-driver'
        Remove-Item -LiteralPath (Join-Path $rbNoDrv.Bak 'computer-use\cua-driver.exe') -Force
        Invoke-AvibeRollback ([pscustomobject]@{
            directory=$rbNoDrv.Inst; staging=$rbNoDrv.Stage; executable=(Join-Path $rbNoDrv.Inst 'app.exe');
            backup=$rbNoDrv.Bak; version='3.1.1'; expectedRuntimeId=$rbNoDrv.RtId; pid=2147483647
        })
        if ((Get-FileHash (Join-Path $rbNoDrv.Inst 'app.exe')).Hash -ne (Get-FileHash $old).Hash) {
            throw 'Rollback with absent backup driver did not restore old executable'
        }
        if (Test-Path -LiteralPath (Join-Path $rbNoDrv.Inst 'computer-use\cua-driver.exe')) {
            throw 'Rollback with absent backup driver unexpectedly left a driver behind'
        }
        $deadlineNoDrv = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath (Join-Path $rbNoDrv.Inst 'ran-old'))) {
            if ([DateTime]::UtcNow -gt $deadlineNoDrv) { throw 'Rollback with absent backup driver did not relaunch old app' }
            Start-Sleep -Milliseconds 100
        }
    }

    $negCases = if ($isDisposableCiRunner) {
        @('unsigned-current', 'unsigned-backup', 'wrong-publisher-backup', 'tampered-backup-exe', 'unsigned-driver', 'wrong-publisher-driver', 'wrong-version', 'runtime-id-mismatch', 'runtime-zip-tampered', 'junction-backup')
    } else {
        @('unsigned-current', 'unsigned-backup', 'wrong-version', 'runtime-id-mismatch', 'runtime-zip-tampered', 'junction-backup')
    }
    foreach ($neg in $negCases) {
        $c = New-SignedRollbackCase $neg
        $reqVersion = '3.1.1'
        $reqRtId = $c.RtId
        $reqBackup = $c.Bak
        switch ($neg) {
            'unsigned-current' { Copy-Item -LiteralPath $nextUnsigned -Destination (Join-Path $c.Inst 'app.exe') -Force }
            'unsigned-backup' { Copy-Item -LiteralPath $oldUnsigned -Destination (Join-Path $c.Bak 'app.exe') -Force }
            'wrong-publisher-backup' { Copy-Item -LiteralPath $oldWrongPub -Destination (Join-Path $c.Bak 'app.exe') -Force }
            'tampered-backup-exe' {
                $bPath = Join-Path $c.Bak 'app.exe'
                $bytes = [IO.File]::ReadAllBytes($bPath)
                if ($bytes.Length -le 4096) { throw 'Fixture PE unexpectedly short for offset 4096 tamper' }
                $bytes[4096] = $bytes[4096] -bxor 1
                [IO.File]::WriteAllBytes($bPath, $bytes)
            }
            'unsigned-driver' { Copy-Item -LiteralPath $driverUnsigned -Destination (Join-Path $c.Bak 'computer-use\cua-driver.exe') -Force }
            'wrong-publisher-driver' { Copy-Item -LiteralPath $driverWrongPub -Destination (Join-Path $c.Bak 'computer-use\cua-driver.exe') -Force }
            'wrong-version' { $reqVersion = '3.1.9' }
            'runtime-id-mismatch' { $reqRtId = '0' * 64 }
            'runtime-zip-tampered' { [IO.File]::WriteAllText((Join-Path $c.Bak 'runtime\runtime.zip'), 'tampered-runtime-bytes') }
            'junction-backup' {
                $junc = Join-Path $c.Parent '.avibe-rollback-junc'
                New-TestJunction $junc $c.Bak
                $reqBackup = $junc
            }
        }
        $threw = $false
        try {
            Invoke-AvibeRollback ([pscustomobject]@{
                directory=$c.Inst; staging=$c.Stage; executable=(Join-Path $c.Inst 'app.exe');
                backup=$reqBackup; version=$reqVersion; expectedRuntimeId=$reqRtId; pid=2147483647
            })
        } catch { $threw = $true }
        if (-not $threw -or (Test-Path -LiteralPath (Join-Path $c.Stage 'ready'))) {
            throw "Negative rollback case '$neg' was not refused before ready"
        }
        if ($neg -eq 'junction-backup') { Remove-AvibePathNoFollow $reqBackup }
    }

    if ($isDisposableCiRunner) {
        # --- Item 4 real red test: tamper backup AFTER ready while helper waits on live pid -> post-wait pre-swap recheck refuses swap ---
        $t4 = New-SignedRollbackCase 'post-wait-tamper'
        $tamperTarget = Join-Path $t4.Bak 'app.exe'
        $readyMarker = Join-Path $t4.Stage 'ready'
        $tamperCmd = @"
`$deadline = (Get-Date).AddSeconds(20)
while (-not (Test-Path -LiteralPath '$readyMarker')) {
    if ((Get-Date) -gt `$deadline) { exit 1 }
    Start-Sleep -Milliseconds 50
}
`$b = [IO.File]::ReadAllBytes('$tamperTarget')
`$b[4096] = `$b[4096] -bxor 1
[IO.File]::WriteAllBytes('$tamperTarget', `$b)
"@
        $tamperProc = Microsoft.PowerShell.Management\Start-Process `
            -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') `
            -ArgumentList @('-NoProfile', '-NonInteractive', '-Command', $tamperCmd) `
            -PassThru
        $fixtureProcesses.Add($tamperProc)
        $t4Threw = $false
        try {
            Invoke-AvibeRollback ([pscustomobject]@{
                directory=$t4.Inst; staging=$t4.Stage; executable=(Join-Path $t4.Inst 'app.exe');
                backup=$t4.Bak; version='3.1.1'; expectedRuntimeId=$t4.RtId; pid=$tamperProc.Id
            })
        } catch { $t4Threw = $true }
        if (-not $t4Threw) { throw 'Item 4: post-wait pre-swap recheck failed to catch tamper during Wait-Process' }
        if (-not (Test-Path -LiteralPath $readyMarker)) { throw 'Item 4: pre-ready check should have passed before tamper' }
        if ((Get-FileHash (Join-Path $t4.Inst 'app.exe')).Hash -ne (Get-FileHash $next).Hash) {
            throw 'Item 4: tampered backup was swapped into installation directory'
        }
    }

    # --- Item 3 real red tests: nested NTFS junction preserved by Remove-AvibePathNoFollow and refused by Copy-AvibeDirectoryContentsNoFollow ---
    $juncExt = Join-Path $root 'nested-junc-external'
    $juncOuter = Join-Path $root 'nested-junc-outer'
    $juncCopyDst = Join-Path $root 'nested-junc-copy-dst'
    [IO.Directory]::CreateDirectory($juncExt) | Out-Null
    [IO.Directory]::CreateDirectory((Join-Path $juncOuter 'inner')) | Out-Null
    [IO.File]::WriteAllText((Join-Path $juncExt 'keep.txt'), 'must-survive')
    [IO.File]::WriteAllText((Join-Path $juncOuter 'inner\owned.txt'), 'owned')
    New-TestJunction (Join-Path $juncOuter 'inner\link') $juncExt
    $copyThrew = $false
    try { Copy-AvibeDirectoryContentsNoFollow $juncOuter $juncCopyDst } catch { $copyThrew = $true }
    if (-not $copyThrew) { throw 'Item 3: Copy-AvibeDirectoryContentsNoFollow followed a nested NTFS junction' }
    if (Test-Path -LiteralPath (Join-Path $juncCopyDst 'inner\link\keep.txt')) {
        throw 'Item 3: Copy-AvibeDirectoryContentsNoFollow copied files through nested junction'
    }
    Remove-AvibePathNoFollow $juncOuter
    if (Test-Path -LiteralPath $juncOuter) { throw 'Item 3: Remove-AvibePathNoFollow did not remove outer directory' }
    if ([IO.File]::ReadAllText((Join-Path $juncExt 'keep.txt')) -ne 'must-survive') {
        throw 'Item 3: Remove-AvibePathNoFollow deleted files behind nested NTFS junction'
    }

    # --- Item 6 real NTFS R5-failure restore WITH RETRIES (transient lock on displaced dir) ---
    $r5Parent = Join-Path $root 'rb-r5-retry'
    $r5Inst = Join-Path $r5Parent 'Avibe'
    $r5Src = Join-Path $r5Parent '.avibe-rollback-previous'
    $r5Displaced = Join-Path $r5Parent '.avibe-rollback-displaced'
    foreach ($d in @($r5Inst, $r5Src)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $next -Destination (Join-Path $r5Inst 'app.exe')
    [IO.File]::WriteAllText((Join-Path $r5Inst 'brief-lock.txt'), 'lock-me')
    Copy-Item -LiteralPath $old -Destination (Join-Path $r5Src 'app.exe')
    [IO.File]::WriteAllText((Join-Path $r5Src 'lock.txt'), 'locked')
    # Hold $r5Src\lock.txt so R5 fails; simultaneously wait for $r5Displaced to appear and lock a file inside it for 600ms so single-shot restore fails and only retried restore succeeds!
    $srcLock = [IO.File]::Open((Join-Path $r5Src 'lock.txt'), [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
    $dispLockTarget = Join-Path $r5Displaced 'brief-lock.txt'
    $dispPollingMarker = Join-Path $r5Parent 'disp-polling'
    $dispLockCmd = @"
[IO.File]::WriteAllText('$dispPollingMarker', 'ready')
`$deadline = (Get-Date).AddSeconds(10)
while (-not (Test-Path -LiteralPath '$dispLockTarget')) {
    if ((Get-Date) -gt `$deadline) { exit 0 }
    Start-Sleep -Milliseconds 10
}
try {
    `$s = [IO.File]::Open('$dispLockTarget', [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
    try { Start-Sleep -Milliseconds 600 } finally { `$s.Dispose() }
} catch { }
"@
    $dispLockProc = Microsoft.PowerShell.Management\Start-Process `
        -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') `
        -ArgumentList @('-NoProfile', '-NonInteractive', '-Command', $dispLockCmd) `
        -PassThru
    $fixtureProcesses.Add($dispLockProc)
    $pollWait = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath $dispPollingMarker)) {
        if ([DateTime]::UtcNow -gt $pollWait) { throw 'Displaced-lock helper did not start polling' }
        Start-Sleep -Milliseconds 25
    }
    $r5Threw = $false
    try {
        & $realSwapBlock $r5Inst $r5Src $r5Displaced
    } catch { $r5Threw = $true } finally { $srcLock.Dispose() }
    if (-not $r5Threw) { throw 'Expected R5 swap to fail when source dir has an open handle' }
    if ((Get-FileHash (Join-Path $r5Inst 'app.exe')).Hash -ne (Get-FileHash $next).Hash) {
        throw 'Item 6: R5 failure did not restore displaced current app across transient lock'
    }
    if (Test-Path -LiteralPath $r5Displaced) { throw 'Item 6: R5 retried restore left displaced directory behind' }

    if ($isDisposableCiRunner) {
        # --- Item 6 R4-failure relaunches intact current app B ---
        $r4 = New-SignedRollbackCase 'r4-fail-relaunch'
        [IO.File]::WriteAllText((Join-Path $r4.Inst 'hold.txt'), 'held')
        $holdR4 = [IO.File]::Open((Join-Path $r4.Inst 'hold.txt'), [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        $r4Threw = $false
        try {
            Invoke-AvibeRollback ([pscustomobject]@{
                directory=$r4.Inst; staging=$r4.Stage; executable=(Join-Path $r4.Inst 'app.exe');
                backup=$r4.Bak; version='3.1.1'; expectedRuntimeId=$r4.RtId; pid=2147483647
            })
        } catch { $r4Threw = $true } finally { $holdR4.Dispose() }
        if (-not $r4Threw) { throw 'Expected R4 failure to throw when $INSTDIR has an open handle' }
        if ((Get-FileHash (Join-Path $r4.Inst 'app.exe')).Hash -ne (Get-FileHash $next).Hash) {
            throw 'R4 failure damaged current app'
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath (Join-Path $r4.Inst 'ran-new'))) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'R4 failure did not relaunch intact current app B' }
            Start-Sleep -Milliseconds 100
        }
    }

    # Prove on real Windows NTFS that denying only ExecuteFile (`0x20`) on a binary leaves
    # Read/Hash and Delete intact while blocking CreateProcess with Access Denied (5),
    # matching the rollback live gate's post-prepare startup failure obstacle.
    $aclDir = Join-Path $root 'acl-exec-deny'
    New-Item -ItemType Directory -Path $aclDir -Force | Out-Null
    $aclExe = Join-Path $aclDir 'probe.exe'
    Copy-Item -LiteralPath $old -Destination $aclExe -Force
    $meSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $aclObj = Get-Acl -LiteralPath $aclExe
    $aclObj.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($meSid, [Security.AccessControl.FileSystemRights]::ExecuteFile, 'Deny'))
    Set-Acl -LiteralPath $aclExe -AclObject $aclObj
    if ((Get-FileHash -LiteralPath $aclExe -Algorithm SHA256).Hash -ne (Get-FileHash -LiteralPath $old -Algorithm SHA256).Hash) {
        throw 'ExecuteFile deny unexpectedly broke file Read/Hash'
    }
    $execDenied = $false
    try {
        $psi = [Diagnostics.ProcessStartInfo]::new($aclExe)
        $psi.UseShellExecute = $false
        $p = [Diagnostics.Process]::Start($psi)
        if ($p) { try { $p.Kill() } catch { }; $p.Dispose() }
    } catch [System.ComponentModel.Win32Exception] {
        if ($_.Exception.NativeErrorCode -eq 5) { $execDenied = $true }
    } catch {
        if ($_.Exception.InnerException -is [System.ComponentModel.Win32Exception] -and $_.Exception.InnerException.NativeErrorCode -eq 5) {
            $execDenied = $true
        }
    }
    if (-not $execDenied) { throw 'ExecuteFile deny did not reject CreateProcess with Win32 ERROR_ACCESS_DENIED (5)' }
    Remove-Item -LiteralPath $aclExe -Force
    if (Test-Path -LiteralPath $aclExe) { throw 'ExecuteFile deny unexpectedly prevented deleting the file' }

    # Prove Windows PowerShell 5.1 Authenticode check fails when inheriting PowerShell 7's
    # PSModulePath (capturing the exact error text) and succeeds once PSModulePath is removed.
    if ($isDisposableCiRunner) {
        $pwshExe = Get-Command pwsh.exe -ErrorAction SilentlyContinue
        if ($null -eq $pwshExe) { throw 'Expected pwsh.exe on GitHub-hosted windows-latest runner' }
        $ps7ModulePath = (& $pwshExe.Source -NoProfile -NonInteractive -Command '$env:PSModulePath' | Out-String).Trim()
        if ([string]::IsNullOrWhiteSpace($ps7ModulePath)) { throw 'Could not read PSModulePath from PowerShell 7' }
        $winPs51 = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $checkScript = "`$ErrorActionPreference='Stop'; `$s=Get-AuthenticodeSignature -LiteralPath `$env:AVIBE_CHECK_PE; if (`$s.Status -ne 'Valid') { exit 2 }; exit 0"
        $psiBad = [Diagnostics.ProcessStartInfo]::new($winPs51)
        $psiBad.UseShellExecute = $false
        $psiBad.RedirectStandardOutput = $true
        $psiBad.RedirectStandardError = $true
        $psiBad.Arguments = "-NoProfile -NonInteractive -Command `"$checkScript`""
        $psiBad.EnvironmentVariables['AVIBE_CHECK_PE'] = $old
        $psiBad.EnvironmentVariables['PSModulePath'] = $ps7ModulePath
        $procBad = [Diagnostics.Process]::Start($psiBad)
        $badOutTask = $procBad.StandardOutput.ReadToEndAsync()
        $badErrTask = $procBad.StandardError.ReadToEndAsync()
        $procBad.WaitForExit()
        $badOut = $badOutTask.GetAwaiter().GetResult()
        $badErr = $badErrTask.GetAwaiter().GetResult()
        $badExit = $procBad.ExitCode
        $procBad.Dispose()
        Write-Output ("PS5.1-with-PS7-PSModulePath exit={0} stderr={1}" -f $badExit, ($badErr.Trim() -replace '[\r\n]+', ' | '))
        if ($badExit -eq 0 -or $badExit -eq 2) {
            throw "Expected PS 5.1 with inherited PS 7 PSModulePath to fail before signature check (got exit=$badExit out=$badOut)"
        }

        $psiGood = [Diagnostics.ProcessStartInfo]::new($winPs51)
        $psiGood.UseShellExecute = $false
        $psiGood.RedirectStandardOutput = $true
        $psiGood.RedirectStandardError = $true
        $psiGood.Arguments = "-NoProfile -NonInteractive -Command `"$checkScript`""
        $psiGood.EnvironmentVariables['AVIBE_CHECK_PE'] = $old
        $psiGood.EnvironmentVariables.Remove('PSModulePath')
        $procGood = [Diagnostics.Process]::Start($psiGood)
        $goodOutTask = $procGood.StandardOutput.ReadToEndAsync()
        $goodErrTask = $procGood.StandardError.ReadToEndAsync()
        $procGood.WaitForExit()
        $null = $goodOutTask.GetAwaiter().GetResult()
        $goodErr = $goodErrTask.GetAwaiter().GetResult()
        $goodExit = $procGood.ExitCode
        $procGood.Dispose()
        if ($goodExit -ne 0) {
            throw "Expected PS 5.1 with PSModulePath removed to verify signature (got exit=$goodExit stderr=$goodErr)"
        }

        # Prove explicit $PSHOME Security module import verifies signed/unsigned PEs quickly on a
        # cold ModuleAnalysisCache without triggering module discovery, even with PS 7 PSModulePath.
        function Invoke-Ps51Check([string]$Script, [string]$TargetPe, [string]$PsModulePath, [string]$CachePath) {
            $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Script))
            $psi = [Diagnostics.ProcessStartInfo]::new($winPs51)
            $psi.UseShellExecute = $false
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $psi.Arguments = "-NoProfile -NonInteractive -EncodedCommand $encoded"
            $psi.EnvironmentVariables['AVIBE_CHECK_PE'] = $TargetPe
            if ($null -eq $PsModulePath) {
                $psi.EnvironmentVariables.Remove('PSModulePath')
            } else {
                $psi.EnvironmentVariables['PSModulePath'] = $PsModulePath
            }
            if (-not [string]::IsNullOrEmpty($CachePath)) {
                $psi.EnvironmentVariables['PSModuleAnalysisCachePath'] = $CachePath
            }
            $sw = [Diagnostics.Stopwatch]::StartNew()
            $proc = [Diagnostics.Process]::Start($psi)
            $outTask = $proc.StandardOutput.ReadToEndAsync()
            $errTask = $proc.StandardError.ReadToEndAsync()
            $proc.WaitForExit()
            $sw.Stop()
            $result = @{
                ExitCode = $proc.ExitCode
                Stdout = $outTask.GetAwaiter().GetResult()
                Stderr = $errTask.GetAwaiter().GetResult()
                Seconds = $sw.Elapsed.TotalSeconds
            }
            $proc.Dispose()
            return $result
        }

        $importCheckScript = '$ErrorActionPreference=''Stop''; try{Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1"}catch{}; $s=Get-AuthenticodeSignature -LiteralPath $env:AVIBE_CHECK_PE; if ($s.Status -ne ''Valid'') { exit 2 }; exit 0'
        $coldCacheClean = Join-Path $root 'cold-ps-cache-clean'
        $fastClean = Invoke-Ps51Check $importCheckScript $old $null $coldCacheClean
        Write-Output ("PS5.1-explicit-import-clean exit={0} elapsed={1:F2}s cache_created={2}" -f $fastClean.ExitCode, $fastClean.Seconds, (Test-Path -LiteralPath $coldCacheClean))
        if ($fastClean.ExitCode -ne 0) { throw "Explicit Security import (clean PSModulePath) failed: exit=$($fastClean.ExitCode) stderr=$($fastClean.Stderr)" }
        if ($fastClean.Seconds -ge 25.0) { throw "Explicit Security import took too long on cold cache ($($fastClean.Seconds)s)" }
        if (Test-Path -LiteralPath $coldCacheClean) { throw 'Explicit Security import unexpectedly built ModuleAnalysisCache' }

        $coldCachePs7 = Join-Path $root 'cold-ps-cache-ps7'
        $fastPs7 = Invoke-Ps51Check $importCheckScript $old $ps7ModulePath $coldCachePs7
        Write-Output ("PS5.1-explicit-import-ps7path exit={0} elapsed={1:F2}s cache_created={2}" -f $fastPs7.ExitCode, $fastPs7.Seconds, (Test-Path -LiteralPath $coldCachePs7))
        if ($fastPs7.ExitCode -ne 0) { throw "Explicit Security import (PS7 PSModulePath) failed: exit=$($fastPs7.ExitCode) stderr=$($fastPs7.Stderr)" }
        if ($fastPs7.Seconds -ge 25.0) { throw "Explicit Security import with PS7 PSModulePath took too long ($($fastPs7.Seconds)s)" }
        if (Test-Path -LiteralPath $coldCachePs7) { throw 'Explicit Security import with PS7 PSModulePath unexpectedly built ModuleAnalysisCache' }

        $fastBadSig = Invoke-Ps51Check $importCheckScript $oldUnsigned $null (Join-Path $root 'cold-ps-cache-badsig')
        if ($fastBadSig.ExitCode -ne 2) { throw "Explicit Security import must refuse unsigned PE with exit 2 (got $($fastBadSig.ExitCode) stderr=$($fastBadSig.Stderr))" }

        # Gate deputy 70235: if Import-Module fails to load the .psd1 file, both update_install.rs
        # and update_windows.ps1 continue as before and let the signature alone give the verdict.
        $fallbackCheckScript = '$ErrorActionPreference=''Stop''; try{Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Security\Missing.psd1"}catch{}; $s=Get-AuthenticodeSignature -LiteralPath $env:AVIBE_CHECK_PE; if ($s.Status -ne ''Valid'') { exit 2 }; exit 0'
        $fbGood = Invoke-Ps51Check $fallbackCheckScript $old $null $null
        if ($fbGood.ExitCode -ne 0) { throw "Fallback after failed Security Import-Module should pass valid signature (got exit=$($fbGood.ExitCode) stderr=$($fbGood.Stderr))" }
        $fbBad = Invoke-Ps51Check $fallbackCheckScript $oldUnsigned $null $null
        if ($fbBad.ExitCode -ne 2) { throw "Fallback after failed Security Import-Module should refuse unsigned PE with exit 2 (got exit=$($fbBad.ExitCode) stderr=$($fbBad.Stderr))" }

        # Exercise the real update_windows.ps1 script with broken .psd1 preload paths in a fresh PS 5.1 child.
        $brokenPs1 = Join-Path $root 'update_windows_broken_preload.ps1'
        $origPs1 = [IO.File]::ReadAllText((Join-Path $PSScriptRoot '..\src-tauri\src\update_windows.ps1'))
        if (-not $origPs1.Contains('$avibePsModule.psd1')) { throw 'Expected $PSHOME module preload loop in update_windows.ps1' }
        [IO.File]::WriteAllText($brokenPs1, $origPs1.Replace('$avibePsModule.psd1', '$avibePsModule.missing.psd1'))
        $ps1GoodScript = "`$ErrorActionPreference='Stop'; . '$brokenPs1'; Test-AvibeAuthenticode `$env:AVIBE_CHECK_PE; exit 0"
        $ps1Good = Invoke-Ps51Check $ps1GoodScript $old $null $null
        if ($ps1Good.ExitCode -ne 0) { throw "update_windows.ps1 failed on valid signature after failed Import-Module preload: exit=$($ps1Good.ExitCode) stderr=$($ps1Good.Stderr)" }
        $ps1Bad = Invoke-Ps51Check $ps1GoodScript $oldUnsigned $null $null
        if ($ps1Bad.ExitCode -eq 0 -or ($ps1Bad.Stderr -notmatch 'Authenticode signature invalid')) {
            throw "update_windows.ps1 did not refuse unsigned PE for signature after failed Import-Module preload: exit=$($ps1Bad.ExitCode) stderr=$($ps1Bad.Stderr)"
        }

        # Cold-cache run of unmodified update_windows.ps1 verifying all 3 preloaded modules stay fast without building ModuleAnalysisCache.
        $coldCachePs1 = Join-Path $root 'cold-ps-cache-update-ps1'
        $realPs1 = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\src-tauri\src\update_windows.ps1'))
        $ps1ColdScript = "`$ErrorActionPreference='Stop'; . '$realPs1'; `$null = Join-Path `$env:TEMP 'x'; `$null = '{}' | ConvertFrom-Json; Start-Sleep -Milliseconds 1; Test-AvibeAuthenticode `$env:AVIBE_CHECK_PE; `$null = (Get-FileHash -LiteralPath `$env:AVIBE_CHECK_PE -Algorithm SHA256).Hash; exit 0"
        $ps1Cold = Invoke-Ps51Check $ps1ColdScript $old $null $coldCachePs1
        Write-Output ("update_windows.ps1-cold-3modules exit={0} elapsed={1:F2}s cache_created={2}" -f $ps1Cold.ExitCode, $ps1Cold.Seconds, (Test-Path -LiteralPath $coldCachePs1))
        if ($ps1Cold.ExitCode -ne 0) { throw "Cold-cache update_windows.ps1 3-module check failed: exit=$($ps1Cold.ExitCode) stderr=$($ps1Cold.Stderr)" }
        if ($ps1Cold.Seconds -ge 25.0) { throw "Cold-cache update_windows.ps1 3-module check took too long ($($ps1Cold.Seconds)s)" }
        if (Test-Path -LiteralPath $coldCachePs1) { throw 'update_windows.ps1 3-module preload unexpectedly built ModuleAnalysisCache' }

        # Gate deputy 70559: prove [PowerShell]::Create() inner runspace executes Start-Process
        # quickly on a cold ModuleAnalysisCache without building one and with HadErrors = false.
        $coldCacheRunspace = Join-Path $root 'cold-ps-cache-runspace'
        $runspaceScript = '$ErrorActionPreference=''Stop''; $pl=[PowerShell]::Create(); $null=$pl.AddScript({ param($exe) $ErrorActionPreference=''Stop''; $p=Start-Process -FilePath $exe -ArgumentList @(''/c'',''exit'',''0'') -Wait -PassThru; $p.WaitForExit(); [pscustomobject]@{ ExitCode=$p.ExitCode } }).AddArgument((Join-Path $env:SystemRoot ''System32\cmd.exe'')); try { $res=@($pl.Invoke()); if ($pl.HadErrors -or $res.Count -ne 1 -or $res[0].ExitCode -ne 0) { exit 2 } } finally { $pl.Dispose() }; exit 0'
        $rsCold = Invoke-Ps51Check $runspaceScript $old $null $coldCacheRunspace
        Write-Output ("runspace-Start-Process-cold exit={0} elapsed={1:F2}s cache_created={2}" -f $rsCold.ExitCode, $rsCold.Seconds, (Test-Path -LiteralPath $coldCacheRunspace))
        if ($rsCold.ExitCode -ne 0) { throw "Cold-cache [PowerShell]::Create() Start-Process failed: exit=$($rsCold.ExitCode) stderr=$($rsCold.Stderr)" }
        if ($rsCold.Seconds -ge 25.0) { throw "Cold-cache [PowerShell]::Create() Start-Process took too long ($($rsCold.Seconds)s)" }
        if (Test-Path -LiteralPath $coldCacheRunspace) { throw '[PowerShell]::Create() Start-Process unexpectedly built ModuleAnalysisCache' }
    }

    # Parse-check the live update/rollback gate PowerShell scripts so CI catches syntax errors before dispatch.
    foreach ($liveScript in @(
        (Join-Path $PSScriptRoot 'windows-live-update\run.ps1'),
        (Join-Path $PSScriptRoot 'windows-live-update\user.ps1')
    )) {
        $parseTokens = $null
        $parseErrors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($liveScript, [ref]$parseTokens, [ref]$parseErrors)
        if ($parseErrors -and $parseErrors.Count -gt 0) {
            throw ("PowerShell syntax error in {0}: {1}" -f $liveScript, ($parseErrors | ForEach-Object { $_.Message } | Out-String))
        }
    }

    $assertionsPassed = $true
    Write-Output 'Native Windows update path normalization, success, rename-first restore and hardened rollback fixtures passed.'
} finally {
    $processCleanupErrors = @()
    foreach ($process in $fixtureProcesses) {
        try {
            if (-not $process.WaitForExit(10000)) {
                Write-Warning "Stopping fixture process PID $($process.Id) after a 10-second exit wait."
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
    foreach ($cert in $createdCerts) {
        try {
            $rootStore = [System.Security.Cryptography.X509Certificates.X509Store]::new('Root', 'LocalMachine')
            $rootStore.Open('ReadWrite')
            try { $rootStore.Remove($cert) } finally { $rootStore.Close() }
        } catch { }
        try {
            $myStore = [System.Security.Cryptography.X509Certificates.X509Store]::new('My', 'CurrentUser')
            $myStore.Open('ReadWrite')
            try { $myStore.Remove($cert) } finally { $myStore.Close() }
        } catch { }
    }
    if ($processCleanupErrors.Count -gt 0) { throw $processCleanupErrors[0] }
    try {
        Remove-AvibePathNoFollow $root
    } catch {
        if (-not $assertionsPassed) { throw }
        Write-Warning "Fixtures passed, but temporary directory cleanup failed for '${root}': $_"
    }
}
