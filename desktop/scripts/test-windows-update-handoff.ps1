# Invoked by the native acceptance suite with its real PE version fixtures.
# Sequencing uses scoped fakes, followed by isolated native child fixtures.
# No service is contacted.
param([string]$Root, [string]$Old, [string]$Next, [string]$Installer)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../src-tauri/src/update_windows.ps1"
$newHandoff = ${function:New-AvibeUpdateHandoff}
$startInstaller = ${function:Start-AvibeUpdateInstaller}
$invokeReceipt = ${function:Invoke-AvibeDrainReceipt}
$readUpdateText = ${function:Read-AvibeUpdateText}

function Assert-Worker([bool]$condition, [string]$message) {
    if (-not $condition) { throw "Handoff worker: $message" }
}

function New-AvibeUpdateHandoff($requestData) {
    $state = & $newHandoff $requestData
    if ($null -eq $state) {
        $script:state = @{ Clock = @{ ElapsedMilliseconds = 0 }; Disabled = $false }
        return $null
    }
    $state.Clock = @{ ElapsedMilliseconds = 0 }
    $script:state = $state
    return $state
}

function Get-AvibeUpdateAppData {
    $script:appDataReads++
    return $script:appData
}

function Read-AvibeUpdateText($Path, $MaxBytes) {
    if ([IO.Path]::GetFileName($Path) -eq 'ticket.json') { $script:ticketReads++ }
    if ([IO.Path]::GetFileName($Path) -eq 'current-runtime.json') { $script:pointerReads++ }
    return (& $readUpdateText $Path $MaxBytes)
}

function Get-Process { param($Id, $ErrorAction) return $script:shell }

function Wait-Process {
    param($Id, $ErrorAction)
    $script:shell.HasExited = $true
    $script:events.Add('shell-exit')
}

function Invoke-AvibeDrainReceipt($handoff, $operation, [int]$TimeoutMs = 5000) {
    $script:events.Add($operation)
    $script:dispatchOpen = $operation -eq 'abort'
    if ($operation -eq 'abort') { return 0 }
    Assert-Worker (-not $script:events.Contains('abort')) 'renewed a released receipt'
    if ($script:mode -eq 'refused-before') { return 3 }
    if ($script:mode -eq 'unsupported-2') { return 2 }
    if ($script:mode -eq 'unsupported-4') { return 4 }
    if ($script:mode -eq 'first-timeout') {
        $handoff.Clock.ElapsedMilliseconds += $TimeoutMs
        return 5
    }
    if ($script:mode -in @('lost-install', 'lost-install-failure', 'pointer-moves') -and $null -ne $script:installProcess) { return 3 }
    if ($script:mode -eq 'transient-lock' -and $null -eq $script:installProcess) {
        Assert-Worker ($handoff.Clock.ElapsedMilliseconds -lt 10000) 'ticket lock exhausted the initial lease'
    }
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
    if ($script:mode -in @('late-drain', 'late-drain-install-failure')) {
        Assert-Worker $script:dispatchOpen 'dispatch blocked when NSIS started'
        $script:events.Add('dispatch-during-nsis')
    }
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
    if ($script:mode -eq 'pointer-moves') {
        $script:pointer.runtime_id = 'b' * 64
        [IO.File]::WriteAllText($script:pointerPath, ($script:pointer | ConvertTo-Json))
    }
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
        if ($script:ticket.prepare_at_cut -eq $true) {
            Assert-Worker ($publishedTicket.prepare_at_cut -eq $true -and $publishedTicket.lease_confirmed -eq $false) 'late cut intent lost'
            Assert-Worker ($publishedTicket.owner_pid -eq 12345 -and
                $publishedTicket.owner_start_token -ceq 'fixture-process-start-token') 'late cut lost original owner'
        }
        if ($script:state.Disabled) {
            Assert-Worker ($publishedTicket.lease_confirmed -ceq $false) 'lost lease still claimed at launch'
            Assert-Worker ($publishedTicket.instance -ceq 'exact-controller' -and
                $publishedTicket.runtime_id -ceq $script:runtimeId) 'fallback lost generation pin'
            Assert-Worker ($publishedTicket.runtime_root -ceq $script:ticket.runtime_root -and
                $publishedTicket.python -ceq $script:ticket.python) 'fallback rewrote exact pointer paths'
            Assert-Worker ($publishedTicket.owner_pid -eq 12345 -and
                $publishedTicket.owner_start_token -ceq 'fixture-process-start-token') 'fallback lost owner process pin'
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
                if ($script:mode -in @('transient-lock', 'lock-after-exit', 'persistent-lock')) {
                    $script:ticketLock = [IO.File]::Open((Join-Path $script:handoffDir 'ticket.json'),
                        [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
                }
                if ($script:mode -in @('stale-ack', 'stale-finished')) {
                    $marker = if ($script:mode -eq 'stale-ack') { 'ack' } else { 'finished' }
                    [IO.File]::WriteAllText((Join-Path $script:handoffDir $marker), '')
                }
            }
            $script:published = $true
        } elseif ($script:mode -ne 'transient-lock' -or $script:state.Clock.ElapsedMilliseconds -ge 6000) {
            $script:shell.HasExited = $true
            $script:events.Add('shell-exit')
        }
        if ($script:mode -eq 'transient-lock' -and $script:state.Clock.ElapsedMilliseconds -ge 4000 -and
            $null -ne $script:ticketLock) {
            $script:ticketLock.Dispose()
            $script:ticketLock = $null
        }
    } elseif ($script:mode -eq 'lock-after-exit' -and $null -ne $script:ticketLock) {
        $script:ticketLock.Dispose()
        $script:ticketLock = $null
    } elseif ($null -ne $script:installWait -and -not $script:installWait.Pending.IsCompleted) {
        $script:installerTicks++
        # Parent completion is deliberately earlier than descendant completion.
        $script:installProcess.HasExited = $true
        if ($script:mode -in @('late-drain', 'late-drain-install-failure')) {
            Assert-Worker $script:dispatchOpen 'dispatch blocked during Runtime preparation'
            $script:events.Add('dispatch-during-runtime-prepare')
        }
        if ($script:installerTicks -ge 4) {
            $script:installWait.Pending.IsCompleted = $true
            if ($script:mode -in @('installer-failure', 'lost-install-failure', 'late-drain-install-failure')) { $script:installProcess.ExitCode = 1 }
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

foreach ($mode in @('late-drain', 'late-drain-install-failure', 'success', 'unsupported', 'transfer-before-ack', 'finished', 'installer-failure',
                    'lost-install', 'lost-install-failure', 'deadline-install', 'ack-missing',
                    'stale-ack', 'stale-finished', 'wrong-target', 'invalid-json', 'refused-before',
                    'unsupported-2', 'unsupported-4', 'first-timeout', 'timeout-retry', 'timeout-exhausted',
                    'successor-exited', 'marker-and-exit', 'launch-failure', 'identity-only', 'invalid-lease-flag', 'wrong-selector',
                    'transient-lock', 'lock-after-exit', 'persistent-lock', 'peer-no-handoff',
                    'pointer-id', 'pointer-root', 'pointer-python', 'pointer-raw', 'pointer-schema', 'pointer-type',
                    'marker-missing', 'marker-directory', 'python-outside', 'runtime-junction', 'pointer-moves')) {
    $script:mode = $mode
    $case = Join-Path $Root "handoff-$mode"
    $directory = Join-Path $case 'installation space 中文'
    $staging = Join-Path $case 'staging'
    $script:appData = Join-Path $case 'app-local-data'
    $script:handoffDir = Join-Path (Join-Path $script:appData 'update-handoff') "private-handoff-$mode"
    $runtimeRoot = Join-Path $case 'runtime'
    $script:privatePython = Join-Path $runtimeRoot 'python.exe'
    $script:runtimeId = 'a' * 64
    foreach ($path in @($directory, $staging, $script:handoffDir, $runtimeRoot)) {
        [IO.Directory]::CreateDirectory($path) | Out-Null
    }
    [IO.File]::Copy($Old, $script:privatePython)
    $runtimeMarker = Join-Path $runtimeRoot '.avibe-runtime.json'
    [IO.File]::WriteAllText($runtimeMarker, '{}')
    $script:requestData = [pscustomobject]@{
        directory = $directory; staging = $staging; executable = (Join-Path $directory 'app.exe')
        installer = $Installer; version = '3.1.2'; pid = 2147483647; handoff = $script:handoffDir
    }
    [IO.File]::Copy($Old, $script:requestData.executable)
    $script:ticket = [pscustomobject]@{
        token = 'install-token'; instance = 'exact-controller'; runtime_id = $script:runtimeId
        home = $case; python = $script:privatePython; runtime_root = $runtimeRoot
        worker_holder = 'worker-holder'; successor_holder = 'successor-holder'
        target_version = '3.1.2'; target_executable = $script:requestData.executable
        lease_confirmed = ($mode -ne 'identity-only')
        selector = [IO.Path]::GetFileName($script:handoffDir)
        owner_pid = 12345; owner_start_token = 'fixture-process-start-token'
    }
    if ($mode -in @('late-drain', 'late-drain-install-failure')) {
        $script:ticket.lease_confirmed = $false
        $script:ticket | Add-Member NoteProperty prepare_at_cut $true
    }
    if ($mode -eq 'lost-install') {
        $script:ticket.runtime_root = '\\?\' + $script:ticket.runtime_root
        $script:ticket.python = '\\?\' + $script:ticket.python
    }
    if ($mode -eq 'wrong-target') { $script:ticket.target_executable = $Next }
    if ($mode -eq 'invalid-lease-flag') { $script:ticket.lease_confirmed = 'false' }
    if ($mode -eq 'wrong-selector') { $script:ticket.selector = 'different-install' }
    if ($mode -eq 'python-outside') { $script:ticket.python = $Next }
    if ($mode -eq 'runtime-junction') {
        $runtimeLink = Join-Path $case 'runtime-link'
        cmd /c mklink /J "$runtimeLink" "$runtimeRoot" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Fixture Runtime junction creation failed' }
        $script:ticket.runtime_root = $runtimeLink
        $script:ticket.python = Join-Path $runtimeLink 'python.exe'
    }
    $script:pointer = [pscustomobject]@{
        schema_version = 1; runtime_version = '3.1.1'; runtime_id = $script:runtimeId
        runtime_root = $script:ticket.runtime_root; python = $script:ticket.python
        node = (Join-Path $runtimeRoot 'node.exe'); npm_cli = (Join-Path $runtimeRoot 'npm-cli.js')
        backends_root = (Join-Path $script:appData 'backends'); updated_at = 'fixture'
    }
    if ($mode -eq 'pointer-id') { $script:pointer.runtime_id = 'b' * 64 }
    if ($mode -eq 'pointer-root') { $script:pointer.runtime_root = $case }
    if ($mode -eq 'pointer-python') { $script:pointer.python = $Next }
    if ($mode -eq 'pointer-raw') { $script:pointer.runtime_root = '\\?\' + $script:pointer.runtime_root }
    if ($mode -eq 'pointer-schema') { $script:pointer.schema_version = 2 }
    if ($mode -eq 'pointer-type') { $script:pointer.python = 12 }
    if ($mode -in @('marker-missing', 'marker-directory')) { [IO.File]::Delete($runtimeMarker) }
    if ($mode -eq 'marker-directory') { [IO.Directory]::CreateDirectory($runtimeMarker) | Out-Null }
    $script:pointerPath = Join-Path $script:appData 'current-runtime.json'
    [IO.File]::WriteAllText($script:pointerPath, ($script:pointer | ConvertTo-Json))
    if ($mode -eq 'pointer-id') {
        $decoy = ($script:pointer | ConvertTo-Json) | ConvertFrom-Json
        $decoy.runtime_id = $script:runtimeId
        [IO.File]::WriteAllText((Join-Path $case 'current-runtime.json'), ($decoy | ConvertTo-Json))
    }
    if ($mode -eq 'peer-no-handoff') { $script:requestData.PSObject.Properties.Remove('handoff') }
    $script:events = [Collections.Generic.List[string]]::new()
    $script:dispatchOpen = $true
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
    $script:ticketLock = $null
    $script:ticketReads = 0
    $script:pointerReads = 0
    $script:appDataReads = 0
    $failed = $false
    try { Invoke-AvibeReplacement $script:requestData } catch { $failed = $true } finally {
        if ($null -ne $script:ticketLock) { $script:ticketLock.Dispose() }
    }
    $expectedFailure = $mode -in @('installer-failure', 'lost-install-failure', 'late-drain-install-failure', 'launch-failure')
    Assert-Worker ($failed -eq $expectedFailure) "unexpected result for $mode"
    Assert-Worker ($script:events.IndexOf('shell-exit') -lt $script:events.IndexOf('install')) 'shell ordering'
    if ($mode -in @('late-drain', 'late-drain-install-failure')) {
        Assert-Worker ($script:events.Contains('dispatch-during-nsis') -and
            $script:events.Contains('dispatch-during-runtime-prepare')) 'did not exercise online install and preparation'
        Assert-Worker ($script:dispatchOpen -and -not $script:events.Contains('renew') -and
            -not $script:events.Contains('abort')) 'worker operated a lease before the verified cut'
        if ($expectedFailure) {
            Assert-Worker (-not $script:events.Contains('successor') -and $script:events.Contains('plain-launch')) 'failed install attempted late cut'
            Assert-Worker (-not [IO.Directory]::Exists($script:handoffDir)) 'failed install left a cut ticket'
            Assert-Worker ((Get-FileHash $script:requestData.executable).Hash -eq (Get-FileHash $Old).Hash) 'old bytes not restored'
        } else {
            Assert-Worker ($script:events.IndexOf('successor') -gt $script:events.IndexOf('installer-exit')) 'cut ticket consumed before installer finished'
            Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'late cut waited for a worker lease'
        }
    } elseif ($mode -in @('unsupported', 'invalid-json', 'invalid-lease-flag', 'stale-ack', 'stale-finished', 'wrong-target', 'wrong-selector',
                    'persistent-lock', 'peer-no-handoff', 'pointer-id', 'pointer-root', 'pointer-python', 'pointer-raw',
                    'pointer-schema', 'pointer-type', 'marker-missing', 'marker-directory', 'python-outside', 'runtime-junction')) {
        Assert-Worker (-not $script:events.Contains('renew') -and -not $script:events.Contains('abort')) 'unsupported claimed receipt'
        Assert-Worker ($script:events.Contains('plain-launch')) 'unsupported changed launch behavior'
    } elseif ($mode -eq 'identity-only') {
        Assert-Worker (-not $script:events.Contains('renew') -and -not $script:events.Contains('abort')) 'identity-only ticket used lease IPC'
        Assert-Worker ($script:events.Contains('successor') -and -not $script:events.Contains('plain-launch')) 'identity-only pin not delivered'
        Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'identity-only launch waited for fence'
        Assert-Worker ([IO.File]::Exists((Join-Path $script:handoffDir 'ticket.json'))) 'identity-only ticket removed before child read'
    } elseif ($mode -in @('success', 'transfer-before-ack', 'finished', 'timeout-retry', 'marker-and-exit',
                          'transient-lock', 'lock-after-exit')) {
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
        } else {
            Assert-Worker ($script:events.Contains('successor') -and -not $script:events.Contains('plain-launch')) 'valid generation pin lost with lease'
            Assert-Worker ($script:events.IndexOf('abort') -lt $script:events.IndexOf('successor')) 'selector launch preceded release'
            Assert-Worker (($script:state.Clock.ElapsedMilliseconds - $script:launchedAt) -eq 0) 'released lease still delayed worker exit'
            Assert-Worker ([IO.File]::Exists((Join-Path $script:handoffDir 'ticket.json'))) 'pin removed before child read'
        }
        Assert-Worker (Test-AvibeRealDirectory (Join-Path $staging 'previous')) 'backup lost'
    }
    if ($mode -notin @('installer-failure', 'lost-install-failure', 'late-drain-install-failure')) {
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
    if ($mode -eq 'transient-lock') {
        Assert-Worker ($script:ticketReads -ge 4 -and
            $script:events.IndexOf('renew') -lt $script:events.IndexOf('shell-exit')) 'transient lock discarded live-shell lease'
    }
    if ($mode -eq 'lock-after-exit') { Assert-Worker ($script:ticketReads -ge 3) 'post-exit IO was not retried' }
    if ($mode -eq 'persistent-lock') { Assert-Worker ($script:state.Clock.ElapsedMilliseconds -le 4000) 'post-exit IO retry unbounded' }
    if ($mode -eq 'invalid-json') { Assert-Worker ($script:ticketReads -eq 1) 'completed malformed JSON retried' }
    if ($mode -eq 'peer-no-handoff') { Assert-Worker ($script:appDataReads -eq 0) 'ordinary peer consulted handoff state' }
    if ($mode -eq 'pointer-moves') { Assert-Worker ($script:pointerReads -eq 1) 'moving pointer changed frozen lease authority' }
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
    Assert-Worker ($info.FileName -ceq $script:privatePython) 'wrong Python launcher'
    Assert-Worker ($info.Arguments -ceq ('"-I" "-B" "-m" "vibe" "__desktop-update-drain" "renew" "install-token" "old-runtime" "worker-holder" "exact-controller"'.Replace('old-runtime', $script:runtimeId))) 'receipt argv mismatch'
    foreach ($pair in @(
        @('AVIBE_HOME', $script:ticket.home), @('AVIBE_DESKTOP_MANAGED_RUNTIME', '1'),
        @('AVIBE_DESKTOP_RUNTIME_ID', $script:runtimeId), @('AVIBE_DESKTOP_RUNTIME_ROOT', $script:ticket.runtime_root),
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
            args[6] != "install-token" || args[7] != new string('a', 64) || args[9] != "exact-controller") return 10;
        if (Environment.GetEnvironmentVariable("AVIBE_DESKTOP_SHELL") != "1" ||
            Environment.GetEnvironmentVariable("AVIBE_DESKTOP_MANAGED_RUNTIME") != "1" ||
            Environment.GetEnvironmentVariable("AVIBE_DESKTOP_RUNTIME_ID") != new string('a', 64)) return 11;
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
