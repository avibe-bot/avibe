# Hosted Windows proof for desktop/src-tauri/windows/hooks.nsh and driver-aware rollback.
# Compiles real NSIS installers with hash-pinned NSIS 3.11 (same pin as native_update/build.py)
# and proves:
#   0. Red control (without hooks.nsh): a 3s running cua-driver.exe is silently skipped (old driver left under new app).
#   1. With hooks.nsh: a 3s running cua-driver.exe is renamed immediately and replaced by the new driver
#      (tested with spaces, single quote, Chinese characters, and an 8.3 short path).
#   2. With hooks.nsh: missing/removed driver never fails the update and records the missing state.
#   3. With hooks.nsh: driver held open without FILE_SHARE_DELETE beyond 15s still updates the app
#      and leaves computer-use\cua-driver.stale so the new app refuses the old driver; a later install clears it.
#   4. With hooks.nsh: an installer aborted before copy restores the renamed driver via .onInstFailed.
#   5. Rollback with cua-driver.exe running for 3s (and leftover renamed/stale files) restores the old app whole.
param(
    [Parameter(Mandatory)][string]$Root,
    [Parameter(Mandatory)][string]$Old,
    [Parameter(Mandatory)][bool]$IsDisposableCiRunner,
    $GoodCert = $null
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../src-tauri/src/update_windows.ps1"

$NSIS_URL = 'https://github.com/tauri-apps/binary-releases/releases/download/nsis-3.11/nsis-3.11.zip'
$NSIS_SHA256 = 'c7d27f780ddb6cffb4730138cd1591e841f4b7edb155856901cdf5f214394fa1'

$hookRoot = Join-Path $Root 'driver-hook'
[IO.Directory]::CreateDirectory($hookRoot) | Out-Null
$hookProcs = [Collections.Generic.List[Diagnostics.Process]]::new()

function Assert-Hook([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw "Windows driver hook test: $Message" }
}

function Get-PinnedMakensis([string]$ToolsDir) {
    $makensis = Join-Path $ToolsDir 'nsis-3.11\makensis.exe'
    if (Test-Path -LiteralPath $makensis) { return $makensis }
    [IO.Directory]::CreateDirectory($ToolsDir) | Out-Null
    $zipPath = Join-Path $ToolsDir 'nsis-3.11.zip'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $client = New-Object System.Net.WebClient
    try {
        $client.DownloadFile($NSIS_URL, $zipPath)
    } finally {
        $client.Dispose()
    }
    $actual = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-Hook ($actual -eq $NSIS_SHA256) "Pinned NSIS 3.11 digest mismatch: $actual"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $ToolsDir)
    Assert-Hook (Test-Path -LiteralPath $makensis) 'Pinned NSIS archive lacks makensis.exe'
    return $makensis
}

function Build-DriverStub([string]$OutputPath, [string]$ClassName, [string]$Tag) {
    $source = @"
using System;
using System.IO;
using System.Threading;
public class $ClassName {
    public static int Main(string[] args) {
        var tag = "$Tag";
        if (args.Length >= 2 && !string.IsNullOrEmpty(args[1])) {
            File.WriteAllText(args[1], tag);
        }
        int ms = 0;
        if (args.Length >= 1) { int.TryParse(args[0], out ms); }
        if (ms > 0) { Thread.Sleep(ms); }
        return 0;
    }
}
"@
    Add-Type -TypeDefinition $source -OutputAssembly $OutputPath -OutputType ConsoleApplication
}

function Build-ShellV2Stub([string]$OutputPath) {
    $source = @'
using System;
using System.IO;
using System.Reflection;
using System.Threading;
[assembly: AssemblyProduct("Avibe")]
[assembly: AssemblyInformationalVersion("3.1.2")]
public class HookShellV2 {
    public static int Main(string[] args) {
        var dir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        if (args.Length == 1 && args[0] == "--prepare-runtime") {
            var sleepMs = Environment.GetEnvironmentVariable("AVIBE_TEST_PREPARE_MS");
            int ms = 0;
            if (!string.IsNullOrEmpty(sleepMs) && int.TryParse(sleepMs, out ms) && ms > 0) {
                Thread.Sleep(ms);
            }
            var cu = Path.Combine(dir, "computer-use");
            var state = File.Exists(Path.Combine(cu, "cua-driver.stale"))
                ? "stale"
                : (!File.Exists(Path.Combine(cu, "cua-driver.exe")) ? "missing" : "ok");
            var logPath = Environment.GetEnvironmentVariable("AVIBE_TEST_PREPARE_LOG");
            if (!string.IsNullOrEmpty(logPath)) {
                File.WriteAllText(logPath, state);
            }
            return 0;
        }
        File.WriteAllText(Path.Combine(dir, "ran-new"), "started");
        Thread.Sleep(500);
        return 0;
    }
}
'@
    Add-Type -TypeDefinition $source -OutputAssembly $OutputPath -OutputType ConsoleApplication
}

function Start-RunningDriver([string]$DriverExe, [int]$DurationMs, [string]$StartedMarker) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $DriverExe
    $psi.Arguments = "$DurationMs `"$StartedMarker`""
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $proc = [Diagnostics.Process]::Start($psi)
    $hookProcs.Add($proc)
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath $StartedMarker)) {
        if ($proc.HasExited) { throw "Driver stub exited before writing started marker (exit $($proc.ExitCode))" }
        if ([DateTime]::UtcNow -gt $deadline) { throw 'Timed out waiting for running driver stub to start' }
        Start-Sleep -Milliseconds 25
    }
    return $proc
}

function Invoke-Nsis([string]$InstallerExe, [string]$TargetDir) {
    $p = Microsoft.PowerShell.Management\Start-Process -FilePath $InstallerExe -ArgumentList @('/S', '/UPDATE', "/D=$TargetDir") -Wait -PassThru
    $hookProcs.Add($p)
    return $p.ExitCode
}

function Compile-FixtureInstaller(
    [string]$Makensis,
    [string]$ScriptPath,
    [string]$OutputExe,
    [string]$HooksNsh,
    [string]$ShellNew,
    [string]$DriverNew,
    [int]$UseHooks,
    [int]$IncludeDriver,
    [int]$AbortBeforeCopy
) {
    $nsiArgs = @(
        '/V2',
        '/INPUTCHARSET', 'UTF8',
        "/DOUTPUT=$OutputExe",
        "/DHOOKS_NSH=$HooksNsh",
        "/DSHELL_NEW=$ShellNew",
        "/DDRIVER_NEW=$DriverNew",
        "/DUSE_HOOKS=$UseHooks",
        "/DINCLUDE_DRIVER=$IncludeDriver",
        "/DABORT_BEFORE_COPY=$AbortBeforeCopy",
        $ScriptPath
    )
    $out = & $Makensis @nsiArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("makensis failed ($LASTEXITCODE):`n" + ($out | Out-String))
    }
    Assert-Hook (Test-Path -LiteralPath $OutputExe) "Compiled installer missing: $OutputExe"
}

try {
    $makensis = Get-PinnedMakensis (Join-Path $hookRoot 'nsis-tools')
    $hooksNsh = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\src-tauri\windows\hooks.nsh'))
    Assert-Hook (Test-Path -LiteralPath $hooksNsh) "hooks.nsh missing at $hooksNsh"

    $driverV1 = Join-Path $hookRoot 'cua-driver-v1.exe'
    $driverV2 = Join-Path $hookRoot 'cua-driver-v2.exe'
    $shellV2 = Join-Path $hookRoot 'avibe-desktop-v2.exe'
    Build-DriverStub $driverV1 'DriverStubV1' 'v1'
    Build-DriverStub $driverV2 'DriverStubV2' 'v2'
    Build-ShellV2Stub $shellV2
    if ($IsDisposableCiRunner -and $null -ne $GoodCert) {
        foreach ($pe in @($driverV1, $driverV2, $shellV2)) {
            $sig = Set-AuthenticodeSignature -LiteralPath $pe -Certificate $GoodCert -HashAlgorithm SHA256
            Assert-Hook ($sig.Status -eq 'Valid') "Failed to sign fixture PE $pe"
        }
    }
    $hashOldShell = (Get-FileHash -LiteralPath $Old -Algorithm SHA256).Hash
    $hashNewShell = (Get-FileHash -LiteralPath $shellV2 -Algorithm SHA256).Hash
    $hashDriverV1 = (Get-FileHash -LiteralPath $driverV1 -Algorithm SHA256).Hash
    $hashDriverV2 = (Get-FileHash -LiteralPath $driverV2 -Algorithm SHA256).Hash
    Assert-Hook ($hashDriverV1 -ne $hashDriverV2) 'v1 and v2 driver stubs must have distinct hashes'

    $nsiScript = Join-Path $hookRoot 'fixture-hooks.nsi'
    @'
Unicode true
!include MUI2.nsh
!include FileFunc.nsh
!include LogicLib.nsh
!if "${USE_HOOKS}" == "1"
  !include "${HOOKS_NSH}"
!endif
!define MAINBINARYNAME "avibe-desktop"
Var PassiveMode
Var UpdateMode
Name "Avibe"
OutFile "${OUTPUT}"
RequestExecutionLevel user
SilentInstall silent
AutoCloseWindow true
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"
VIProductVersion "3.1.2.0"
VIFileVersion "3.1.2.0"
VIAddVersionKey /LANG=${LANG_ENGLISH} "ProductName" "Avibe"
VIAddVersionKey /LANG=${LANG_ENGLISH} "FileDescription" "Avibe"
VIAddVersionKey /LANG=${LANG_ENGLISH} "LegalCopyright" "Fixture only"
VIAddVersionKey /LANG=${LANG_ENGLISH} "FileVersion" "3.1.2"
VIAddVersionKey /LANG=${LANG_ENGLISH} "ProductVersion" "3.1.2"
Function .onInit
  StrCpy $PassiveMode 0
  StrCpy $UpdateMode 1
FunctionEnd
Section Install
  SetOutPath "$INSTDIR"
  !if "${USE_HOOKS}" == "1"
    !insertmacro NSIS_HOOK_PREINSTALL
  !endif
  !if "${ABORT_BEFORE_COPY}" == "1"
    SetErrorLevel 1
    Abort
  !endif
  ReadEnvStr $0 "AVIBE_TEST_RELEASE_LOCK_DIR"
  StrCmp $0 "" release_lock_done
    FileOpen $1 "$0\preinstall-done" w
    FileWrite $1 "done"
    FileClose $1
    StrCpy $2 0
  release_lock_wait:
    IfFileExists "$0\lock-released" release_lock_done
    IntCmp $2 50 release_lock_done 0 release_lock_done
    Sleep 100
    IntOp $2 $2 + 1
    Goto release_lock_wait
  release_lock_done:
    ClearErrors
  File "/oname=${MAINBINARYNAME}.exe" "${SHELL_NEW}"
  CreateDirectory "$INSTDIR\computer-use"
  !if "${INCLUDE_DRIVER}" == "1"
    File /a "/oname=computer-use\cua-driver.exe" "${DRIVER_NEW}"
  !endif
  WriteUninstaller "$INSTDIR\uninstall.exe"
  !if "${USE_HOOKS}" == "1"
    !insertmacro NSIS_HOOK_POSTINSTALL
  !endif
SectionEnd
; As Tauri's own template tells its uninstaller that it is part of an update.
Function un.onInit
  ${GetOptions} $CMDLINE "/UPDATE" $UpdateMode
  ${IfNot} ${Errors}
    StrCpy $UpdateMode 1
  ${EndIf}
FunctionEnd
Section Uninstall
  ReadEnvStr $0 "AVIBE_TEST_ABORT_UNINSTALL"
  StrCmp $0 "1" 0 +3
    SetErrorLevel 1
    Abort
  Delete "$INSTDIR\${MAINBINARYNAME}.exe"
  Delete "$INSTDIR\computer-use\cua-driver.exe"
  Delete "$INSTDIR\uninstall.exe"
  RMDir /REBOOTOK "$INSTDIR\computer-use"
  RMDir "$INSTDIR"
  !if "${USE_HOOKS}" == "1"
    !insertmacro NSIS_HOOK_POSTUNINSTALL
  !endif
SectionEnd
'@ | Set-Content -LiteralPath $nsiScript -Encoding UTF8

    $controlInstaller = Join-Path $hookRoot 'control-no-hooks.exe'
    $fixedInstaller = Join-Path $hookRoot 'repaired-with-hooks.exe'
    $noDriverInstaller = Join-Path $hookRoot 'repaired-no-driver.exe'
    $abortInstaller = Join-Path $hookRoot 'repaired-abort-before-copy.exe'
    Compile-FixtureInstaller $makensis $nsiScript $controlInstaller $hooksNsh $shellV2 $driverV2 0 1 0
    Compile-FixtureInstaller $makensis $nsiScript $fixedInstaller $hooksNsh $shellV2 $driverV2 1 1 0
    Compile-FixtureInstaller $makensis $nsiScript $noDriverInstaller $hooksNsh $shellV2 $driverV2 1 0 0
    Compile-FixtureInstaller $makensis $nsiScript $abortInstaller $hooksNsh $shellV2 $driverV2 1 1 1
    $fixedInfo = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($fixedInstaller)
    Assert-Hook ($fixedInfo.ProductName -eq 'Avibe' -and $fixedInfo.ProductVersion -eq '3.1.2') "Fixture installer PE metadata mismatch: ProductName='$($fixedInfo.ProductName)' ProductVersion='$($fixedInfo.ProductVersion)'"

    # --- 0. RED CONTROL (without hooks.nsh): running 3s driver is silently skipped, leaving old driver under new app ---
    $ctrlDir = Join-Path $hookRoot 'case0-control'
    [IO.Directory]::CreateDirectory((Join-Path $ctrlDir 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $ctrlDir 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $ctrlDir 'computer-use\cua-driver.exe')
    $ctrlProc = Start-RunningDriver (Join-Path $ctrlDir 'computer-use\cua-driver.exe') 3000 (Join-Path $hookRoot 'ctrl-started')
    $ctrlExit = Invoke-Nsis $controlInstaller $ctrlDir
    $null = $ctrlProc.WaitForExit(10000)
    Assert-Hook ($ctrlExit -eq 0) "Control installer unexpectedly exited $ctrlExit"
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $ctrlDir 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashNewShell) 'Control did not update shell'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $ctrlDir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV1) 'Red control failed to reproduce silent stale-driver skip without hooks.nsh'

    # --- 1. GREEN (with hooks.nsh): 3s running driver in path with spaces, single quote, and Chinese letters ---
    $case1Dir = Join-Path $hookRoot "Avibe O'Brien 测试 3s"
    [IO.Directory]::CreateDirectory((Join-Path $case1Dir 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case1Dir 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case1Dir 'computer-use\cua-driver.exe')
    $prepLog1 = Join-Path $hookRoot 'prep1.txt'
    $env:AVIBE_TEST_PREPARE_MS = '3500'
    $env:AVIBE_TEST_PREPARE_LOG = $prepLog1
    try {
        $p1 = Start-RunningDriver (Join-Path $case1Dir 'computer-use\cua-driver.exe') 3000 (Join-Path $hookRoot 'case1-started')
        $sw1 = [Diagnostics.Stopwatch]::StartNew()
        $exit1 = Invoke-Nsis $fixedInstaller $case1Dir
        $sw1.Stop()
        $null = $p1.WaitForExit(10000)
    } finally {
        Remove-Item Env:AVIBE_TEST_PREPARE_MS -ErrorAction SilentlyContinue
        Remove-Item Env:AVIBE_TEST_PREPARE_LOG -ErrorAction SilentlyContinue
    }
    Assert-Hook ($exit1 -eq 0) "Case 1 installer failed with exit $exit1"
    Assert-Hook ($sw1.Elapsed.TotalSeconds -lt 12) "Case 1 waited unexpectedly long ($($sw1.Elapsed.TotalSeconds)s); rename should be immediate"
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case1Dir 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashNewShell) 'Case 1 shell was not updated'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case1Dir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV2) 'Case 1 driver was not replaced with new binary'
    Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $case1Dir 'computer-use\cua-driver.stale'))) 'Case 1 unexpectedly created stale marker'
    Assert-Hook ((Get-Content -LiteralPath $prepLog1 -Raw).Trim() -eq 'ok') "Case 1 prepare-runtime saw unexpected driver state"
    $leftovers1 = @(Get-ChildItem -LiteralPath (Join-Path $case1Dir 'computer-use') -Filter 'cua-driver.old.*.exe')
    Assert-Hook ($leftovers1.Count -eq 0) "Case 1 post-install cleanup did not remove renamed old driver after 3s helper exited"

    # --- 1b. GREEN (with hooks.nsh): 3s running driver addressed via Windows 8.3 short path ---
    $case1bLong = Join-Path $hookRoot 'Long Avibe Installation Folder Name'
    [IO.Directory]::CreateDirectory((Join-Path $case1bLong 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case1bLong 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case1bLong 'computer-use\cua-driver.exe')
    $fso = New-Object -ComObject Scripting.FileSystemObject
    $case1bShort = $fso.GetFolder($case1bLong).ShortPath
    $p1b = Start-RunningDriver (Join-Path $case1bLong 'computer-use\cua-driver.exe') 3000 (Join-Path $hookRoot 'case1b-started')
    $exit1b = Invoke-Nsis $fixedInstaller $case1bShort
    $null = $p1b.WaitForExit(10000)
    Assert-Hook ($exit1b -eq 0) "Case 1b (8.3 short path '$case1bShort') exited $exit1b"
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case1bLong 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashNewShell) 'Case 1b shell not updated'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case1bLong 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV2) 'Case 1b driver not updated'

    # --- 2. GREEN (with hooks.nsh): driver removed (AV scenario) -> zero wait, app updates, missing state observed ---
    $case2Dir = Join-Path $hookRoot 'case2-removed'
    [IO.Directory]::CreateDirectory((Join-Path $case2Dir 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case2Dir 'avibe-desktop.exe')
    # Deliberately no cua-driver.exe before install, and installer simulates AV removing/blocking the driver copy.
    $prepLog2 = Join-Path $hookRoot 'prep2.txt'
    $env:AVIBE_TEST_PREPARE_LOG = $prepLog2
    try {
        $sw2 = [Diagnostics.Stopwatch]::StartNew()
        $exit2 = Invoke-Nsis $noDriverInstaller $case2Dir
        $sw2.Stop()
    } finally {
        Remove-Item Env:AVIBE_TEST_PREPARE_LOG -ErrorAction SilentlyContinue
    }
    Assert-Hook ($exit2 -eq 0) "Case 2 (missing driver) must not fail update; exited $exit2"
    Assert-Hook ($sw2.Elapsed.TotalSeconds -lt 10) "Case 2 (missing driver) should not wait ($($sw2.Elapsed.TotalSeconds)s)"
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case2Dir 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashNewShell) 'Case 2 shell was not updated'
    Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $case2Dir 'computer-use\cua-driver.exe'))) 'Case 2 driver should stay absent'
    Assert-Hook ((Get-Content -LiteralPath $prepLog2 -Raw).Trim() -eq 'missing') 'Case 2 prepare-runtime did not observe missing driver'

    # --- 3. GREEN (with hooks.nsh): driver held open without FILE_SHARE_DELETE beyond 15s ---
    # Held with FileShare.Read so update_windows.ps1 backup copy succeeds while Rename and File overwrite both fail.
    $case3Parent = Join-Path $hookRoot 'case3-held-parent'
    $case3Dir = Join-Path $case3Parent 'Avibe'
    $case3Backup = Join-Path $case3Parent '.avibe-rollback-previous'
    $case3Stage = Join-Path $hookRoot 'case3-stage'
    foreach ($d in @((Join-Path $case3Dir 'computer-use'), $case3Stage)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case3Dir 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case3Dir 'computer-use\cua-driver.exe')
    $prepLog3 = Join-Path $hookRoot 'prep3.txt'
    $env:AVIBE_TEST_PREPARE_LOG = $prepLog3
    $lockStream = [IO.File]::Open((Join-Path $case3Dir 'computer-use\cua-driver.exe'), [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        $sw3 = [Diagnostics.Stopwatch]::StartNew()
        Invoke-AvibeReplacement ([pscustomobject]@{
            action = 'install'
            directory = $case3Dir
            staging = $case3Stage
            executable = (Join-Path $case3Dir 'avibe-desktop.exe')
            installer = $fixedInstaller
            version = '3.1.2'
            pid = 2147483647
            rollbackBackup = $case3Backup
        })
        $sw3.Stop()
    } finally {
        $lockStream.Dispose()
        Remove-Item Env:AVIBE_TEST_PREPARE_LOG -ErrorAction SilentlyContinue
    }
    Assert-Hook ($sw3.Elapsed.TotalSeconds -ge 14.0) "Case 3 did not wait ~15s while driver was held ($($sw3.Elapsed.TotalSeconds)s)"
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case3Dir 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashNewShell) 'Case 3 shell was not updated'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case3Dir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV1) 'Case 3 locked old driver should remain unreplaced'
    Assert-Hook (Test-Path -LiteralPath (Join-Path $case3Dir 'computer-use\cua-driver.stale')) 'Case 3 did not write computer-use\cua-driver.stale'
    Assert-Hook ((Get-Content -LiteralPath $prepLog3 -Raw).Trim() -eq 'stale') 'Case 3 prepare-runtime did not observe stale driver'
    $deadline3 = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath (Join-Path $case3Dir 'ran-new'))) {
        if ([DateTime]::UtcNow -gt $deadline3) { throw 'Case 3 updated app was not relaunched' }
        Start-Sleep -Milliseconds 100
    }
    # Once the lock is gone, the next installation replaces the driver and clears cua-driver.stale.
    $prepLog3b = Join-Path $hookRoot 'prep3b.txt'
    $env:AVIBE_TEST_PREPARE_LOG = $prepLog3b
    try {
        $exit3b = Invoke-Nsis $fixedInstaller $case3Dir
    } finally {
        Remove-Item Env:AVIBE_TEST_PREPARE_LOG -ErrorAction SilentlyContinue
    }
    Assert-Hook ($exit3b -eq 0) "Case 3 recovery install exited $exit3b"
    Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $case3Dir 'computer-use\cua-driver.stale'))) 'Case 3 recovery did not clear cua-driver.stale'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case3Dir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV2) 'Case 3 recovery did not install new driver'
    Assert-Hook ((Get-Content -LiteralPath $prepLog3b -Raw).Trim() -eq 'ok') 'Case 3 recovery prepare-runtime saw unexpected driver state'

    # --- 3c. GREEN (with hooks.nsh): lock released right after 15s wait -> copy succeeds -> GetFileTime sees replacement and does NOT mark stale ---
    $case3cDir = Join-Path $hookRoot 'case3c-late-release'
    $case3cSync = Join-Path $hookRoot 'case3c-sync'
    foreach ($d in @((Join-Path $case3cDir 'computer-use'), $case3cSync)) { [IO.Directory]::CreateDirectory($d) | Out-Null }
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case3cDir 'avibe-desktop.exe')
    $case3cDriver = Join-Path $case3cDir 'computer-use\cua-driver.exe'
    Copy-Item -LiteralPath $driverV1 -Destination $case3cDriver
    ([IO.FileInfo]$case3cDriver).LastWriteTimeUtc = [DateTime]::SpecifyKind([DateTime]'2025-01-01T00:00:00', 'Utc')
    [IO.File]::WriteAllText((Join-Path $case3cDir 'computer-use\cua-driver.stale'), "blocked`r`n")
    $case3cReady = Join-Path $case3cSync 'holder-ready'
    $case3cPreDone = Join-Path $case3cSync 'preinstall-done'
    $case3cReleased = Join-Path $case3cSync 'lock-released'
    $holderCmd = @"
`$s = [IO.File]::Open('$case3cDriver', [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    [IO.File]::WriteAllText('$case3cReady', 'held')
    `$deadline = (Get-Date).AddSeconds(40)
    while (-not (Test-Path -LiteralPath '$case3cPreDone')) {
        if ((Get-Date) -gt `$deadline) { break }
        Start-Sleep -Milliseconds 50
    }
} finally {
    `$s.Dispose()
    [IO.File]::WriteAllText('$case3cReleased', 'released')
}
"@
    $holderProc = Microsoft.PowerShell.Management\Start-Process `
        -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') `
        -ArgumentList @('-NoProfile', '-NonInteractive', '-Command', $holderCmd) `
        -PassThru
    $hookProcs.Add($holderProc)
    $readyDeadline = [DateTime]::UtcNow.AddSeconds(15)
    while (-not (Test-Path -LiteralPath $case3cReady)) {
        if ([DateTime]::UtcNow -gt $readyDeadline) { throw 'Case 3c lock holder did not acquire handle' }
        Start-Sleep -Milliseconds 50
    }
    $prepLog3c = Join-Path $hookRoot 'prep3c.txt'
    $env:AVIBE_TEST_RELEASE_LOCK_DIR = $case3cSync
    $env:AVIBE_TEST_PREPARE_LOG = $prepLog3c
    try {
        $exit3c = Invoke-Nsis $fixedInstaller $case3cDir
        $null = $holderProc.WaitForExit(10000)
    } finally {
        Remove-Item Env:AVIBE_TEST_RELEASE_LOCK_DIR -ErrorAction SilentlyContinue
        Remove-Item Env:AVIBE_TEST_PREPARE_LOG -ErrorAction SilentlyContinue
    }
    Assert-Hook ($exit3c -eq 0) "Case 3c late-release install exited $exit3c"
    Assert-Hook ((Get-FileHash -LiteralPath $case3cDriver -Algorithm SHA256).Hash -eq $hashDriverV2) 'Case 3c late-release copy did not replace driver'
    Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $case3cDir 'computer-use\cua-driver.stale'))) 'Case 3c GetFileTime falsely kept/wrote cua-driver.stale after successful replacement'
    Assert-Hook ((Get-Content -LiteralPath $prepLog3c -Raw).Trim() -eq 'ok') 'Case 3c prepare-runtime saw unexpected driver state'

    # --- 4. GREEN (with hooks.nsh): abort before copy (e.g. CheckIfAppIsRunning Cancel) restores renamed driver ---
    $case4Dir = Join-Path $hookRoot 'case4-abort'
    [IO.Directory]::CreateDirectory((Join-Path $case4Dir 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case4Dir 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case4Dir 'computer-use\cua-driver.exe')
    $exit4 = Invoke-Nsis $abortInstaller $case4Dir
    Assert-Hook ($exit4 -ne 0) 'Case 4 abort installer should exit non-zero'
    Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $case4Dir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV1) 'Case 4 .onInstFailed did not restore cua-driver.exe'
    Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $case4Dir 'computer-use\cua-driver.stale'))) 'Case 4 abort should not leave stale marker'
    $leftovers4 = @(Get-ChildItem -LiteralPath (Join-Path $case4Dir 'computer-use') -Filter 'cua-driver.old.*.exe')
    Assert-Hook ($leftovers4.Count -eq 0) 'Case 4 abort left renamed driver behind'

    # --- 4b & 4c. UNINSTALL (with hooks.nsh): aborted uninstall preserves cua-driver.stale; completed uninstall removes .stale, .old.*.exe, and empty dirs ---
    $case4uDir = Join-Path $hookRoot 'case4-uninstall'
    [IO.Directory]::CreateDirectory((Join-Path $case4uDir 'computer-use')) | Out-Null
    Copy-Item -LiteralPath $Old -Destination (Join-Path $case4uDir 'avibe-desktop.exe')
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case4uDir 'computer-use\cua-driver.exe')
    $exit4uInit = Invoke-Nsis $fixedInstaller $case4uDir
    Assert-Hook ($exit4uInit -eq 0) "Case 4u setup install exited $exit4uInit"
    [IO.File]::WriteAllText((Join-Path $case4uDir 'computer-use\cua-driver.stale'), "blocked`r`n")
    Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $case4uDir 'computer-use\cua-driver.old.0.exe')
    $uninstExe = Join-Path $case4uDir 'uninstall.exe'
    Assert-Hook (Test-Path -LiteralPath $uninstExe) 'Case 4u uninstaller was not written'
    $env:AVIBE_TEST_ABORT_UNINSTALL = '1'
    try {
        $unAbort = Microsoft.PowerShell.Management\Start-Process -FilePath $uninstExe -ArgumentList @('/S', "_?=$case4uDir") -Wait -PassThru
        $hookProcs.Add($unAbort)
    } finally {
        Remove-Item Env:AVIBE_TEST_ABORT_UNINSTALL -ErrorAction SilentlyContinue
    }
    Assert-Hook ($unAbort.ExitCode -ne 0) 'Case 4b aborted uninstall should exit non-zero'
    Assert-Hook (Test-Path -LiteralPath (Join-Path $case4uDir 'computer-use\cua-driver.stale')) 'Case 4b aborted uninstall must preserve cua-driver.stale'
    Assert-Hook (Test-Path -LiteralPath (Join-Path $case4uDir 'computer-use\cua-driver.old.0.exe')) 'Case 4b aborted uninstall must preserve cua-driver.old.0.exe'
    $unOk = Microsoft.PowerShell.Management\Start-Process -FilePath $uninstExe -ArgumentList @('/S') -Wait -PassThru
    $hookProcs.Add($unOk)
    $unDeadline = [DateTime]::UtcNow.AddSeconds(15)
    while (Test-Path -LiteralPath $case4uDir) {
        if ([DateTime]::UtcNow -gt $unDeadline) { throw 'Case 4c completed uninstall left cua-driver.stale, cua-driver.old.*.exe, or install dir behind' }
        Start-Sleep -Milliseconds 100
    }

    # --- 4d. UNINSTALL takes the terminal's vibe.cmd that the app has written, and never another one of that name ---
    if ($IsDisposableCiRunner) {
        $commands = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Microsoft\WindowsApps'
        [IO.Directory]::CreateDirectory($commands) | Out-Null
        $command = Join-Path $commands 'vibe.cmd'
        Assert-Hook (-not (Test-Path -LiteralPath $command)) 'Case 4d expects a runner without vibe.cmd'
        $ours = "@echo off`r`nrem AVIBE_DESKTOP_TRAMPOLINE_V1`r`nrem Avibe Desktop standalone launcher`r`nexit /b 0`r`n"
        $foreign = @{
            'another command' = "@echo off`r`nrem mine`r`nrem mine too`r`nexit /b 0`r`n"
            'a launcher of a take-over' = "@echo off`r`nrem AVIBE_DESKTOP_TRAMPOLINE_V1`r`nrem Managed by Avibe Desktop. Do not edit by hand.`r`n"
            'only the third line is the same' = "@echo off`r`nrem mine`r`nrem Avibe Desktop standalone launcher`r`n"
            'one line' = 'vibe'
        }
        try {
            foreach ($name in @('ours', 'ours, in an update') + @($foreign.Keys)) {
                $content = if ($name -like 'ours*') { $ours } else { $foreign[$name] }
                $unArguments = if ($name -eq 'ours, in an update') { @('/S', '/UPDATE') } else { @('/S') }
                [IO.File]::WriteAllText($command, $content)
                $case4dDir = Join-Path $hookRoot 'case4d-uninstall'
                $exit4d = Invoke-Nsis $fixedInstaller $case4dDir
                Assert-Hook ($exit4d -eq 0) "Case 4d install exited $exit4d"
                Assert-Hook ([IO.File]::ReadAllText($command) -ceq $content) "Case 4d installing changed vibe.cmd ($name)"
                $un4d = Microsoft.PowerShell.Management\Start-Process -FilePath (Join-Path $case4dDir 'uninstall.exe') -ArgumentList $unArguments -Wait -PassThru
                $hookProcs.Add($un4d)
                $deadline4d = [DateTime]::UtcNow.AddSeconds(15)
                while ((Test-Path -LiteralPath $case4dDir) -or ($name -eq 'ours' -and (Test-Path -LiteralPath $command))) {
                    if ([DateTime]::UtcNow -gt $deadline4d) { throw "Case 4d uninstall left something behind ($name)" }
                    Start-Sleep -Milliseconds 100
                }
                if ($name -ne 'ours') {
                    Start-Sleep -Milliseconds 500
                    Assert-Hook ((Test-Path -LiteralPath $command) -and [IO.File]::ReadAllText($command) -ceq $content) "Case 4d uninstall touched a vibe.cmd that has to stay ($name)"
                }
            }
        } finally {
            Remove-Item -LiteralPath $command -Force -ErrorAction SilentlyContinue
        }
    }

    # --- 5. ROLLBACK with cua-driver.exe running for 3s + leftover renamed/stale files ---
    if ($IsDisposableCiRunner) {
        $rbParent = Join-Path $hookRoot 'case5-rollback'
        $rbDir = Join-Path $rbParent 'Avibe'
        $rbBak = Join-Path $rbParent '.avibe-rollback-previous'
        $rbStage = Join-Path $hookRoot 'case5-rb-stage'
        foreach ($d in @((Join-Path $rbDir 'computer-use'), (Join-Path $rbBak 'computer-use'), $rbStage)) {
            [IO.Directory]::CreateDirectory($d) | Out-Null
        }
        Copy-Item -LiteralPath $shellV2 -Destination (Join-Path $rbDir 'avibe-desktop.exe')
        Copy-Item -LiteralPath $driverV2 -Destination (Join-Path $rbDir 'computer-use\cua-driver.exe')
        Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $rbDir 'computer-use\cua-driver.old.0.exe')
        [IO.File]::WriteAllText((Join-Path $rbDir 'computer-use\cua-driver.stale'), "blocked`r`n")
        Copy-Item -LiteralPath $Old -Destination (Join-Path $rbBak 'avibe-desktop.exe')
        Copy-Item -LiteralPath $driverV1 -Destination (Join-Path $rbBak 'computer-use\cua-driver.exe')
        $rtDir = Join-Path $rbBak 'runtime'
        [IO.Directory]::CreateDirectory($rtDir) | Out-Null
        $rtZip = Join-Path $rtDir 'runtime.zip'
        [IO.File]::WriteAllText($rtZip, 'rollback-runtime-v1')
        $rtHash = (Get-FileHash -LiteralPath $rtZip -Algorithm SHA256).Hash.ToLowerInvariant()
        @{ schema_version = 2; runtime_version = '3.1.1'; archive = 'runtime.zip'; archive_sha256 = $rtHash } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $rtDir 'runtime-manifest.json') -Encoding UTF8

        $rbDriverProc = Start-RunningDriver (Join-Path $rbDir 'computer-use\cua-driver.exe') 3000 (Join-Path $hookRoot 'case5-started')
        Invoke-AvibeRollback ([pscustomobject]@{
            directory = $rbDir
            staging = $rbStage
            executable = (Join-Path $rbDir 'avibe-desktop.exe')
            backup = $rbBak
            version = '3.1.1'
            expectedRuntimeId = $rtHash
            pid = 2147483647
        })
        $null = $rbDriverProc.WaitForExit(10000)
        Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $rbDir 'avibe-desktop.exe') -Algorithm SHA256).Hash -eq $hashOldShell) 'Case 5 rollback did not restore old shell'
        Assert-Hook ((Get-FileHash -LiteralPath (Join-Path $rbDir 'computer-use\cua-driver.exe') -Algorithm SHA256).Hash -eq $hashDriverV1) 'Case 5 rollback did not restore old driver'
        Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $rbDir 'computer-use\cua-driver.stale'))) 'Case 5 rollback kept stale marker'
        Assert-Hook (-not (Test-Path -LiteralPath (Join-Path $rbDir 'computer-use\cua-driver.old.0.exe'))) 'Case 5 rollback kept old renamed driver'
        $deadline5 = [DateTime]::UtcNow.AddSeconds(10)
        while (-not (Test-Path -LiteralPath (Join-Path $rbDir 'ran-old'))) {
            if ([DateTime]::UtcNow -gt $deadline5) { throw 'Case 5 rollback did not relaunch old app' }
            Start-Sleep -Milliseconds 100
        }
    }

    Write-Output "Windows driver NSIS hook & rollback proof passed (red control + 3s running + Unicode/quote/8.3 + missing + >15s held + cancel restore + running-driver rollback)."
} finally {
    foreach ($p in $hookProcs) {
        try {
            if (-not $p.HasExited -and -not $p.WaitForExit(10000)) {
                Stop-Process -InputObject $p -Force -ErrorAction SilentlyContinue
            }
        } catch { } finally {
            $p.Dispose()
        }
    }
}
