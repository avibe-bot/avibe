# Controller: admits only canonical public release assets and provisions a disposable Users-only Windows account.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_OS -ne 'Windows' -or $env:GITHUB_REPOSITORY -ne 'avibe-bot/avibe') {
    throw 'Hosted Avibe Windows Actions only'
}
$evidence = Join-Path $env:RUNNER_TEMP 'windows-live-update-evidence'
$root = Join-Path $env:RUNNER_TEMP ('windows-live-update-' + [guid]::NewGuid().ToString('N'))
$work = Join-Path $root 'worker'
$report = [ordered]@{ mode = $null; scenario = 'update'; verdict = 'NOT RUN'; phase = 'inputs'; reason = $null; offer_path = $null; releases = @{}; cleanup = $true }
$user = $null; $worker = $null; $password = $null
function Save-Report {
    $report | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $evidence 'controller.json') -Encoding utf8
}
function Get-ReleaseAsset([string] $Url, [string] $Expected, [string] $Sha, [string] $To) {
    if ($Url -cne $Expected -or $Sha -cnotmatch '^[a-fA-F0-9]{64}$') { throw 'invalid_release_asset_input' }
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $budget = [Threading.CancellationTokenSource]::new([TimeSpan]::FromMinutes(3))
    $uri = [uri]$Url
    try {
        for ($hop = 0; $hop -lt 4; $hop++) {
            $response = $client.GetAsync($uri, [Net.Http.HttpCompletionOption]::ResponseHeadersRead, $budget.Token).GetAwaiter().GetResult()
            try {
                if ([int]$response.StatusCode -in 301, 302, 303, 307, 308) {
                    $location = $response.Headers.Location
                    if (!$location -or !$location.IsAbsoluteUri -or $location.Scheme -ne 'https' -or !$location.IsDefaultPort -or
                        $location.UserInfo -or $location.Host -notin 'release-assets.githubusercontent.com', 'objects.githubusercontent.com') {
                        throw 'release_redirect_not_allowlisted'
                    }
                    $uri = $location
                    continue
                }
                if ([int]$response.StatusCode -ne 200) { throw "release_http_$([int]$response.StatusCode)" }
                # Cover headers and the entire streamed transfer with the same deadline.
                $output = [IO.File]::Open($To, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
                try { $null = $response.Content.CopyToAsync($output, $budget.Token).GetAwaiter().GetResult() }
                finally { $output.Dispose() }
                break
            } finally { $response.Dispose() }
        }
    } finally { $budget.Dispose(); $client.Dispose() }
    if (!(Test-Path -LiteralPath $To -PathType Leaf)) { throw 'release_download_incomplete' }
    $actual = (Get-FileHash -LiteralPath $To -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Sha) { throw 'release_installer_sha256_mismatch' }
    $signature = Get-AuthenticodeSignature -LiteralPath $To
    if ($signature.Status -ne 'Valid' -or !$signature.TimeStamperCertificate) { throw 'release_authenticode_not_valid' }
    return @{ sha256 = $actual; authenticode = 'Valid'; timestamped = $true }
}
function Set-WorkerAccess([string] $Path, [string] $Rights) {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($entry in @(@('S-1-5-18', 'FullControl'), @('S-1-5-32-544', 'FullControl'), @($user.SID.Value, $Rights))) {
        $sid = [Security.Principal.SecurityIdentifier]::new($entry[0])
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid, $entry[1], 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}
function Stop-WorkerProcesses {
    # After recording the verdict only. Pin the handle, then verify birth and
    # the disposable account SID. Do not kill by image name or a bare PID.
    foreach ($row in @(Get-CimInstance Win32_Process -OperationTimeoutSec 10)) {
        $owner = Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid -ErrorAction SilentlyContinue
        if (!$owner -or $owner.ReturnValue -ne 0 -or $owner.Sid -ne $user.SID.Value) { continue }
        $p = $null
        try {
            $p = [Diagnostics.Process]::GetProcessById([int]$row.ProcessId)
            $null = $p.SafeHandle
            if ($p.HasExited) { continue }
            $birth = $p.StartTime.ToUniversalTime(); $birth = $birth.AddTicks(-($birth.Ticks % 10))
            if ($birth -ne $row.CreationDate.ToUniversalTime()) { continue }
            $p.Kill()
            if (!$p.WaitForExit(5000)) { throw 'owned_process_still_running' }
        } catch [ArgumentException] { } finally { if ($p) { $p.Dispose() } }
    }
}
try {
    New-Item -ItemType Directory -Path $work, $evidence | Out-Null
    $node = (Get-Command node.exe).Source
    $targetInput = & {
        $PSNativeCommandUseErrorActionPreference = $false
        $json = & $node (Join-Path $PSScriptRoot 'target.mjs')
        $exitCode = $LASTEXITCODE
        $result = $json | ConvertFrom-Json -AsHashtable
        if ($exitCode -ne 0) { throw $result.reason }
        $result
    }
    $target = $targetInput.target
    $runtime = $targetInput.runtime
    $previousTarget = $targetInput.previous_target
    $previousRuntime = $targetInput.previous_runtime
    $previousMode = $targetInput.previous_mode
    $scenario = if ($targetInput.ContainsKey('scenario') -and $targetInput['scenario']) { [string]$targetInput['scenario'] } else { 'update' }
    if ($scenario -cnotin 'update', 'rollback') { throw 'invalid_live_scenario' }
    $report.mode = $targetInput.mode
    $report.scenario = $scenario
    $report.previous = $previousTarget
    $report.target = $target
    Save-Report
    $previous = Join-Path $root 'previous.exe'
    $reference = Join-Path $root 'target-reference.exe'
    $report.phase = 'assets'
    $report.releases.previous = Get-ReleaseAsset $env:LIVE_PREVIOUS_URL $targetInput.previous_url $env:LIVE_PREVIOUS_SHA256 $previous
    if (([Diagnostics.FileVersionInfo]::GetVersionInfo($previous)).ProductVersion -cne $previousTarget) { throw 'previous_installer_version_mismatch' }
    $report.releases.target = Get-ReleaseAsset $env:LIVE_TARGET_URL $targetInput.url $env:LIVE_TARGET_SHA256 $reference
    if (([Diagnostics.FileVersionInfo]::GetVersionInfo($reference)).ProductVersion -ne $target) { throw 'target_installer_version_mismatch' }
    # Read back just the signed previous and target shells for post-update and
    # post-rollback byte oracles. 7z never executes either installer. Remove the
    # reference files before creating the ordinary user, so its only path to the
    # target is the installed app's own updater.
    $report.phase = 'read_target_shell'
    $extractPrev = Join-Path $root 'previous-shell'
    $extract = Join-Path $root 'reference-shell'
    $sevenZip = (Get-Command 7z.exe -ErrorAction Stop).Source
    & $sevenZip x -tNsis $previous "-o$extractPrev" 'avibe-desktop.exe' -y *> $null
    $previousShell = Join-Path $extractPrev 'avibe-desktop.exe'
    if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $previousShell -PathType Leaf)) { throw 'previous_nsis_shell_readback_failed' }
    $previousShellSha = (Get-FileHash -LiteralPath $previousShell -Algorithm SHA256).Hash.ToLowerInvariant()
    $report.releases.previous.shell_sha256 = $previousShellSha
    & $sevenZip x -tNsis $reference "-o$extract" 'avibe-desktop.exe' -y *> $null
    $referenceShell = Join-Path $extract 'avibe-desktop.exe'
    if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $referenceShell -PathType Leaf)) { throw 'target_nsis_shell_readback_failed' }
    $targetShellSha = (Get-FileHash -LiteralPath $referenceShell -Algorithm SHA256).Hash.ToLowerInvariant()
    $report.releases.target.shell_sha256 = $targetShellSha
    Remove-Item -LiteralPath $reference, $extract, $extractPrev -Recurse -Force
    $report.phase = 'ordinary_user'
    $password = [Security.SecureString]::new()
    foreach ($c in 'aA1!'.ToCharArray()) { $password.AppendChar($c) }
    $alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!@#%'
    for ($i = 0; $i -lt 40; $i++) { $password.AppendChar($alphabet[[Security.Cryptography.RandomNumberGenerator]::GetInt32($alphabet.Length)]) }
    $password.MakeReadOnly()
    $user = New-LocalUser -Name ('avilive' + [guid]::NewGuid().ToString('N').Substring(0, 10)) -Password $password -AccountExpires (Get-Date).AddHours(1)
    $group = Get-LocalGroup -SID 'S-1-5-32-545'
    if (!(Get-LocalGroupMember -Group $group | Where-Object { $_.SID -eq $user.SID })) { Add-LocalGroupMember -Group $group -Member $user }
    $groups = @(Get-LocalGroup | Where-Object { @(Get-LocalGroupMember -Group $_ | Where-Object { $_.SID -eq $user.SID }).Count -gt 0 })
    if ($groups.Count -ne 1 -or $groups[0].SID.Value -ne 'S-1-5-32-545') { throw 'fixture_account_not_users_only' }
    foreach ($name in 'user.ps1', 'cdp.mjs', 'Native.cs') { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $root }
    @{ sid = $user.SID.Value; scenario = $scenario; previous = $previous; previous_target = $previousTarget; previous_runtime = $previousRuntime; previous_mode = $previousMode;
       previous_shell_sha256 = $previousShellSha; target = $target; runtime = $runtime; target_shell_sha256 = $targetShellSha;
       node = $node; mode = $targetInput.mode; check_action = $targetInput.check_action } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'input.json') -Encoding utf8
    Set-WorkerAccess $root 'ReadAndExecute'
    Set-WorkerAccess $work 'Modify'
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = (Get-Command pwsh.exe).Source
    $psi.WorkingDirectory = $root; $psi.UseShellExecute = $false; $psi.LoadUserProfile = $true
    $psi.UserName = $user.Name; $psi.Domain = $env:COMPUTERNAME; $psi.Password = $password
    $psi.Environment.Clear()
    foreach ($key in 'SystemRoot', 'SystemDrive', 'COMPUTERNAME', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData') {
        $psi.Environment[$key] = [Environment]::GetEnvironmentVariable($key)
    }
    $psi.Environment['PATH'] = "$env:SystemRoot\System32;$env:SystemRoot;$(Split-Path $psi.FileName)"
    foreach ($arg in '-NoLogo', '-NoProfile', '-NonInteractive', '-File', (Join-Path $root 'user.ps1'), '-Root', $root) { $psi.ArgumentList.Add($arg) }
    # No worker raw stdout, command lines, request/profile/license or app logs
    # become artifacts. The worker emits only the explicit JSON schema.
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $worker = [Diagnostics.Process]::Start($psi)
    $null = $worker.SafeHandle
    $stdout = $worker.StandardOutput.ReadToEndAsync(); $stderr = $worker.StandardError.ReadToEndAsync()
    $report.phase = 'journey'
    if (!$worker.WaitForExit(17 * 60 * 1000)) {
        $hung = @()
        foreach ($row in @(Get-CimInstance Win32_Process -OperationTimeoutSec 10 -ErrorAction SilentlyContinue)) {
            $owner = Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid -ErrorAction SilentlyContinue
            if (!$owner -or $owner.ReturnValue -ne 0 -or $owner.Sid -ne $user.SID.Value) { continue }
            $exePath = [string]$row.ExecutablePath
            $prodVer = $null
            if ($exePath -and (Test-Path -LiteralPath $exePath -PathType Leaf)) {
                try { $prodVer = ([Diagnostics.FileVersionInfo]::GetVersionInfo($exePath)).ProductVersion } catch {}
            }
            $runtimeSlot = $null
            if ($exePath -match '\\bot\.avibe\.desktop\\runtime\\([^\\]+)\\') { $runtimeSlot = $Matches[1] }
            $hung += @{ pid = [int]$row.ProcessId; name = [string]$row.Name; product_version = $prodVer; runtime_version = $runtimeSlot }
        }
        $report.hung_processes = $hung
        throw 'worker_deadline_exhausted'
    }
    $report.worker_exit = $worker.ExitCode
    $result = Get-Content -LiteralPath (Join-Path $work 'journey.json') -Raw | ConvertFrom-Json
    $workerVerdict = [string]$result.verdict
    $workerPhase = [string]$result.phase
    if ($workerVerdict -cnotin 'PASS', 'FAIL', 'NOT RUN') { throw 'worker_verdict_invalid' }
    $workerCommitted = ($result.PSObject.Properties['committed'] -and $result.committed -eq $true)
    $installClicked = ($result.PSObject.Properties['observations'] -and $result.observations -and
        $result.observations.PSObject.Properties['live_offer_and_click_install'] -and
        $result.observations.live_offer_and_click_install -and
        $result.observations.live_offer_and_click_install.PSObject.Properties['update_clicked'] -and
        $result.observations.live_offer_and_click_install.update_clicked -eq $true)
    if ($workerVerdict -ceq 'NOT RUN' -and ($workerCommitted -or $installClicked -or $workerPhase -cnotin 'ordinary_user', 'gui_preflight', 'live_offer_and_click')) {
        $workerVerdict = 'FAIL'
    }
    $report.verdict = $workerVerdict
    $report.reason = $result.reason
    if ($result.PSObject.Properties['observations'] -and $result.observations -and $result.observations.PSObject.Properties['offer_path']) {
        $report.offer_path = $result.observations.offer_path
    }
    if (($worker.ExitCode -eq 0) -ne ($report.verdict -eq 'PASS')) { throw 'worker_verdict_exit_mismatch' }
} catch {
    if ($report.verdict -eq 'PASS' -or $report.phase -eq 'journey') { $report.verdict = 'FAIL' }
    $message = $_.Exception.Message
    $report.reason = if ($message -cmatch '^[a-z][a-z0-9_]{2,79}$') { $message } else { $_.Exception.GetType().Name }
    $report.error_line = $_.InvocationInfo.ScriptLineNumber
} finally {
    if ($worker) {
        try { if (!$worker.HasExited) { $worker.Kill(); $null = $worker.WaitForExit(5000) } }
        catch { $report.cleanup = $false }
        finally { $worker.Dispose() }
    }
    $journey = Join-Path $work 'journey.json'
    if (Test-Path -LiteralPath $journey -PathType Leaf) {
        try { Copy-Item -LiteralPath $journey -Destination (Join-Path $evidence 'journey.json') }
        catch { $report.cleanup = $false }
    }
    if ($user) {
        try {
            $deadline = (Get-Date).AddSeconds(30)
            do {
                Stop-WorkerProcesses
                $profile = Get-CimInstance Win32_UserProfile -Filter "SID='$($user.SID.Value)'"
                if (!$profile -or !$profile.Loaded) { break }
                Start-Sleep -Seconds 1
            } while ((Get-Date) -lt $deadline)
            if ($profile -and $profile.Loaded) { throw 'fixture_profile_still_loaded' }
            if ($profile) { $profile | Remove-CimInstance }
        } catch { $report.cleanup = $false }
        try { Remove-LocalUser -SID $user.SID } catch { $report.cleanup = $false }
    }
    if ($password) { $password.Dispose() }
    try { if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force } }
    catch { $report.cleanup = $false }
    if (!$report.cleanup -and $report.verdict -eq 'PASS') { $report.verdict = 'FAIL'; $report.reason = 'fixture_cleanup_failed' }
    Save-Report
}
$detail = if ($report.reason) { $report.reason } else { $report.offer_path }
Write-Output ("{0} ({1}): {2} [{3}] {4}" -f $report.mode, $report.scenario, $report.verdict, $report.phase, $detail)
if ($report.verdict -ne 'PASS') { exit 1 }
