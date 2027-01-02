param(
    [switch] $CaptureProductionDriver,
    [string] $ProductionBinaryPath,
    [string] $ProductionEvidencePath,
    [switch] $SourceReleaseOnly,
    [string] $CargoTargetDir
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$usingExternalTargetDir = -not [string]::IsNullOrWhiteSpace($CargoTargetDir)

# The split CI release leg must build from source. The external-binary path
# belongs to packaging and deliberately does not issue a refusal receipt.
if ($SourceReleaseOnly -and ($ProductionBinaryPath -or $ProductionEvidencePath -or $CaptureProductionDriver -or $usingExternalTargetDir)) {
    throw 'SourceReleaseOnly cannot be combined with packaging, capture, or CargoTargetDir arguments.'
}

if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') {
    throw 'Windows Cua Driver native tests require a disposable GitHub-hosted Windows job.'
}
if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 is required.' }

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$desktop = Join-Path $repo 'desktop'
$prepare = Join-Path $desktop 'scripts\prepare-cua-driver.py'
$manifestPath = Join-Path $desktop 'cua-driver\sources.json'
$patch1 = Join-Path $desktop 'cua-driver\patches\0001-macos-raw-single-click.patch'
$patch2 = Join-Path $desktop 'cua-driver\patches\0002-windows-security-boundary.patch'
$patch7 = Join-Path $desktop 'cua-driver\patches\0007-windows-desktop-control.patch'
$patch10 = Join-Path $desktop 'cua-driver\patches\0010-windows-window-capture.patch'
$patch13 = Join-Path $desktop 'cua-driver\patches\0013-windows-desktop-observe-stability.patch'
$desktopControlPolicy = Join-Path $desktop 'cua-driver\desktop-control\policy-windows.yaml'
$desktopControlSnapshot = Join-Path $desktop 'cua-driver\desktop-control\tools-windows-v0.31.0.json'
$artifactRoot = Join-Path $env:RUNNER_TEMP ('avibe-windows-driver-security-' + [guid]::NewGuid().ToString('N'))
$logs = Join-Path $artifactRoot 'logs'
$sourceWork = Join-Path $artifactRoot 'source-work'
$fixtureRoot = Join-Path $artifactRoot 'fixture'
$bin = Join-Path $fixtureRoot 'bin'
$temp = Join-Path $fixtureRoot 'tmp'
$testLogs = Join-Path $logs 'tests'
$provenancePath = Join-Path $artifactRoot 'provenance.json'
$helperPath = Join-Path $artifactRoot 'prepare-windows-source.py'
$captureScript = Join-Path $PSScriptRoot 'capture-windows-cua-driver.py'
New-Item -ItemType Directory -Force -Path $artifactRoot, $logs, $sourceWork, $fixtureRoot, $bin, $temp, $testLogs | Out-Null

$tests = @(
    # Each selector must actually execute exactly one passing, unignored test.
    # Source spelling is not attestation; runtime output and JUnit are the gate.
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::missing_wrong_nonprocess_or_exited_evidence_never_registers' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::failed_or_incomplete_attestation_never_registers' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::original_handle_lives_across_attestation_and_later_reuse_is_refused' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::retained_exited_process_is_not_registered_as_running' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::original_handle_evidence_never_serializes' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::windows_launch_ownership_tests::registration_future_is_send' },
    @{ Package = 'platform-windows'; Selector = 'security::tests::security_refusals_keep_their_identity_through_the_daemon_gate' },
    @{ Package = 'platform-windows'; Selector = 'security::tests::refusal_normalization_preserves_other_results_and_existing_params' },
    @{ Package = 'platform-windows'; Selector = 'literal_launch::native::tests::literal_native_canonicalizes_existing_regular_executable' },
    @{ Package = 'platform-windows'; Selector = 'literal_launch::native::tests::literal_native_profile_environment_and_job_survival' },
    @{ Package = 'platform-windows'; Selector = 'tools::impl_::literal_launch_callsite_tests::unsupported_routes_refuse_at_actual_launch_tool_before_native_effects' },
    @{ Package = 'platform-windows'; Selector = 'tools::impl_::literal_launch_callsite_tests::literal_creation_is_not_advertised_as_idempotent' },
    @{ Package = 'platform-windows'; Selector = 'tools::impl_::literal_launch_callsite_tests::owner_only_termination_matches_creation_time' },
    @{ Package = 'cua-driver-core'; Selector = 'authorization::tests::native_menu_adds_only_macos_desktop_input_membership' },
    @{ Package = 'cua-driver-core'; Selector = 'tool::runtime_isolation_tests::windows_desktop_control_tools_have_r3_risk_and_drag_capability' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_admission::tests::pixel_mapping_handles_negative_origins_and_mixed_dpi_scales' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_admission::tests::z_order_attribution_returns_topmost_window_and_detects_drift' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_admission::tests::avibe_window_and_page_blanking_distinguish_avibe_from_ordinary_apps' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_admission::tests::uia8_supports_bounded_connection_and_transaction_timeouts' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_frame::tests::desktop_capture_blanks_avibe_windows_and_preserves_negative_controls' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_frame::tests::capture_stability_ignores_title_updates_while_enforcing_blanking_invariants' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::policy_file_enforces_owner_dacl_revision_and_config_stamp' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::drag_guard_always_releases_mouse_button_on_normal_interrupted_error_and_panic' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::drag_validation_rejects_invalid_steps_and_duration_before_dispatch' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::audit_log_is_owner_private_durable_and_refuses_permissive_file' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::frame_checks_focus_expiry_and_bare_desktop_drag_destination' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::registry_exposes_typed_refusal_and_ordinary_user_boundary_is_intact' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::observe_retries_transient_target_changed_and_never_surfaces_target_changed' },
    @{ Package = 'platform-windows'; Selector = 'tools::desktop_control::tests::full_desktop_control_admission_helper_fails_closed_when_disabled_or_missing' },
    @{ Package = 'platform-windows'; Selector = 'capture::tests::capture_buffer_layout_rejects_zero_negative_and_oversized_dimensions' },
    @{ Package = 'platform-windows'; Selector = 'capture::tests::print_window_bgrx_alpha_normalization_produces_opaque_png' },
    @{ Package = 'platform-windows'; Selector = 'capture::tests::window_capture_unavailable_reason_respects_desktop_control_policy' },
    @{ Package = 'platform-windows'; Selector = 'capture::tests::blank_surface_check_accepts_dark_windows_and_rejects_blank_buffers' },
    @{ Package = 'platform-windows'; Selector = 'capture::tests::window_capture_router_orders_xaml_and_non_xaml_without_screen_fallback' },
    @{ Package = 'platform-windows'; Selector = 'wgc::tests::wgc_copy_extents_clamps_to_content_size_and_rejects_invalid_layouts' }
)

$packages = @('cua-driver-core', 'platform-windows')
if ($SourceReleaseOnly) {
    $packages = @()
    $tests = @()
}

$results = [System.Collections.Generic.List[object]]::new()
$recordedProcesses = [System.Collections.Generic.List[Diagnostics.Process]]::new()
$cleanupFailures = [System.Collections.Generic.List[string]]::new()
$user = $null
$password = $null
$fatal = $null
$provenance = [ordered]@{
    schema_version = 1
    avibe_head = $null
    source_commit = '5272e492d61b96caf08e3bf434d91126c1f3dccc'
    source_archive = $null
    source_archive_sha256 = $null
    patch_0001 = [ordered]@{ path = 'desktop/cua-driver/patches/0001-macos-raw-single-click.patch'; sha256 = $null }
    patch_0002 = [ordered]@{ path = 'desktop/cua-driver/patches/0002-windows-security-boundary.patch'; sha256 = $null }
    patch_0007 = [ordered]@{ path = 'desktop/cua-driver/patches/0007-windows-desktop-control.patch'; sha256 = $null }
    patch_0010 = [ordered]@{ path = 'desktop/cua-driver/patches/0010-windows-window-capture.patch'; sha256 = $null }
    patch_0013 = [ordered]@{ path = 'desktop/cua-driver/patches/0013-windows-desktop-observe-stability.patch'; sha256 = $null }
    desktop_control_profile = [ordered]@{
        policy = 'desktop-control/policy-windows.yaml'
        policy_sha256 = $null
        tool_snapshot = 'desktop-control/tools-windows-v0.31.0.json'
        tool_snapshot_sha256 = $null
    }
    test_binaries = @()
    expected_test_count = $tests.Count
    ordinary_profile = [ordered]@{
        account_scope = 'Users-only disposable account'
        load_user_profile = $true
        acl = [ordered]@{
            fixture_root = 'Users:ReadAndExecute'
            test_bin = 'Users:ReadAndExecute'
            temp = 'Users:Modify'
        }
        environment = 'explicit allowlist with CI markers and UTF-8 settings'
        cleanup = 'profile unload, account removal, owned-process cleanup, and fixture removal'
    }
}

function Sha256([string] $Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Set-TestAccess([string] $Path, [System.Security.Principal.SecurityIdentifier] $Sid, [string] $Rights) {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($entry in @(@('S-1-5-18', 'FullControl'), @('S-1-5-32-544', 'FullControl'), @($Sid.Value, $Rights))) {
        $identity = [System.Security.Principal.SecurityIdentifier]::new($entry[0])
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
            $identity, $entry[1], 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function XmlEscape([string] $Value) {
    if ($null -eq $Value) { return '' }
    return [System.Security.SecurityElement]::Escape($Value)
}

function Write-Junit([hashtable] $Test, [string] $Status, [double] $Seconds, [string] $Stdout, [string] $Stderr, [string] $FailureMessage) {
    $safeName = ($Test.Selector -replace '[^A-Za-z0-9_.-]', '_')
    $path = Join-Path $artifactRoot ('junit-' + $safeName + '.xml')
    $failed = if ($Status -eq 'passed') { 0 } else { 1 }
    $failure = if ($failed) { '<failure message="' + (XmlEscape $FailureMessage) + '">' + (XmlEscape $FailureMessage) + '</failure>' } else { '' }
    $xml = @"
<?xml version="1.0" encoding="utf-8"?>
<testsuite name="avibe.windows-driver-security" tests="1" failures="$failed" skipped="0" time="$('{0:F3}' -f $Seconds)">
  <testcase classname="$(XmlEscape $Test.Package)" name="$(XmlEscape $Test.Selector)" time="$('{0:F3}' -f $Seconds)">$failure<system-out>$(XmlEscape $Stdout)</system-out><system-err>$(XmlEscape $Stderr)</system-err></testcase>
</testsuite>
"@
    Set-Content -LiteralPath $path -Value $xml -Encoding UTF8
}

function Write-GuardJunit {
    $passed = @($results | Where-Object { $_.Status -eq 'passed' }).Count
    $failed = @($results | Where-Object { $_.Status -ne 'passed' }).Count
    $ok = ($null -eq $fatal -and $results.Count -eq $tests.Count -and $passed -eq $tests.Count -and $failed -eq 0)
    $message = if ($ok) { 'All expected selectors executed exactly once with 1 passed, 0 failed, 0 ignored.' } else { "Expected $($tests.Count) passing executions; observed $($results.Count) result records, $passed passed, $failed failed." }
    $failure = if ($ok) { '' } else { '<failure message="' + (XmlEscape $message) + '">' + (XmlEscape $message) + '</failure>' }
    $xml = @"
<?xml version="1.0" encoding="utf-8"?>
<testsuite name="avibe.windows-driver-security.no-skip-count-guard" tests="1" failures="$(if ($ok) { 0 } else { 1 })" skipped="0">
  <testcase classname="guard" name="expected-test-count-and-no-skip-guard">$failure</testcase>
</testsuite>
"@
    Set-Content -LiteralPath (Join-Path $artifactRoot 'junit-no-skip-count-guard.xml') -Value $xml -Encoding UTF8
}

function Verify-JunitEvidence {
    $expected = @($tests | ForEach-Object { [string]$_.Selector })
    $files = @(Get-ChildItem -LiteralPath $artifactRoot -Filter 'junit-*.xml' -File | Where-Object { $_.Name -ne 'junit-no-skip-count-guard.xml' })
    if ($files.Count -ne $tests.Count) { throw "Expected $($tests.Count) per-test JUnit files, found $($files.Count)." }
    $names = [System.Collections.Generic.List[string]]::new()
    foreach ($file in $files) {
        [xml]$document = Get-Content -LiteralPath $file.FullName -Raw
        $suite = $document.testsuite
        if (-not $suite -or [int]$suite.failures -ne 0 -or [int]$suite.skipped -ne 0) {
            throw "Per-test JUnit is not a zero-failure, zero-skip result: $($file.Name)."
        }
        $cases = @($suite.testcase)
        if ($cases.Count -ne 1) { throw "Per-test JUnit must contain one testcase: $($file.Name)." }
        $names.Add([string]$cases[0].name)
    }
    if ($names.Count -ne $expected.Count -or @($names | Select-Object -Unique).Count -ne $expected.Count) {
        throw "Per-test JUnit selector names are not exactly $($tests.Count) unique cases."
    }
    $actual = @($names | Sort-Object) -join "`n"
    $wanted = @($expected | Sort-Object) -join "`n"
    if ($actual -ne $wanted) { throw 'Per-test JUnit selector names do not match the expected selector set.' }
    $guardPath = Join-Path $artifactRoot 'junit-no-skip-count-guard.xml'
    if (-not (Test-Path -LiteralPath $guardPath -PathType Leaf)) { throw 'JUnit no-skip/count guard is missing.' }
    [xml]$guard = Get-Content -LiteralPath $guardPath -Raw
    if (-not $guard.testsuite -or [int]$guard.testsuite.failures -ne 0 -or [int]$guard.testsuite.skipped -ne 0) {
        throw 'JUnit no-skip/count guard did not read back as zero failures and zero skips.'
    }
}

function Remove-OwnedPath([string] $Path, [string] $Label) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $deadline = (Get-Date).AddSeconds(20)
    $lastError = $null
    do {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
            if (-not (Test-Path -LiteralPath $Path)) { return }
        } catch { $lastError = $_.Exception.Message }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    throw "$Label cleanup did not finish within 20 seconds: $lastError"
}

function Invoke-CargoJson(
    [string] $Workspace,
    [string[]] $Arguments,
    [string] $LogName,
    [string] $TargetDir = '',
    [switch] $DeterministicTestProfile
) {
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = 'cargo'
    $psi.WorkingDirectory = $Workspace
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    if ($TargetDir) {
        $psi.Environment['CARGO_TARGET_DIR'] = $TargetDir
    }
    if ($DeterministicTestProfile) {
        $psi.Environment['CARGO_PROFILE_TEST_DEBUG'] = '0'
        $psi.Environment['CARGO_PROFILE_TEST_INCREMENTAL'] = 'false'
    }
    foreach ($argument in $Arguments) { $psi.ArgumentList.Add($argument) }
    $process = $null
    try {
        $process = [Diagnostics.Process]::new()
        $process.StartInfo = $psi
        if (-not $process.Start()) { throw "Could not start cargo for $LogName." }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(2700000)) {
            try { $process.Kill() } catch { }
            try { $process.WaitForExit(10000) } catch { }
            throw "Cargo timed out for $LogName."
        }
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        Set-Content -LiteralPath (Join-Path $logs "$LogName.stdout") -Value $stdout -Encoding UTF8
        Set-Content -LiteralPath (Join-Path $logs "$LogName.stderr") -Value $stderr -Encoding UTF8
        $exitCode = $process.ExitCode
        if ($exitCode -ne 0) { throw "Cargo failed for $LogName with exit $exitCode." }
        return @($stdout -split "`r?`n" | Where-Object { $_.Trim() } | ForEach-Object {
            try { $_ | ConvertFrom-Json } catch { $null }
        } | Where-Object { $null -ne $_ })
    } finally {
        if ($process) {
            try {
                if (-not $process.HasExited) {
                    $process.Kill()
                    $process.WaitForExit(10000)
                }
            } catch { }
            try { $process.Dispose() } catch { }
        }
    }
}

$pythonHelper = @'
from __future__ import annotations
import copy, hashlib, inspect, json, runpy, sys
from pathlib import Path

prepare_path, manifest_path, patch1_path, patch2_path, patch7_path, patch10_path, patch13_path, archive_path, source_destination = map(Path, sys.argv[1:])
module = runpy.run_path(str(prepare_path))
def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()
manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
driver = manifest.get('driver', {})
source = driver.get('source', {})
expected_source = '5272e492d61b96caf08e3bf434d91126c1f3dccc'
if driver.get('source_commit') != expected_source or driver.get('tag') != 'cua-driver-rs-v0.31.0':
    raise ValueError('unexpected pinned Cua Driver source identity')
if source.get('archive') != ('cua-' + expected_source + '.tar.gz') or source.get('root') != ('cua-' + expected_source):
    raise ValueError('unexpected pinned source archive name/root')
if source.get('url') != ('https://codeload.github.com/trycua/cua/tar.gz/' + expected_source):
    raise ValueError('unexpected pinned source archive URL')
if digest(patch1_path) != driver.get('patch', {}).get('sha256'):
    raise ValueError('unchanged 0001 patch hash does not match sources.json')
windows_patches = {entry.get('file'): entry.get('sha256') for entry in driver.get('windows', {}).get('patches', []) if isinstance(entry, dict)}
if digest(patch2_path) != windows_patches.get('patches/0002-windows-security-boundary.patch'):
    raise ValueError('0002 patch hash does not match sources.json')
if digest(patch7_path) != windows_patches.get('patches/0007-windows-desktop-control.patch'):
    raise ValueError('0007 patch hash does not match sources.json')
if digest(patch10_path) != windows_patches.get('patches/0010-windows-window-capture.patch'):
    raise ValueError('0010 patch hash does not match sources.json')
if digest(patch13_path) != windows_patches.get('patches/0013-windows-desktop-observe-stability.patch'):
    raise ValueError('0013 patch hash does not match sources.json')
download_fn = module['download']
if 'expected_sha256' in inspect.signature(download_fn).parameters:
    download_fn(source['url'], archive_path, expected_sha256=source.get('sha256'))
else:
    download_fn(source['url'], archive_path)
if digest(archive_path) != source.get('sha256'):
    raise ValueError('downloaded source archive hash does not match sources.json')
custom2 = copy.deepcopy(manifest)
custom2['driver']['patch'] = copy.deepcopy(custom2['driver']['patch'])
custom2['driver']['patch']['file'] = 'patches/0002-windows-security-boundary.patch'
custom2['driver']['patch']['sha256'] = digest(patch2_path)
custom7 = copy.deepcopy(manifest)
custom7['driver']['patch'] = copy.deepcopy(custom7['driver']['patch'])
custom7['driver']['patch']['file'] = 'patches/0007-windows-desktop-control.patch'
custom7['driver']['patch']['sha256'] = digest(patch7_path)
custom10 = copy.deepcopy(manifest)
custom10['driver']['patch'] = copy.deepcopy(custom10['driver']['patch'])
custom10['driver']['patch']['file'] = 'patches/0010-windows-window-capture.patch'
custom10['driver']['patch']['sha256'] = digest(patch10_path)
custom13 = copy.deepcopy(manifest)
custom13['driver']['patch'] = copy.deepcopy(custom13['driver']['patch'])
custom13['driver']['patch']['file'] = 'patches/0013-windows-desktop-observe-stability.patch'
custom13['driver']['patch']['sha256'] = digest(patch13_path)
source_root = module['extract_driver_source'](manifest, archive_path, source_destination)
module['apply_driver_patch'](manifest, source_root)
module['apply_driver_patch'](custom2, source_root)
module['apply_driver_patch'](custom7, source_root)
module['apply_driver_patch'](custom10, source_root)
module['apply_driver_patch'](custom13, source_root)
print(json.dumps({
    'source_archive_sha256': digest(archive_path),
    'patch_0001_sha256': digest(patch1_path),
    'patch_0002_sha256': digest(patch2_path),
    'patch_0007_sha256': digest(patch7_path),
    'patch_0010_sha256': digest(patch10_path),
    'patch_0013_sha256': digest(patch13_path),
    'source_root': str(source_root),
}, separators=(',', ':')))
'@

try {
    $provenance.avibe_head = (& git -C $repo rev-parse HEAD).Trim()
    $provenance.patch_0001.sha256 = Sha256 $patch1
    $provenance.patch_0002.sha256 = Sha256 $patch2
    $provenance.patch_0007.sha256 = Sha256 $patch7
    $provenance.patch_0010.sha256 = Sha256 $patch10
    $provenance.patch_0013.sha256 = Sha256 $patch13
    $provenance.desktop_control_profile.policy_sha256 = Sha256 $desktopControlPolicy
    $provenance.desktop_control_profile.tool_snapshot_sha256 = Sha256 $desktopControlSnapshot
    $manifestObj = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    if ($manifestObj.PSObject.Properties['driver'] -and $manifestObj.driver.PSObject.Properties['windows'] -and $manifestObj.driver.windows.PSObject.Properties['desktop_control_profile']) {
        $pinnedDc = $manifestObj.driver.windows.desktop_control_profile
        if ($pinnedDc.policy -ne $provenance.desktop_control_profile.policy -or
            $pinnedDc.policy_sha256 -ne $provenance.desktop_control_profile.policy_sha256 -or
            $pinnedDc.tool_snapshot -ne $provenance.desktop_control_profile.tool_snapshot -or
            $pinnedDc.tool_snapshot_sha256 -ne $provenance.desktop_control_profile.tool_snapshot_sha256) {
            throw 'Windows desktop_control_profile files do not match desktop/cua-driver/sources.json.'
        }
    }
    $provenance | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $provenancePath -Encoding UTF8
    Set-Content -LiteralPath $helperPath -Value $pythonHelper -Encoding UTF8
    $archivePath = Join-Path $sourceWork 'cua-driver-source.tar.gz'
    $sourceDestination = Join-Path $sourceWork 'source'
    $prepOutput = & python $helperPath $prepare $manifestPath $patch1 $patch2 $patch7 $patch10 $patch13 $archivePath $sourceDestination 2>&1
    if ($LASTEXITCODE -ne 0) {
        $prepDetails = ($prepOutput | ForEach-Object { [string]$_ }) -join "`n"
        throw "Pinned source preparation failed (exit $LASTEXITCODE): $prepDetails"
    }
    $prepRecord = ($prepOutput | Select-Object -Last 1) | ConvertFrom-Json
    $provenance.source_archive = 'cua-driver-source.tar.gz'
    $provenance.source_archive_sha256 = [string]$prepRecord.source_archive_sha256
    $provenance | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $provenancePath -Encoding UTF8

    $workspace = Join-Path ([string]$prepRecord.source_root) 'libs\cua-driver\rust'
    if ($usingExternalTargetDir) {
        $resolvedArtifactRoot = (Resolve-Path -LiteralPath $artifactRoot).Path
        $artifactPrefix = $resolvedArtifactRoot.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
        $desktopPrefix = $desktop.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
        $candidateTargetDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CargoTargetDir)
        if ($candidateTargetDir.Equals($resolvedArtifactRoot, [StringComparison]::OrdinalIgnoreCase) -or
            $candidateTargetDir.StartsWith($artifactPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'CargoTargetDir must stay outside the disposable artifact root.'
        }
        if ($candidateTargetDir.Equals($desktop, [StringComparison]::OrdinalIgnoreCase) -or
            $candidateTargetDir.StartsWith($desktopPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'CargoTargetDir must stay outside desktop/.'
        }
        New-Item -ItemType Directory -Force -Path $candidateTargetDir | Out-Null
        $targetDir = (Resolve-Path -LiteralPath $candidateTargetDir).Path
        if ($targetDir.Equals($resolvedArtifactRoot, [StringComparison]::OrdinalIgnoreCase) -or
            $targetDir.StartsWith($artifactPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'CargoTargetDir must stay outside the disposable artifact root.'
        }
        if ($targetDir.Equals($desktop, [StringComparison]::OrdinalIgnoreCase) -or
            $targetDir.StartsWith($desktopPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'CargoTargetDir must stay outside desktop/.'
        }
    } else {
        $targetDir = Join-Path $sourceWork 'target'
    }
    $artifacts = @{}
    if ($packages.Count -gt 0) {
        # 0002 is pinned by the shipped tool snapshot. Overlay only its cfg(test)
        # fixture, never the release leg. An unmatched --include also exits zero.
        $testPatch = Join-Path $desktop 'cua-driver\patches\test-literal-report.patch'
        $fixture = 'libs/cua-driver/rust/crates/platform-windows/src/literal_launch_native_tests.rs'
        $applied = & git -C $prepRecord.source_root apply --include=$fixture --numstat --apply $testPatch
        if ($LASTEXITCODE -ne 0 -or -not $applied) { throw 'Literal launch test patch did not apply.' }
        Set-Content -LiteralPath (Join-Path $logs 'test-literal-report.patch.sha256') -Value (Sha256 $testPatch)

        $cargoArgs = [System.Collections.Generic.List[string]]::new()
        $cargoArgs.Add('test')
        $cargoArgs.Add('--locked')
        foreach ($package in $packages) {
            $cargoArgs.Add('-p')
            $cargoArgs.Add($package)
        }
        $cargoArgs.Add('--lib')
        $cargoArgs.Add('--no-run')
        $cargoArgs.Add('--message-format=json')
        $rows = Invoke-CargoJson $workspace ($cargoArgs.ToArray()) 'build-security-tests' $targetDir -DeterministicTestProfile:$usingExternalTargetDir
        $artifactRows = @($rows | Where-Object { $null -ne $_.PSObject.Properties['reason'] -and $_.reason -eq 'compiler-artifact' })
        foreach ($package in $packages) {
            $targetName = $package -replace '-', '_'
            $paths = @($artifactRows | ForEach-Object {
                $row = $_
                $hasTarget = $null -ne $row.PSObject.Properties['target']
                $hasProfile = $null -ne $row.PSObject.Properties['profile']
                $hasExecutable = $null -ne $row.PSObject.Properties['executable']
                if (-not ($hasTarget -and $hasProfile -and $hasExecutable)) { return }
                if ($row.target.name -eq $targetName -and
                    $row.profile.test -eq $true -and
                    $row.executable -and
                    @($row.target.kind) -contains 'lib') {
                    [string]$row.executable
                }
            } | Select-Object -Unique)
            if ($paths.Count -ne 1) { throw "Expected exactly one current $package test executable from cargo messages; found $($paths.Count)." }
            $artifacts[$package] = (Resolve-Path -LiteralPath $paths[0]).Path
        }
    }

    $name = 'avibedrv' + [guid]::NewGuid().ToString('N').Substring(0, 10)
    $password = [Security.SecureString]::new()
    foreach ($character in 'aA1!'.ToCharArray()) { $password.AppendChar($character) }
    $alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%'
    for ($i = 0; $i -lt 40; $i++) { $password.AppendChar($alphabet[[Security.Cryptography.RandomNumberGenerator]::GetInt32($alphabet.Length)]) }
    $password.MakeReadOnly()
    $user = New-LocalUser -Name $name -Password $password -AccountExpires (Get-Date).AddHours(2) -Description 'Disposable Avibe Cua Driver security CI fixture'
    $usersGroup = Get-LocalGroup -SID 'S-1-5-32-545'
    if (-not (Get-LocalGroupMember -Group $usersGroup | Where-Object { $_.SID -eq $user.SID })) { Add-LocalGroupMember -Group $usersGroup -Member $user }
    $memberships = @(Get-LocalGroup | Where-Object { @((Get-LocalGroupMember -Group $_ | Where-Object { $_.SID -eq $user.SID })).Count -gt 0 })
    if ($memberships.Count -ne 1 -or $memberships[0].SID.Value -ne 'S-1-5-32-545') { throw 'Disposable account must belong to Users only.' }

    Set-TestAccess $fixtureRoot $user.SID 'ReadAndExecute'
    Set-TestAccess $bin $user.SID 'ReadAndExecute'
    Set-TestAccess $temp $user.SID 'Modify'
    foreach ($package in $artifacts.Keys) {
        $artifact = [string]$artifacts[$package]
        $destination = Join-Path $bin (($package -replace '-', '_') + '-tests.exe')
        Copy-Item -LiteralPath $artifact -Destination $destination
        foreach ($dll in @(Get-ChildItem -LiteralPath (Split-Path $artifact) -Filter '*.dll' -File)) { Copy-Item -LiteralPath $dll.FullName -Destination $bin -Force }
        $provenance.test_binaries += [ordered]@{ package = $package; path = (Split-Path $destination -Leaf); sha256 = Sha256 $destination }
    }
    if ($usingExternalTargetDir -and $packages.Count -gt 0) {
        # Keep only third-party dependency crates in the shared Cargo target cache;
        # workspace crates must always compile fresh from the verified, patched source.
        $metadataRows = Invoke-CargoJson $workspace @('metadata', '--no-deps', '--locked', '--format-version', '1') 'workspace-metadata' $targetDir
        $workspaceMembers = @($metadataRows | ForEach-Object {
            if ($null -ne $_.PSObject.Properties['packages']) {
                @($_.packages | ForEach-Object { [string]$_.name })
            }
        } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
        if ($workspaceMembers.Count -eq 0) {
            throw 'Expected workspace member names from cargo metadata before cleaning cached target directory.'
        }
        $cleanArgs = [System.Collections.Generic.List[string]]::new()
        $cleanArgs.Add('clean')
        $cleanArgs.Add('--locked')
        foreach ($member in $workspaceMembers) {
            $cleanArgs.Add('-p')
            $cleanArgs.Add($member)
        }
        $null = Invoke-CargoJson $workspace ($cleanArgs.ToArray()) 'clean-workspace-artifacts' $targetDir
    }
    $provenance | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $provenancePath -Encoding UTF8

    $environment = @{
        GITHUB_ACTIONS = $env:GITHUB_ACTIONS
        RUNNER_ENVIRONMENT = $env:RUNNER_ENVIRONMENT
        RUNNER_OS = $env:RUNNER_OS
        AVIBE_TEST_EXPECTED_SID = $user.SID.Value
        AVIBE_LITERAL_TEST_DIR = $temp
        AVIBE_LITERAL_SENTINEL = 'synthetic-not-a-credential'
        CUA_LITERAL_SENTINEL = 'synthetic-not-a-credential'
        AVAULT_LITERAL_SENTINEL = 'synthetic-not-a-credential'
        CI_LITERAL_SENTINEL = 'synthetic-not-a-credential'
        TEMP = $temp
        TMP = $temp
        SystemRoot = $env:SystemRoot
        SystemDrive = $env:SystemDrive
        PATH = $env:PATH
    }

    if ($CaptureProductionDriver -or $SourceReleaseOnly) {
        if (-not (Test-Path -LiteralPath $captureScript -PathType Leaf)) {
            throw "Production metadata capture script is missing: $captureScript"
        }
        if ($ProductionBinaryPath) {
            $productionBinary = (Resolve-Path -LiteralPath $ProductionBinaryPath).Path
            if (-not (Test-Path -LiteralPath $productionBinary -PathType Leaf)) {
                throw "Provided production Cua Driver binary is missing: $ProductionBinaryPath"
            }
        } else {
            $productionTargetDir = Join-Path $sourceWork 'target'
            $productionRows = Invoke-CargoJson $workspace @(
                'build', '--locked', '--release', '-p', 'cua-driver', '--bin', 'cua-driver',
                '--target', 'x86_64-pc-windows-msvc', '--message-format=json'
            ) 'build-production' $productionTargetDir
            $productionBinary = Join-Path $productionTargetDir 'x86_64-pc-windows-msvc\release\cua-driver.exe'
            if (-not (Test-Path -LiteralPath $productionBinary -PathType Leaf)) {
                throw "Production Cua Driver build did not produce $productionBinary"
            }
        }
        $captureBinary = Join-Path $bin 'production-cua-driver.exe'
        Copy-Item -LiteralPath $productionBinary -Destination $captureBinary -Force
        $productionWork = Join-Path $temp 'production-capture'
        New-Item -ItemType Directory -Force -Path $productionWork | Out-Null
        $capturePsi = [Diagnostics.ProcessStartInfo]::new()
        $capturePsi.FileName = 'python'
        $capturePsi.WorkingDirectory = $bin
        $capturePsi.UseShellExecute = $false
        $capturePsi.CreateNoWindow = $true
        $capturePsi.LoadUserProfile = $true
        $capturePsi.UserName = $name
        $capturePsi.Domain = $env:COMPUTERNAME
        $capturePsi.Password = $password
        $capturePsi.RedirectStandardOutput = $true
        $capturePsi.RedirectStandardError = $true
        $capturePsi.Environment.Clear()
        foreach ($entry in $environment.GetEnumerator()) { $capturePsi.Environment[$entry.Key] = [string]$entry.Value }
        $capturePsi.Environment['PYTHONIOENCODING'] = 'utf-8'
        $capturePsi.Environment['PYTHONUTF8'] = '1'
        $capturePolicy = Join-Path $bin 'desktop-control-policy-windows.yaml'
        $captureSnapshot = Join-Path $bin 'desktop-control-tools-windows.json'
        Copy-Item -LiteralPath $desktopControlPolicy -Destination $capturePolicy -Force
        Copy-Item -LiteralPath $desktopControlSnapshot -Destination $captureSnapshot -Force
        $captureArgsPath = Join-Path $bin 'capture-args.json'
        # Pass metadata paths and patch hashes via a JSON file so CreateProcessWithLogonW
        # never exceeds Windows' 1,024-character lpCommandLine limit.
        [ordered]@{
            binary = $captureBinary
            output_dir = $productionWork
            source_commit = $provenance.source_commit
            patch_0001_sha256 = $provenance.patch_0001.sha256
            patch_0002_sha256 = $provenance.patch_0002.sha256
            patch_0007_sha256 = $provenance.patch_0007.sha256
            patch_0010_sha256 = $provenance.patch_0010.sha256
            patch_0013_sha256 = $provenance.patch_0013.sha256
            desktop_control_policy = $capturePolicy
            desktop_control_snapshot = $captureSnapshot
        } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $captureArgsPath -Encoding UTF8
        foreach ($argument in @(
            $captureScript,
            '--args-json', $captureArgsPath
        )) { $capturePsi.ArgumentList.Add([string]$argument) }
        $captureProcess = [Diagnostics.Process]::new()
        $captureProcess.StartInfo = $capturePsi
        if (-not $captureProcess.Start()) { throw 'Could not start ordinary-user production metadata capture.' }
        $captureStdoutTask = $captureProcess.StandardOutput.ReadToEndAsync()
        $captureStderrTask = $captureProcess.StandardError.ReadToEndAsync()
        if (-not $captureProcess.WaitForExit(180000)) {
            try { $captureProcess.Kill() } catch { }
            try { $captureProcess.WaitForExit(10000) } catch { }
            throw 'Ordinary-user production metadata capture exceeded 180 seconds.'
        }
        $captureStdout = $captureStdoutTask.GetAwaiter().GetResult()
        $captureStderr = $captureStderrTask.GetAwaiter().GetResult()
        Set-Content -LiteralPath (Join-Path $logs 'production-capture.stdout') -Value $captureStdout -Encoding UTF8
        Set-Content -LiteralPath (Join-Path $logs 'production-capture.stderr') -Value $captureStderr -Encoding UTF8
        if ($captureProcess.ExitCode -ne 0) {
            throw "Ordinary-user production metadata capture failed with exit $($captureProcess.ExitCode)."
        }
        try { $captureProcess.Dispose() } catch { }

        $productionEvidence = Join-Path $artifactRoot 'production'
        New-Item -ItemType Directory -Force -Path $productionEvidence | Out-Null
        foreach ($file in @(
            'capture.json', 'version.txt', 'version.stderr', 'dump-docs.raw.json',
            'dump-docs.json', 'dump-docs.stderr', 'tools-list.raw.jsonl',
            'tools-list.json', 'tools-list.stderr', 'desktop-control-wire.raw.json'
        )) {
            $path = Join-Path $productionWork $file
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
                throw "Production capture output is missing $file"
            }
            Copy-Item -LiteralPath $path -Destination (Join-Path $productionEvidence $file)
        }
        Copy-Item -LiteralPath $captureBinary -Destination (Join-Path $productionEvidence 'cua-driver.exe')
        Set-Content -LiteralPath (Join-Path $productionEvidence 'cua-driver.exe.sha256') -Value (Sha256 $captureBinary) -Encoding ASCII
        $provenance.production_binary_sha256 = Sha256 $captureBinary
        $provenance.production_capture = [ordered]@{
            binary_name = 'cua-driver.exe'
            tools_list = 'ordinary-user direct MCP tools/list'
            dump_docs = 'ordinary-user dump-docs --type mcp'
            desktop_actions = $false
            snapshot_edited_by_capture = $false
        }
        # Source-built PR CI only. Packaging passes an externally prepared
        # ProductionBinaryPath and retains its existing metadata-only contract.
        if (-not $ProductionBinaryPath) {
            . (Join-Path $PSScriptRoot 'windows-refusal-transport\run.ps1')
            $provenance.native_refusal_transport = Invoke-WindowsRefusalTransport `
                -Repo $repo -Binary $captureBinary -Bin $bin -Temp $temp -Logs $logs `
                -User $user -Password $password -Environment $environment
        }
    }

    foreach ($test in $tests) {
        $started = Get-Date
        $process = $null
        $stdout = ''
        $stderr = ''
        $status = 'missing'
        $failureMessage = 'Test process was not started.'
        try {
            $binary = Join-Path $bin (($test.Package -replace '-', '_') + '-tests.exe')
            $psi = [Diagnostics.ProcessStartInfo]::new()
            $psi.FileName = $binary
            $psi.WorkingDirectory = $bin
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.LoadUserProfile = $true
            $psi.UserName = $name
            $psi.Domain = $env:COMPUTERNAME
            $psi.Password = $password
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $psi.Environment.Clear()
            foreach ($entry in $environment.GetEnumerator()) { $psi.Environment[$entry.Key] = [string]$entry.Value }
            if ($test.Selector -like '*::policy_file_enforces_owner_dacl_revision_and_config_stamp') {
                $psi.Environment['AVIBE_TEST_STAMP_PYTHON'] = (Get-Command python -CommandType Application | Select-Object -First 1).Source
                $psi.Environment['AVIBE_TEST_STAMP_REPO'] = $repo
            }
            foreach ($argument in @('--exact', $test.Selector, '--nocapture')) { $psi.ArgumentList.Add($argument) }
            $process = [Diagnostics.Process]::new()
            $process.StartInfo = $psi
            if (-not $process.Start()) { throw "Could not start $($test.Selector)." }
            $recordedProcesses.Add($process)
            $stdoutTask = $process.StandardOutput.ReadToEndAsync()
            $stderrTask = $process.StandardError.ReadToEndAsync()
            if (-not $process.WaitForExit(180000)) {
                $process.Kill()
                $process.WaitForExit(10000)
                $stdout = $stdoutTask.GetAwaiter().GetResult()
                $stderr = $stderrTask.GetAwaiter().GetResult()
                $status = 'timeout'
                $failureMessage = 'Test exceeded the 180 second per-test limit.'
            } else {
                $stdout = $stdoutTask.GetAwaiter().GetResult()
                $stderr = $stderrTask.GetAwaiter().GetResult()
                if ($process.ExitCode -eq 0 -and $stdout -match 'test result:\s+ok\.\s+1 passed;\s+0 failed;\s+0 ignored;') {
                    $status = 'passed'
                    $failureMessage = ''
                } else {
                    $status = 'failed'
                    $failureMessage = "Expected exit 0 and exact 1 passed; 0 failed; 0 ignored; summary (exit $($process.ExitCode))."
                }
            }
        } catch {
            $status = 'missing'
            $failureMessage = $_.Exception.Message
        }
        $seconds = ((Get-Date) - $started).TotalSeconds
        $stdoutPath = Join-Path $testLogs (($test.Selector -replace '[^A-Za-z0-9_.-]', '_') + '.out')
        $stderrPath = Join-Path $testLogs (($test.Selector -replace '[^A-Za-z0-9_.-]', '_') + '.err')
        Set-Content -LiteralPath $stdoutPath -Value $stdout -Encoding UTF8
        Set-Content -LiteralPath $stderrPath -Value $stderr -Encoding UTF8
        Write-Junit $test $status $seconds $stdout $stderr $failureMessage
        $results.Add([pscustomobject]@{ Selector = $test.Selector; Status = $status; Seconds = $seconds; Failure = $failureMessage })
        Write-Output "[$status] $($test.Selector)"
    }
} catch {
    $fatal = $_
    Set-Content -LiteralPath (Join-Path $logs 'fatal.txt') -Value $_.Exception.ToString() -Encoding UTF8
    Write-Error -ErrorAction Continue "Windows Cua Driver setup/runner failed: $($_.Exception.Message)"
} finally {
    foreach ($process in @($recordedProcesses)) {
        try {
            if (-not $process.HasExited) {
                $process.Kill()
                if (-not $process.WaitForExit(10000)) { $cleanupFailures.Add("recorded test process $($process.Id) did not exit") }
            }
        } catch { $cleanupFailures.Add("test process cleanup: $($_.Exception.Message)") }
        try { $process.Dispose() } catch { $cleanupFailures.Add("test process dispose: $($_.Exception.Message)") }
    }
    if ($user) {
        try {
            $profile = $null
            $deadline = (Get-Date).AddSeconds(20)
            do {
                $profile = Get-CimInstance Win32_UserProfile -Filter "SID='$($user.SID.Value)'" -OperationTimeoutSec 10
                if (-not $profile -or -not $profile.Loaded) { break }
                Start-Sleep -Milliseconds 250
            } while ((Get-Date) -lt $deadline)
            if ($profile -and $profile.Loaded) { throw 'Disposable profile remained loaded.' }
            if ($profile) { $profile | Remove-CimInstance -OperationTimeoutSec 10 }
        } catch { $cleanupFailures.Add("profile cleanup: $($_.Exception.Message)") }
        try { Remove-LocalUser -SID $user.SID } catch { $cleanupFailures.Add("account cleanup: $($_.Exception.Message)") }
    }
    try { if ($password) { $password.Dispose() } } catch { $cleanupFailures.Add("SecureString cleanup: $($_.Exception.Message)") }
    foreach ($ownedPath in @(
        @{ Path = $sourceWork; Label = 'source-work' },
        @{ Path = $fixtureRoot; Label = 'fixture' },
        @{ Path = $helperPath; Label = 'Python helper' }
    )) {
        try { Remove-OwnedPath $ownedPath.Path $ownedPath.Label } catch { $cleanupFailures.Add("$($ownedPath.Label) cleanup: $($_.Exception.Message)") }
    }
    try { $provenance | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $provenancePath -Encoding UTF8 } catch { $cleanupFailures.Add("provenance write: $($_.Exception.Message)") }
}

foreach ($test in $tests) {
    $existing = @($results | Where-Object { $_.Selector -eq $test.Selector })
    if ($existing.Count -eq 0) {
        $message = if ($fatal) { 'Setup failed before this expected selector could execute.' } else { 'Expected selector produced no result record.' }
        Write-Junit $test 'missing' 0 '' '' $message
        $results.Add([pscustomobject]@{ Selector = $test.Selector; Status = 'missing'; Seconds = 0; Failure = $message })
    }
}
if (-not $SourceReleaseOnly) { Write-GuardJunit }
if ($ProductionEvidencePath) {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $ProductionEvidencePath
    New-Item -ItemType Directory -Force -Path $ProductionEvidencePath | Out-Null
    $productionDir = Join-Path $artifactRoot 'production'
    if (Test-Path -LiteralPath $productionDir -PathType Container) {
        Copy-Item -Recurse -Force -LiteralPath $productionDir -Destination $ProductionEvidencePath
    } elseif (-not $fatal) {
        throw "Expected production evidence directory is missing: $productionDir"
    }
    if (Test-Path -LiteralPath $provenancePath -PathType Leaf) {
        Copy-Item -Force -LiteralPath $provenancePath -Destination (Join-Path $ProductionEvidencePath 'provenance.json')
    }
    if (Test-Path -LiteralPath $logs -PathType Container) {
        Copy-Item -Recurse -Force -LiteralPath $logs -Destination (Join-Path $ProductionEvidencePath 'logs')
    }
    Get-ChildItem -LiteralPath $artifactRoot -Filter 'junit-*.xml' -File | Copy-Item -Destination $ProductionEvidencePath -Force
}
if ($fatal) {
    if ($cleanupFailures.Count) {
        throw "$($fatal.Exception.Message) (cleanup failures: $($cleanupFailures -join '; '))"
    }
    throw $fatal
}
if (-not $SourceReleaseOnly) { Verify-JunitEvidence }
if ($cleanupFailures.Count) { throw ($cleanupFailures -join '; ') }
$failedResults = @($results | Where-Object { $_.Status -ne 'passed' })
if ($failedResults.Count -ne 0) { throw 'One or more expected Windows Cua Driver tests failed, skipped, timed out, or were missing.' }
Write-Output "Windows Cua Driver source security tests passed; evidence is under $artifactRoot."
