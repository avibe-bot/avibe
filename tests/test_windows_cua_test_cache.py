"""Contract tests for caching the Windows Cua Driver security-test Cargo target deps.

The release packaging workflow caches only third-party Cargo dependency output
under runner.temp (never inside desktop/ and never workspace crates) while
continuing to extract, verify, patch, recompile workspace crates fresh, and run
all 13 live ordinary-user security tests on every release.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_WORKFLOW = ROOT / ".github/workflows/desktop-package.yml"
MAINTENANCE_WORKFLOW = ROOT / ".github/workflows/desktop-cache-maintenance.yml"
RUNNER_SCRIPT = ROOT / "desktop/scripts/test-windows-driver-source.ps1"

EXPECTED_CACHE_PATHS = [
    "${{ runner.temp }}/cua-driver-test-target/debug/.fingerprint",
    "${{ runner.temp }}/cua-driver-test-target/debug/build",
    "${{ runner.temp }}/cua-driver-test-target/debug/deps",
]

EXPECTED_TEST_SELECTORS = [
    "tool::windows_launch_ownership_tests::missing_wrong_nonprocess_or_exited_evidence_never_registers",
    "tool::windows_launch_ownership_tests::failed_or_incomplete_attestation_never_registers",
    "tool::windows_launch_ownership_tests::original_handle_lives_across_attestation_and_later_reuse_is_refused",
    "tool::windows_launch_ownership_tests::retained_exited_process_is_not_registered_as_running",
    "tool::windows_launch_ownership_tests::original_handle_evidence_never_serializes",
    "tool::windows_launch_ownership_tests::registration_future_is_send",
    "security::tests::security_refusals_keep_their_identity_through_the_daemon_gate",
    "security::tests::refusal_normalization_preserves_other_results_and_existing_params",
    "literal_launch::native::tests::literal_native_canonicalizes_existing_regular_executable",
    "literal_launch::native::tests::literal_native_profile_environment_and_job_survival",
    "tools::impl_::literal_launch_callsite_tests::unsupported_routes_refuse_at_actual_launch_tool_before_native_effects",
    "tools::impl_::literal_launch_callsite_tests::literal_creation_is_not_advertised_as_idempotent",
    "tools::impl_::literal_launch_callsite_tests::owner_only_termination_matches_creation_time",
]


def _package_steps() -> list[dict]:
    document = yaml.safe_load(PACKAGE_WORKFLOW.read_text(encoding="utf-8"))
    return document["jobs"]["package"]["steps"]


def _step_by_name(steps: list[dict], name: str) -> dict:
    return next(item for item in steps if item.get("name") == name)


def test_windows_cua_test_cache_key_paths_and_ordering():
    """Exact-key restore/save binds toolchain + patches + scripts and stays outside desktop/."""
    steps = _package_steps()
    restore = _step_by_name(steps, "Restore Windows Cua Driver security-test Rust cache")
    discard = _step_by_name(steps, "Discard an inexact Windows Cua Driver security-test cache match")
    report = _step_by_name(steps, "Report build cache state")
    prepare = _step_by_name(steps, "Prepare and verify pinned Windows Cua Driver as ordinary user")
    save = _step_by_name(steps, "Save Windows Cua Driver security-test Rust cache")
    seal = _step_by_name(steps, "Seal generated Windows bundle inputs")
    driver_restore = _step_by_name(steps, "Restore prepared Windows Cua Driver")
    driver_save = _step_by_name(steps, "Save prepared Windows Cua Driver")

    assert steps.index(restore) + 1 == steps.index(discard)
    assert steps.index(discard) < steps.index(report) < steps.index(prepare) < steps.index(save) < steps.index(seal)

    assert restore["id"] == "windows-cua-driver-test-cache"
    assert restore["if"] == "runner.os == 'Windows'"
    assert restore["uses"] == driver_restore["uses"]
    assert save["uses"] == driver_save["uses"]
    assert "restore-keys" not in restore["with"]

    expected_key = (
        "cua-driver-test-target-${{ matrix.target }}-${{ steps.toolchain.outputs.rustc }}-"
        "${{ steps.toolchain.outputs.windows }}-"
        "${{ hashFiles('desktop/cua-driver/**', 'desktop/scripts/prepare-cua-driver.py', "
        "'desktop/scripts/test-windows-driver-source.ps1') }}"
    )
    assert restore["with"]["key"] == expected_key
    assert save["with"]["key"] == "${{ steps.windows-cua-driver-test-cache.outputs.cache-primary-key }}"
    assert save["if"] == (
        "runner.os == 'Windows' && !inputs.release_tag && env.DESKTOP_CACHE_WARMUP == 'true' "
        "&& steps.windows-cua-driver-test-cache.outputs.cache-hit != 'true'"
    )

    # Paths must match between restore and save, live under runner.temp (never desktop/),
    # and omit incremental/ so no incremental state is cached.
    restore_paths = [line.strip() for line in restore["with"]["path"].splitlines() if line.strip()]
    save_paths = [line.strip() for line in save["with"]["path"].splitlines() if line.strip()]
    assert restore_paths == EXPECTED_CACHE_PATHS
    assert save_paths == EXPECTED_CACHE_PATHS
    assert all(path.startswith("${{ runner.temp }}/") for path in restore_paths)
    assert all("desktop/" not in path and "incremental" not in path for path in restore_paths)

    # Key namespace must stay disjoint from the prepared driver prefix and be pruned on master.
    driver_prefix = driver_restore["with"]["key"].split("${{", 1)[0]
    test_prefix = restore["with"]["key"].split("${{", 1)[0]
    assert test_prefix != driver_prefix
    assert not test_prefix.startswith(f"{driver_prefix}x86_64-pc-windows-msvc-")
    maintenance = yaml.safe_load(MAINTENANCE_WORKFLOW.read_text(encoding="utf-8"))
    prune_run = maintenance["jobs"]["prune-desktop-caches"]["steps"][0]["run"]
    assert "cua-driver-test-target-x86_64-pc-windows-msvc-" in prune_run


def test_inexact_windows_cua_test_cache_match_is_discarded(tmp_path):
    """Any non-exact prefix match is deleted before test-windows-driver-source.ps1 runs."""
    steps = _package_steps()
    discard = _step_by_name(steps, "Discard an inexact Windows Cua Driver security-test cache match")
    assert discard["if"] == (
        "runner.os == 'Windows' && steps.windows-cua-driver-test-cache.outputs.cache-hit != 'true' "
        "&& steps.windows-cua-driver-test-cache.outputs.cache-matched-key != ''"
    )

    target_root = tmp_path / "cua-driver-test-target"
    for subdir in ("debug/.fingerprint", "debug/build", "debug/deps"):
        path = target_root / subdir
        path.mkdir(parents=True)
        (path / "stale").write_text("stale", encoding="utf-8")
    unrelated = tmp_path / "unrelated-keep.txt"
    unrelated.write_text("keep", encoding="utf-8")

    subprocess.run(
        ["bash", "-e", "-c", discard["run"]],
        cwd=tmp_path,
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        check=True,
        timeout=10,
    )
    assert not target_root.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"

    # Empty RUNNER_TEMP must fail closed rather than touching the root filesystem.
    missing_env = {key: value for key, value in os.environ.items() if key != "RUNNER_TEMP"}
    failed = subprocess.run(
        ["bash", "-e", "-c", discard["run"]],
        cwd=tmp_path,
        env=missing_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert failed.returncode != 0


def test_prepare_step_passes_runner_temp_target_dir_and_keeps_verification():
    """Packaging passes runner.temp CargoTargetDir while retaining live verification."""
    steps = _package_steps()
    prepare = _step_by_name(steps, "Prepare and verify pinned Windows Cua Driver as ordinary user")
    run = prepare["run"]
    assert "$testTargetDir = Join-Path $env:RUNNER_TEMP 'cua-driver-test-target'" in run
    assert "-File desktop/scripts/test-windows-driver-source.ps1" in run
    assert "-CaptureProductionDriver" in run
    assert "-ProductionBinaryPath (Resolve-Path -LiteralPath $driver).Path" in run
    assert "-ProductionEvidencePath $evidence" in run
    assert "-CargoTargetDir $testTargetDir" in run
    assert "generate-windows-cua-snapshot.py" in run
    assert "verify-driver-prepared" in run


def test_windows_driver_source_script_preserves_security_and_acl_boundaries():
    """Optional CargoTargetDir keeps all 13 live tests, strict ACL isolation, and workspace clean."""
    script = RUNNER_SCRIPT.read_text(encoding="utf-8")

    # Optional parameter exists and is rejected for SourceReleaseOnly.
    assert "[string] $CargoTargetDir" in script
    assert "$SourceReleaseOnly -and (" in script and "$usingExternalTargetDir" in script

    # External target dir must stay outside both the disposable artifact root and desktop/.
    assert "CargoTargetDir must stay outside the disposable artifact root." in script
    assert "CargoTargetDir must stay outside desktop/." in script

    # CARGO_TARGET_DIR is scoped to Invoke-CargoJson's ProcessStartInfo (not global process env)
    # and forces deterministic test-profile flags without debuginfo or incremental state.
    assert "$env:CARGO_TARGET_DIR =" not in script
    assert "$psi.Environment['CARGO_TARGET_DIR'] = $TargetDir" in script
    assert "$psi.Environment['CARGO_PROFILE_TEST_DEBUG'] = '0'" in script
    assert "$psi.Environment['CARGO_PROFILE_TEST_INCREMENTAL'] = 'false'" in script

    # Source-built release capture never uses the shared debug test target directory.
    assert "$productionTargetDir = Join-Path $sourceWork 'target'" in script

    # All 13 security test selectors remain intact.
    selectors = re.findall(r"Selector\s*=\s*'([^']+)'", script)
    assert selectors == EXPECTED_TEST_SELECTORS
    assert len(selectors) == 13

    # Strict ACLs apply only to fixtureRoot/bin/temp, never CargoTargetDir or targetDir.
    acl_targets = re.findall(r"Set-TestAccess\s+(\$\w+)", script)
    assert acl_targets == ["$fixtureRoot", "$bin", "$temp"]

    # Ordinary-user allowlist environment never exposes CARGO_TARGET_DIR.
    env_block = re.search(r"\$environment\s*=\s*@\{(.*?)\n\s*\}", script, re.S)
    assert env_block is not None
    assert "CARGO_TARGET_DIR" not in env_block.group(1)

    # Workspace members are cleaned from the shared target dir after binaries are copied to $bin.
    copy_pos = script.index("Copy-Item -LiteralPath $artifact -Destination $destination")
    clean_pos = script.index("clean-workspace-artifacts")
    assert copy_pos < clean_pos
    assert "'metadata', '--no-deps', '--locked', '--format-version', '1'" in script
    assert "$cleanArgs.Add('clean')" in script
    assert "$cleanArgs.Add('--locked')" in script

    # Top-level finally block cleans only disposable paths, never the external CargoTargetDir.
    finally_block = script[script.rindex("} finally {"):]
    assert "$CargoTargetDir" not in finally_block
    assert "$targetDir" not in finally_block


def test_cargo_target_dir_reuses_external_deps_and_rebuilds_workspace_across_guids(tmp_path):
    """Empirical Cargo check: cleaning workspace crates keeps external deps fresh across GUID dirs."""
    if not shutil.which("cargo"):
        pytest.skip("cargo required to verify target-dir reuse behavior")

    ext_dep = tmp_path / "ext-dep"
    (ext_dep / "src").mkdir(parents=True)
    (ext_dep / "Cargo.toml").write_text(
        '[package]\nname = "ext-dep"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (ext_dep / "src/lib.rs").write_text("pub fn boundary() -> u32 { 7 }\n", encoding="utf-8")

    def create_workspace(name: str, body: str) -> Path:
        ws = tmp_path / name
        (ws / "src").mkdir(parents=True)
        (ws / "Cargo.toml").write_text(
            '[package]\nname = "patched-crate"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\next-dep = {{ path = "{ext_dep.as_posix()}" }}\n',
            encoding="utf-8",
        )
        (ws / "src/lib.rs").write_text(body, encoding="utf-8")
        return ws

    ws1 = create_workspace("avibe-windows-driver-security-guid1", "#[test] fn t() { assert_eq!(ext_dep::boundary(), 7); }\n")
    ws2 = create_workspace("avibe-windows-driver-security-guid2", "#[test] fn t() { assert_eq!(ext_dep::boundary(), 7); }\n")
    target = tmp_path / "cua-driver-test-target"
    env = {
        **os.environ,
        "CARGO_HOME": str(tmp_path / "cargo-home"),
        "CARGO_TARGET_DIR": str(target),
        "CARGO_PROFILE_TEST_DEBUG": "0",
        "CARGO_PROFILE_TEST_INCREMENTAL": "false",
    }
    probe = subprocess.run(["cargo", "--version"], env=env, capture_output=True, text=True, timeout=15)
    if probe.returncode != 0:
        pytest.skip("cargo toolchain unavailable under isolated pytest HOME")

    def cargo(ws: Path, *args: str) -> str:
        result = subprocess.run(
            ["cargo", *args],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return result.stdout

    cargo(ws1, "generate-lockfile", "--offline")
    shutil.copy2(ws1 / "Cargo.lock", ws2 / "Cargo.lock")

    out1 = cargo(ws1, "test", "--locked", "--offline", "-p", "patched-crate", "--lib", "--no-run", "--message-format=json")
    rows1 = [json.loads(line) for line in out1.splitlines() if line.strip()]
    artifacts1 = {row["target"]["name"]: row["fresh"] for row in rows1 if row.get("reason") == "compiler-artifact"}
    assert artifacts1 == {"ext_dep": False, "patched_crate": False}

    # Clean workspace member and simulate actions/cache saving only debug/{.fingerprint,build,deps}.
    meta = json.loads(cargo(ws1, "metadata", "--no-deps", "--locked", "--format-version", "1"))
    members = [pkg["name"] for pkg in meta["packages"]]
    assert members == ["patched-crate"]
    clean_args = ["clean", "--locked", "--offline"]
    for member in members:
        clean_args.extend(["-p", member])
    cargo(ws1, *clean_args)
    assert not any(p.name.startswith("patched_crate") for p in (target / "debug/deps").iterdir())

    cached = tmp_path / "cached-snapshot"
    for subdir in ("debug/.fingerprint", "debug/build", "debug/deps"):
        src = target / subdir
        if src.exists():
            shutil.copytree(src, cached / subdir)
    shutil.rmtree(target)
    shutil.copytree(cached, target)

    # Fresh GUID workspace must reuse ext_dep (fresh=True) and recompile patched_crate (fresh=False).
    out2 = cargo(ws2, "test", "--locked", "--offline", "-p", "patched-crate", "--lib", "--no-run", "--message-format=json")
    rows2 = [json.loads(line) for line in out2.splitlines() if line.strip()]
    artifacts2 = {row["target"]["name"]: row["fresh"] for row in rows2 if row.get("reason") == "compiler-artifact"}
    assert artifacts2 == {"ext_dep": True, "patched_crate": False}
