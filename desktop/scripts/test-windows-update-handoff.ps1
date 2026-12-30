# Invoked by the native acceptance suite with its real PE version fixtures.
# Sequencing uses scoped fakes, followed by isolated native child fixtures.
# No service is contacted.
param([string]$Root, [string]$Old, [string]$Next, [string]$Installer)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../src-tauri/src/update_windows.ps1"
$newHandoff = ${function:New-AvibeUpdateHandoff}
$startInstaller = ${function:Start-AvibeUpdateInstaller}
$invokeReceipt = ${function:Invoke-AvibeDrainReceipt}

function Assert-Worker([bool]$condition, [string]$message) {
    if (-not $condition) { throw "Handoff worker: $message" }
}

function New-AvibeUpdateHandoff($requestData) {
    $state = & $newHandoff $requestData
    $state.Clock = @{ ElapsedMilliseconds = 0 }
    $script:state = $state
    return $state
}

function Get-Process { param($Id, $ErrorAction) return $script:shell }

function Invoke-AvibeDrainReceipt($handoff, $operation) {
    $script:events.Add($operation)
    if ($operation -eq 'abort') { return $true }
    if ($script:mode -eq 'lost-install' -and $null -ne $script:installProcess) { return $false }
    if ($script:mode -in @('transfer-before-ack', 'finished') -and $handoff.SuccessorStarted) { return $false }
    return $true
}

function Start-AvibeUpdateInstaller($requestData) {
    Assert-Worker $script:shell.HasExited 'NSIS started before old shell exit'
    $script:events.Add('install')
    $script:installProcess = [pscustomobject]@{ HasExited = $false; ExitCode = 0 }
    $pipeline = [pscustomobject]@{ HadErrors = $false }
    $pipeline | Add-Member ScriptMethod EndInvoke {
        param($pending)
        if (-not $pending.IsCompleted) { throw 'Blocking wait before installer descendants completed' }
        return [pscustomobject]@{ ExitCode = $script:installProcess.ExitCode }
    }
    $pipeline | Add-Member ScriptMethod Dispose { }
    $script:installWait = @{
        Pipeline = $pipeline; Pending = [pscustomobject]@{ IsCompleted = $false }
        SafeToRestore = $false; ExitCode = $null
    }
    [IO.File]::Copy($Next, $script:requestData.executable, $true)
    if ($script:mode -eq 'deadline-install') { $script:state.Clock.ElapsedMilliseconds = 899900 }
    return $script:installWait
}

function Start-Process {
    param($FilePath, $ArgumentList, [switch]$PassThru, [switch]$Wait)
    if ($FilePath -eq $Installer) {
        Assert-Worker ($PassThru.IsPresent -and $Wait.IsPresent) 'legacy synchronous installer changed'
        Assert-Worker ($ArgumentList[-1] -eq "/D=$($script:requestData.directory)") '/D must remain last'
        $null = Start-AvibeUpdateInstaller $script:requestData
        $script:installProcess.HasExited = $true
        return $script:installProcess
    }
    if ($ArgumentList -and $ArgumentList[0] -eq '--update-handoff') {
        Assert-Worker ($FilePath -ceq $script:ticket.target_executable) 'wrong successor executable'
        Assert-Worker ($ArgumentList[1] -ceq '"install-token"') 'wrong successor token'
        Assert-Worker ($script:installWait.Pending.IsCompleted) 'successor launched while installer descendants active'
        $script:events.Add('successor')
        $script:state.NextRenew = 0
        if ($script:mode -eq 'ack-missing') { $script:state.Clock.ElapsedMilliseconds = 899900 }
    } else {
        $script:events.Add('plain-launch')
    }
}

function Start-Sleep {
    param($Milliseconds)
    # Accelerated monotonic clock; loop semantics still execute the real worker.
    $script:state.Clock.ElapsedMilliseconds += 1000
    if (-not $script:shell.HasExited) {
        if (-not $script:published) {
            if ($script:mode -ne 'unsupported') {
                [IO.File]::WriteAllText((Join-Path $script:handoffDir 'ticket.json'), ($script:ticket | ConvertTo-Json))
                if ($script:mode -in @('stale-ack', 'stale-finished')) {
                    $marker = if ($script:mode -eq 'stale-ack') { 'ack' } else { 'finished' }
                    [IO.File]::WriteAllText((Join-Path $script:handoffDir $marker), '')
                }
            }
            $script:published = $true
        } else {
            $script:shell.HasExited = $true
            $script:events.Add('shell-exit')
        }
    } elseif ($null -ne $script:installWait -and -not $script:installWait.Pending.IsCompleted) {
        $script:installerTicks++
        # Parent completion is deliberately earlier than descendant completion.
        $script:installProcess.HasExited = $true
        if ($script:installerTicks -ge 4 -and $script:mode -notin @('lost-install', 'deadline-install')) {
            $script:installWait.Pending.IsCompleted = $true
            if ($script:mode -eq 'installer-failure') { $script:installProcess.ExitCode = 1 }
            $script:events.Add('installer-exit')
        }
    } elseif ($script:state.SuccessorStarted -and $script:mode -ne 'ack-missing') {
        $script:ackTicks++
        if ($script:ackTicks -ge 2) {
            $marker = if ($script:mode -eq 'finished') { 'finished' } else { 'ack' }
            [IO.File]::WriteAllText((Join-Path $script:handoffDir $marker), '')
            $script:events.Add($marker)
        }
    }
}

foreach ($mode in @('success', 'unsupported', 'transfer-before-ack', 'finished', 'installer-failure',
                    'lost-install', 'deadline-install', 'ack-missing', 'stale-ack', 'stale-finished', 'wrong-target')) {
    $script:mode = $mode
    $case = Join-Path $Root "handoff-$mode"
    $directory = Join-Path $case 'installation space 中文'
    $staging = Join-Path $case 'staging'
    $script:handoffDir = Join-Path $case 'private-handoff'
    foreach ($path in @($directory, $staging, $script:handoffDir)) {
        [IO.Directory]::CreateDirectory($path) | Out-Null
    }
    $script:requestData = [pscustomobject]@{
        directory = $directory; staging = $staging; executable = (Join-Path $directory 'app.exe')
        installer = $Installer; version = '3.1.2'; pid = 2147483647; handoff = $script:handoffDir
    }
    [IO.File]::Copy($Old, $script:requestData.executable)
    $script:ticket = [pscustomobject]@{
        token = 'install-token'; instance = 'exact-controller'; runtime_id = 'old-runtime'
        home = $case; python = $Old; runtime_root = $case
        worker_holder = 'worker-holder'; successor_holder = 'successor-holder'
        target_version = '3.1.2'; target_executable = $script:requestData.executable
    }
    if ($mode -eq 'wrong-target') { $script:ticket.target_executable = $Next }
    $script:events = [Collections.Generic.List[string]]::new()
    $script:shell = [pscustomobject]@{ HasExited = $false }
    $script:installProcess = $null
    $script:installWait = $null
    $script:published = $false
    $script:installerTicks = 0
    $script:ackTicks = 0
    $failed = $false
    try { Invoke-AvibeReplacement $script:requestData } catch { $failed = $true }
    $expectedFailure = $mode -notin @('success', 'unsupported', 'transfer-before-ack', 'finished')
    Assert-Worker ($failed -eq $expectedFailure) "unexpected result for $mode"
    if ($mode -in @('stale-ack', 'stale-finished', 'wrong-target')) {
        Assert-Worker (-not $script:events.Contains('install')) "$mode started installer"
        continue
    }
    Assert-Worker ($script:events.IndexOf('shell-exit') -lt $script:events.IndexOf('install')) 'shell ordering'
    if ($mode -eq 'unsupported') {
        Assert-Worker (-not $script:events.Contains('renew') -and -not $script:events.Contains('abort')) 'unsupported claimed receipt'
        Assert-Worker ($script:events.Contains('plain-launch')) 'unsupported changed launch behavior'
    } elseif (-not $expectedFailure) {
        $marker = if ($mode -eq 'finished') { 'finished' } else { 'ack' }
        Assert-Worker ($script:events.Contains($marker) -and -not $script:events.Contains('abort')) 'completed ownership was aborted'
        Assert-Worker (-not [IO.Directory]::Exists($script:handoffDir)) 'completed ticket directory retained'
        if ($mode -eq 'finished') {
            Assert-Worker ($script:state.Finished -and -not $script:state.Acknowledged) 'Ready was reported as drained'
        }
        Assert-Worker (@($script:events | Where-Object { $_ -eq 'renew' }).Count -ge 2) 'no renewal during installer'
        Assert-Worker ($script:events.IndexOf('renew') -lt $script:events.IndexOf('install')) 'ticket not renewed before NSIS'
        $duringInstall = $script:events[($script:events.IndexOf('install') + 1)..($script:events.IndexOf('installer-exit') - 1)]
        Assert-Worker ($duringInstall -contains 'renew') 'installer wait did not renew'
    } elseif ($mode -eq 'installer-failure') {
        Assert-Worker ($script:events.IndexOf('abort') -ge 0 -and
            $script:events.IndexOf('abort') -lt $script:events.IndexOf('plain-launch')) 'relaunch preceded abort'
        Assert-Worker ((Get-FileHash $script:requestData.executable).Hash -eq (Get-FileHash $Old).Hash) 'old bytes not restored'
    } else {
        Assert-Worker ($script:events.Contains('abort')) 'failure did not release worker holder'
        Assert-Worker (-not $script:events.Contains('plain-launch')) 'unsafe restore/relaunch'
        Assert-Worker ((Get-FileHash $script:requestData.executable).Hash -eq (Get-FileHash $Next).Hash) 'live installation overwritten'
        Assert-Worker (Test-AvibeRealDirectory (Join-Path $staging 'previous')) 'backup lost'
    }
}

# Check the actual subprocess construction, with an inherited variable that
# must not reach the private Python. Nothing here launches that executable.
$saved = $env:AVIBE_WORKER_TEST_UNTRUSTED
try {
    $env:AVIBE_WORKER_TEST_UNTRUSTED = 'must-not-inherit'
    $info = New-AvibeDrainStartInfo $script:ticket 'renew'
    Assert-Worker (-not $info.UseShellExecute) 'receipt uses shell execution'
    Assert-Worker (-not $info.EnvironmentVariables.ContainsKey('AVIBE_WORKER_TEST_UNTRUSTED')) 'ambient environment leaked'
    Assert-Worker ($info.FileName -ceq $Old) 'wrong Python launcher'
    Assert-Worker ($info.Arguments -ceq '"-I" "-B" "-m" "vibe" "__desktop-update-drain" "renew" "install-token" "old-runtime" "worker-holder" "exact-controller"') 'receipt argv mismatch'
    foreach ($pair in @(
        @('AVIBE_HOME', $script:ticket.home), @('AVIBE_DESKTOP_MANAGED_RUNTIME', '1'),
        @('AVIBE_DESKTOP_RUNTIME_ID', 'old-runtime'), @('AVIBE_DESKTOP_RUNTIME_ROOT', $script:ticket.runtime_root),
        @('AVIBE_DESKTOP_SHELL', '1')
    )) {
        Assert-Worker ($info.EnvironmentVariables[$pair[0]] -ceq $pair[1]) "wrong environment: $($pair[0])"
    }
} finally {
    $env:AVIBE_WORKER_TEST_UNTRUSTED = $saved
}

# Exercise the real asynchronous -Wait with a parent that exits while its
# descendant still has work. The fake process scenarios above also cover this
# boundary at timeout, where restoration must remain forbidden.
$treeFixture = Join-Path $Root 'handoff-process-tree.exe'
Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
public class HandoffProcessTree {
    public static int Main(string[] args) {
        var exe = Assembly.GetExecutingAssembly().Location;
        if (args.Length == 1 && args[0] == "--child") {
            System.Threading.Thread.Sleep(700);
            File.WriteAllText(Path.Combine(Path.GetDirectoryName(exe), "handoff-child-finished"), "done");
        } else {
            Process.Start(new ProcessStartInfo(exe, "--child") { UseShellExecute = false });
        }
        return 0;
    }
}
'@ -OutputAssembly $treeFixture -OutputType ConsoleApplication
& {
    function Start-Sleep { param($Milliseconds) Microsoft.PowerShell.Utility\Start-Sleep -Milliseconds $Milliseconds }
    $requestData = [pscustomobject]@{ installer = $treeFixture; directory = $Root }
    $wait = & $startInstaller $requestData
    Wait-AvibeUpdateInstaller $wait $null $requestData
    Assert-Worker ($wait.SafeToRestore -and $wait.ExitCode -eq 0) 'native installer wait failed'
    Assert-Worker ([IO.File]::Exists((Join-Path $Root 'handoff-child-finished'))) 'native wait missed descendant'
}

# A real subprocess stands in for private Python, validating argv/environment
# and exercising the helper timeout without any IPC or service access.
$receiptFixture = Join-Path $Root 'handoff-receipt.exe'
Add-Type -TypeDefinition @'
using System;
public class HandoffReceipt {
    public static int Main(string[] args) {
        if (args.Length != 10 || args[0] != "-I" || args[1] != "-B" ||
            args[2] != "-m" || args[3] != "vibe" || args[4] != "__desktop-update-drain" ||
            args[6] != "install-token" || args[7] != "old-runtime" || args[9] != "exact-controller") return 10;
        if (Environment.GetEnvironmentVariable("AVIBE_DESKTOP_SHELL") != "1" ||
            Environment.GetEnvironmentVariable("AVIBE_DESKTOP_MANAGED_RUNTIME") != "1" ||
            Environment.GetEnvironmentVariable("AVIBE_DESKTOP_RUNTIME_ID") != "old-runtime") return 11;
        if (args[8] == "slow") System.Threading.Thread.Sleep(60000);
        return args[5] == "renew" ? 0 : 2;
    }
}
'@ -OutputAssembly $receiptFixture -OutputType ConsoleApplication
$script:ticket.python = $receiptFixture
$receipt = @{ Ticket = $script:ticket; Clock = [Diagnostics.Stopwatch]::StartNew() }
Assert-Worker (& $invokeReceipt $receipt 'renew') 'native receipt renewal failed'
Assert-Worker (-not (& $invokeReceipt $receipt 'abort')) 'nonzero helper accepted'
$script:ticket.worker_holder = 'slow'
$receipt.Clock.Restart()
Assert-Worker (-not (& $invokeReceipt $receipt 'renew')) 'hung helper accepted'
Assert-Worker ($receipt.Clock.ElapsedMilliseconds -lt 10000) 'helper timeout unbounded'
Write-Output 'Windows handoff worker sequencing passed'
