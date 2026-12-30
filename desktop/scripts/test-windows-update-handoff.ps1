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

function Invoke-AvibeDrainReceipt($handoff, $operation, [int]$TimeoutMs = 5000) {
    $script:events.Add($operation)
    if ($operation -eq 'abort') { return 0 }
    Assert-Worker (-not $script:events.Contains('abort')) 'renewed a released receipt'
    if ($script:mode -eq 'refused-before') { return 3 }
    if ($script:mode -eq 'unsupported-2') { return 2 }
    if ($script:mode -eq 'unsupported-4') { return 4 }
    if ($script:mode -eq 'first-timeout') {
        $handoff.Clock.ElapsedMilliseconds += $TimeoutMs
        return 5
    }
    if ($script:mode -in @('lost-install', 'lost-install-failure') -and $null -ne $script:installProcess) { return 3 }
    if ($script:mode -in @('timeout-retry', 'timeout-exhausted') -and $null -ne $script:installProcess) {
        if (-not $script:timedOut) {
            $script:timedOut = $true
            $handoff.Clock.ElapsedMilliseconds += $TimeoutMs
            $script:events.Add('ambiguous')
            return 5
        }
        if (-not $script:retried) {
            $script:retried = $true
            Assert-Worker ($TimeoutMs -lt 5000 -and $TimeoutMs -gt 0) 'retry ignored remaining lease'
            Assert-Worker (($handoff.Clock.ElapsedMilliseconds + $TimeoutMs) -lt $handoff.LeaseUntil) 'retry exceeded confirmed lease'
            $script:events.Add('retry')
            if ($script:mode -eq 'timeout-exhausted') {
                $handoff.Clock.ElapsedMilliseconds += $TimeoutMs
                return 5
            }
        }
    }
    if ($script:mode -in @('transfer-before-ack', 'finished') -and $handoff.SuccessorStarted) { return 3 }
    return 0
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
        $script:installWait.Pending.IsCompleted = $true
        $script:events.Add('installer-exit')
        return $script:installProcess
    }
    if ($ArgumentList -and $ArgumentList[0] -eq '--update-handoff') {
        Assert-Worker ($FilePath -ceq $script:ticket.target_executable) 'wrong successor executable'
        $expectedSelector = '"' + [IO.Path]::GetFileName($script:handoffDir) + '"'
        Assert-Worker ($ArgumentList[1] -ceq $expectedSelector) 'successor did not receive directory selector'
        Assert-Worker ($ArgumentList[1] -cne '"install-token"') 'private lease token exposed to successor argv'
        Assert-Worker ($script:installWait.Pending.IsCompleted) 'successor launched while installer descendants active'
        Assert-Worker $PassThru.IsPresent 'successor handle not retained'
        $publishedTicket = [IO.File]::ReadAllText((Join-Path $script:handoffDir 'ticket.json')) | ConvertFrom-Json
        if ($script:state.Disabled) {
            Assert-Worker ($publishedTicket.lease_confirmed -ceq $false) 'lost lease still claimed at launch'
            Assert-Worker ($publishedTicket.instance -ceq 'exact-controller' -and
                $publishedTicket.runtime_id -ceq 'old-runtime') 'fallback lost generation pin'
        }
        if ($script:mode -eq 'launch-failure') { throw 'fixture launch failure' }
        $script:events.Add('successor')
        $script:state.NextRenew = 0
        $script:launchedAt = $script:state.Clock.ElapsedMilliseconds
        $script:successor = [pscustomobject]@{ HasExited = ($script:mode -in @('successor-exited', 'marker-and-exit')) }
        if ($script:mode -eq 'marker-and-exit') {
            [IO.File]::WriteAllText((Join-Path $script:handoffDir 'ack'), '')
            $script:events.Add('ack')
        }
        return $script:successor
    } else {
        Assert-Worker ($script:installWait.Pending.IsCompleted) 'ordinary launch preceded installer descendants'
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
                $json = if ($script:mode -eq 'invalid-json') { '{invalid' } else { $script:ticket | ConvertTo-Json }
                [IO.File]::WriteAllText((Join-Path $script:handoffDir 'ticket.json'), $json)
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
        if ($script:installerTicks -ge 4) {
            $script:installWait.Pending.IsCompleted = $true
            if ($script:mode -in @('installer-failure', 'lost-install-failure')) { $script:installProcess.ExitCode = 1 }
            $script:events.Add('installer-exit')
        }
    } elseif ($script:state.SuccessorStarted -and $script:mode -notin @('ack-missing', 'successor-exited', 'marker-and-exit')) {
        $script:ackTicks++
        if ($script:ackTicks -ge 2) {
            $marker = if ($script:mode -eq 'finished') { 'finished' } else { 'ack' }
            [IO.File]::WriteAllText((Join-Path $script:handoffDir $marker), '')
            $script:events.Add($marker)
        }
    }
}

foreach ($mode in @('success', 'unsupported', 'transfer-before-ack', 'finished', 'installer-failure',
                    'lost-install', 'lost-install-failure', 'deadline-install', 'ack-missing',
                    'stale-ack', 'stale-finished', 'wrong-target', 'invalid-json', 'refused-before',
                    'unsupported-2', 'unsupported-4', 'first-timeout', 'timeout-retry', 'timeout-exhausted',
                    'successor-exited', 'marker-and-exit', 'launch-failure', 'identity-only', 'invalid-lease-flag', 'wrong-selector')) {
    $script:mode = $mode
    $case = Join-Path $Root "handoff-$mode"
    $directory = Join-Path $case 'installation space 中文'
    $staging = Join-Path $case 'staging'
    $script:handoffDir = Join-Path $case "private-handoff-$mode"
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
        lease_confirmed = ($mode -ne 'identity-only')
        selector = [IO.Path]::GetFileName($script:handoffDir)
    }
    if ($mode -eq 'wrong-target') { $script:ticket.target_executable = $Next }
    if ($mode -eq 'invalid-lease-flag') { $script:ticket.lease_confirmed = 'false' }
    if ($mode -eq 'wrong-selector') { $script:ticket.selector = 'different-install' }
    $script:events = [Collections.Generic.List[string]]::new()
    $script:shell = [pscustomobject]@{ HasExited = $false }
    $script:installProcess = $null
    $script:installWait = $null
    $script:published = $false
    $script:installerTicks = 0
    $script:ackTicks = 0
    $script:timedOut = $false
    $script:retried = $false
    $script:successor = $null
    $script:launchedAt = 0
    $failed = $false
    try { Invoke-AvibeReplacement $script:requestData } catch { $failed = $true }
    $expectedFailure = $mode -in @('installer-failure', 'lost-install-failure', 'launch-failure')
    Assert-Worker ($failed -eq $expectedFailure) "unexpected result for $mode"
    Assert-Worker ($script:events.IndexOf('shell-exit') -lt $script:events.IndexOf('install')) 'shell ordering'
    if ($mode -in @('unsupported', 'invalid-json', 'invalid-lease-flag')) {
        Assert-Worker (-not $script:events.Contains('renew') -and -not $script:events.Contains('abort')) 'unsupported claimed receipt'
        Assert-Worker ($script:events.Contains('plain-launch')) 'unsupported changed launch behavior'
    } elseif ($mode -eq 'identity-only') {
        Assert-Worker (-not $script:events.Contains('renew') -and -not $script:events.Contains('abort')) 'identity-only ticket used lease IPC'
        Assert-Worker ($script:events.Contains('successor') -and -not $script:events.Contains('plain-launch')) 'identity-only pin not delivered'
        Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'identity-only launch waited for fence'
        Assert-Worker ([IO.File]::Exists((Join-Path $script:handoffDir 'ticket.json'))) 'identity-only ticket removed before child read'
    } elseif ($mode -in @('success', 'transfer-before-ack', 'finished', 'timeout-retry', 'marker-and-exit')) {
        $marker = if ($mode -eq 'finished') { 'finished' } else { 'ack' }
        Assert-Worker ($script:events.Contains($marker)) 'missing completion marker'
        Assert-Worker (-not [IO.Directory]::Exists($script:handoffDir)) 'completed ticket directory retained'
        if ($mode -eq 'finished') {
            Assert-Worker ($script:state.Finished -and -not $script:state.Acknowledged) 'Ready was reported as drained'
            Assert-Worker (@($script:events | Where-Object { $_ -eq 'abort' }).Count -eq 1 -and
                $script:events.IndexOf('abort') -gt $script:events.IndexOf('finished')) 'Ready without ACK did not release worker holder'
        } else {
            Assert-Worker (-not $script:events.Contains('abort')) 'acknowledged ownership was aborted'
        }
        Assert-Worker (@($script:events | Where-Object { $_ -eq 'renew' }).Count -ge 2) 'no renewal during installer'
        Assert-Worker ($script:events.IndexOf('renew') -lt $script:events.IndexOf('install')) 'ticket not renewed before NSIS'
        $duringInstall = $script:events[($script:events.IndexOf('install') + 1)..($script:events.IndexOf('installer-exit') - 1)]
        Assert-Worker ($duringInstall -contains 'renew') 'installer wait did not renew'
    } elseif ($mode -in @('installer-failure', 'lost-install-failure')) {
        Assert-Worker ($script:events.IndexOf('abort') -ge 0 -and
            $script:events.IndexOf('abort') -lt $script:events.IndexOf('plain-launch')) 'relaunch preceded abort'
        Assert-Worker ((Get-FileHash $script:requestData.executable).Hash -eq (Get-FileHash $Old).Hash) 'old bytes not restored'
    } else {
        Assert-Worker ($script:events.Contains('abort')) 'failure did not release worker holder'
        if ($mode -in @('ack-missing', 'successor-exited', 'launch-failure')) {
            Assert-Worker (-not $script:events.Contains('plain-launch')) 'relaunched after successor attempt'
        } elseif ($mode -in @('stale-ack', 'stale-finished', 'wrong-target', 'wrong-selector')) {
            Assert-Worker ($script:events.Contains('plain-launch')) 'unconfirmed handoff blocked valid update'
            Assert-Worker ($script:events.IndexOf('abort') -lt $script:events.IndexOf('plain-launch')) 'ordinary launch preceded release'
            Assert-Worker (-not $script:events.Contains('successor')) 'invalid ticket passed to successor'
        } else {
            Assert-Worker ($script:events.Contains('successor') -and -not $script:events.Contains('plain-launch')) 'valid generation pin lost with lease'
            Assert-Worker ($script:events.IndexOf('abort') -lt $script:events.IndexOf('successor')) 'selector launch preceded release'
            Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'released lease still delayed worker exit'
            Assert-Worker ([IO.File]::Exists((Join-Path $script:handoffDir 'ticket.json'))) 'pin removed before child read'
        }
        Assert-Worker (Test-AvibeRealDirectory (Join-Path $staging 'previous')) 'backup lost'
    }
    if ($mode -notin @('installer-failure', 'lost-install-failure')) {
        Assert-Worker ((Get-FileHash $script:requestData.executable).Hash -eq (Get-FileHash $Next).Hash) 'valid installation restored'
    }
    if ($mode -eq 'ack-missing') {
        Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -le 16000) 'ACK wait used installer deadline'
    }
    if ($mode -eq 'successor-exited') {
        Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'exited successor retained worker fence'
    }
    if ($mode -in @('timeout-retry', 'timeout-exhausted')) {
        Assert-Worker $script:retried 'ambiguity was not retried within confirmed lease'
    }
    if ($mode -in @('refused-before', 'unsupported-2', 'unsupported-4', 'first-timeout')) {
        Assert-Worker (@($script:events | Where-Object { $_ -eq 'renew' }).Count -eq 1) 'retried without a confirmed lease'
    }
    if ($script:state.Disabled) {
        $log = Join-Path $script:handoffDir 'worker.log'
        Assert-Worker ([IO.File]::ReadAllText($log).Contains('drain not confirmed')) 'fallback did not log unconfirmed'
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
Assert-Worker ((& $invokeReceipt $receipt 'renew') -eq 0) 'native receipt renewal failed'
Assert-Worker ((& $invokeReceipt $receipt 'abort') -eq 2) 'nonzero helper exit lost'
$script:ticket.worker_holder = 'slow'
$receipt.Clock.Restart()
Assert-Worker ((& $invokeReceipt $receipt 'renew') -eq 5) 'hung helper not classified as ambiguous'
Assert-Worker ($receipt.Clock.ElapsedMilliseconds -lt 10000) 'helper timeout unbounded'
Write-Output 'Windows handoff worker sequencing passed'
