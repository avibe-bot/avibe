"""Contract and behavioral tests for caching Windows Cua Driver security-test Cargo deps.

The release packaging workflow caches only third-party Cargo dependency output
under runner.temp (never inside desktop/ and never workspace crates) while
continuing to extract, verify, patch, recompile workspace crates fresh, and run
all 13 live ordinary-user security tests on every release.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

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


def _package_steps() -> list[dict]:
    document = yaml.safe_load(PACKAGE_WORKFLOW.read_text(encoding="utf-8"))
    return document["jobs"]["package"]["steps"]


def _step_by_name(steps: list[dict], name: str) -> dict:
    return next(item for item in steps if item.get("name") == name)


def _write_cli_shim(bin_dir: Path, name: str, python_body: str) -> None:
    """Create a cross-platform test-only executable shim in bin_dir."""
    script_path = bin_dir / f"{name}_impl.py"
    script_path.write_text(python_body, encoding="utf-8")
    if os.name == "nt":
        shim = bin_dir / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" "{script_path}" %*\r\n', encoding="utf-8")
    else:
        shim = bin_dir / name
        shim.write_text(f"#!/bin/sh\nexec \"{sys.executable}\" \"{script_path}\" \"$@\"\n", encoding="utf-8")
        shim.chmod(0o755)


def _stage_hermetic_runner_repo(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Copy test-windows-driver-source.ps1 into a disposable repo tree with fake git/python/cargo."""
    repo = tmp_path / "repo"
    scripts_dir = repo / "desktop/scripts"
    patches_dir = repo / "desktop/cua-driver/patches"
    scripts_dir.mkdir(parents=True)
    patches_dir.mkdir(parents=True)

    runner_copy = scripts_dir / "test-windows-driver-source.ps1"
    shutil.copy2(RUNNER_SCRIPT, runner_copy)
    (scripts_dir / "prepare-cua-driver.py").write_text("# test stub\n", encoding="utf-8")
    (repo / "desktop/cua-driver/sources.json").write_text("{}", encoding="utf-8")
    (patches_dir / "0001-macos-raw-single-click.patch").write_text("patch1\n", encoding="utf-8")
    (patches_dir / "0002-windows-security-boundary.patch").write_text("patch2\n", encoding="utf-8")
    (patches_dir / "0007-windows-desktop-control.patch").write_text("patch7\n", encoding="utf-8")
    (patches_dir / "0010-windows-window-capture.patch").write_text("patch10\n", encoding="utf-8")
    (patches_dir / "0013-windows-desktop-observe-stability.patch").write_text("patch13\n", encoding="utf-8")
    (patches_dir / "test-literal-report.patch").write_text("fixture patch\n", encoding="utf-8")
    dc_dir = repo / "desktop/cua-driver/desktop-control"
    dc_dir.mkdir(parents=True)
    (dc_dir / "policy-windows.yaml").write_text("allow:\n  tools: []\n", encoding="utf-8")
    (dc_dir / "tools-windows-v0.31.0.json").write_text('{"tools":[]}\n', encoding="utf-8")

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    cargo_log = tmp_path / "cargo-calls.jsonl"

    _write_cli_shim(bin_dir, "git", "print('a' * 40)\n")
    _write_cli_shim(
        bin_dir,
        "python",
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "dest = Path(sys.argv[9])\n"
        "source_root = dest / 'cua-fixture'\n"
        "(source_root / 'libs' / 'cua-driver' / 'rust').mkdir(parents=True, exist_ok=True)\n"
        "if os.name != 'nt':\n"
        "    (source_root / 'libs\\\\cua-driver\\\\rust').mkdir(parents=True, exist_ok=True)\n"
        "print(json.dumps({\n"
        "    'source_archive_sha256': '1' * 64,\n"
        "    'patch_0001_sha256': '2' * 64,\n"
        "    'patch_0002_sha256': '3' * 64,\n"
        "    'patch_0007_sha256': '4' * 64,\n"
        "    'patch_0010_sha256': '5' * 64,\n"
        "    'patch_0013_sha256': '6' * 64,\n"
        "    'source_root': str(source_root),\n"
        "}, separators=(',', ':')))\n",
    )
    _write_cli_shim(
        bin_dir,
        "cargo",
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "record = {\n"
        "    'args': args,\n"
        "    'CARGO_TARGET_DIR': os.environ.get('CARGO_TARGET_DIR'),\n"
        "    'CARGO_PROFILE_TEST_DEBUG': os.environ.get('CARGO_PROFILE_TEST_DEBUG'),\n"
        "    'CARGO_PROFILE_TEST_INCREMENTAL': os.environ.get('CARGO_PROFILE_TEST_INCREMENTAL'),\n"
        "}\n"
        "with Path(os.environ['FAKE_CARGO_LOG']).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(record) + '\\n')\n"
        "if args and args[0] == 'test':\n"
        "    pkgs = [args[i + 1] for i, flag in enumerate(args[:-1]) if flag == '-p']\n"
        "    deps = Path(os.environ['CARGO_TARGET_DIR']) / 'debug' / 'deps'\n"
        "    deps.mkdir(parents=True, exist_ok=True)\n"
        "    for pkg in pkgs:\n"
        "        target_name = pkg.replace('-', '_')\n"
        "        print(json.dumps({\n"
        "            'reason': 'compiler-artifact',\n"
        "            'target': {'name': target_name, 'kind': ['lib']},\n"
        "            'profile': {'test': False},\n"
        "            'executable': None,\n"
        "        }))\n"
        "        exe = deps / f'{target_name}-fake.exe'\n"
        "        exe.write_bytes(b'fake-test-binary')\n"
        "        print(json.dumps({\n"
        "            'reason': 'compiler-artifact',\n"
        "            'target': {'name': target_name, 'kind': ['lib']},\n"
        "            'profile': {'test': True},\n"
        "            'executable': str(exe),\n"
        "        }))\n",
    )
    return repo, runner_copy, bin_dir, cargo_log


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


def test_prepare_step_passes_runner_temp_target_dir_to_runner(tmp_path):
    """Executing the packaging step forwards runner.temp CargoTargetDir alongside live verification flags."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required to execute the Windows driver preparation step")

    target = "x86_64-pc-windows-msvc"
    driver = tmp_path / f"desktop/src-tauri/binaries/cua-driver-{target}.exe"
    driver.parent.mkdir(parents=True)
    driver.write_bytes(b"inert prepared driver")
    driver.with_suffix(".exe.provenance.json").write_text("{}", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    (runner_temp / "avibe-windows-driver-package-evidence").mkdir(parents=True)
    snapshot = tmp_path / "desktop/cua-driver/tools-windows-v0.31.0.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("{}", encoding="utf-8")
    shutil.copyfile(snapshot, runner_temp / "tools-windows-v0.31.0.captured.json")
    pwsh_args_file = tmp_path / "pwsh-args.json"
    output = tmp_path / "outputs"
    output.touch()

    stubs = (
        f"$recordedPwshArgs = '{pwsh_args_file}'\n"
        "function pwsh {\n"
        "    ConvertTo-Json -InputObject @($args) -Compress | Set-Content -LiteralPath $recordedPwshArgs -Encoding UTF8\n"
        "    $global:LASTEXITCODE = 0\n"
        "}\n"
        "function python { $global:LASTEXITCODE = 0 }\n"
    )
    prepare = _step_by_name(_package_steps(), "Prepare and verify pinned Windows Cua Driver as ordinary user")
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", stubs + prepare["run"].replace("${{ matrix.target }}", target)],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    invoked = json.loads(pwsh_args_file.read_text(encoding="utf-8"))
    assert invoked[invoked.index("-File") + 1] == "desktop/scripts/test-windows-driver-source.ps1"
    assert "-CaptureProductionDriver" in invoked
    assert Path(invoked[invoked.index("-ProductionBinaryPath") + 1]).resolve() == driver.resolve()
    assert Path(invoked[invoked.index("-ProductionEvidencePath") + 1]) == runner_temp / "avibe-windows-driver-package-evidence"
    passed_target = Path(invoked[invoked.index("-CargoTargetDir") + 1])
    assert passed_target == runner_temp / "cua-driver-test-target"
    assert not passed_target.is_relative_to(tmp_path / "desktop")


def test_windows_driver_source_rejects_invalid_cargo_target_dir(tmp_path):
    """Runner rejects SourceReleaseOnly + CargoTargetDir and rejects targets inside desktop/."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required to execute test-windows-driver-source.ps1")

    repo, runner_copy, bin_dir, cargo_log = _stage_hermetic_runner_repo(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()

    # 1. SourceReleaseOnly + CargoTargetDir must fail immediately.
    conflict = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner_copy),
            "-SourceReleaseOnly",
            "-CargoTargetDir",
            str(runner_temp / "ext-target"),
        ],
        cwd=repo,
        env={**os.environ, "POWERSHELL_TELEMETRY_OPTOUT": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert conflict.returncode != 0
    assert "SourceReleaseOnly" in (conflict.stdout + conflict.stderr)

    # 2. CargoTargetDir inside desktop/ must fail before creating the directory.
    forbidden = repo / "desktop/forbidden-target-cache"
    inside_desktop = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner_copy),
            "-CargoTargetDir",
            str(forbidden),
        ],
        cwd=repo,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "GITHUB_ACTIONS": "true",
            "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_OS": "Windows",
            "RUNNER_TEMP": str(runner_temp),
            "FAKE_CARGO_LOG": str(cargo_log),
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert inside_desktop.returncode != 0
    combined_output = inside_desktop.stdout + inside_desktop.stderr
    assert "CargoTargetDir must stay outside desktop/." in combined_output
    assert "Per-test JUnit is not a zero-failure, zero-skip result" not in combined_output
    artifact_roots = list(runner_temp.glob("avibe-windows-driver-security-*"))
    assert len(artifact_roots) == 1
    fatal_text = (artifact_roots[0] / "logs/fatal.txt").read_text(encoding="utf-8")
    assert "CargoTargetDir must stay outside desktop/." in fatal_text
    assert not forbidden.exists()
    assert not cargo_log.exists()


@pytest.mark.parametrize("use_external_target", [True, False])
def test_windows_driver_source_scopes_cargo_env_and_preserves_external_target_dir(tmp_path, use_external_target):
    """Behaviorally verifies unified cargo test invocation, subprocess env, and finally cleanup."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required to execute test-windows-driver-source.ps1")

    repo, runner_copy, bin_dir, cargo_log = _stage_hermetic_runner_repo(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    external_target = runner_temp / "cua-driver-test-target"
    probe_out = tmp_path / "probe-out.json"

    invoke_args = f"-CargoTargetDir '{external_target}'" if use_external_target else ""
    wrapper = (
        "$ErrorActionPreference = 'Stop'\n"
        "function New-LocalUser { throw 'TEST_STOP_BEFORE_LOCAL_USER' }\n"
        "$caught = ''\n"
        f"try {{ & '{runner_copy}' {invoke_args} }} catch {{ $caught = $_.Exception.Message }}\n"
        "[ordered]@{\n"
        "    caught = $caught\n"
        "    parent_cargo_target_dir = $env:CARGO_TARGET_DIR\n"
        f"}} | ConvertTo-Json -Compress | Set-Content -LiteralPath '{probe_out}' -Encoding UTF8\n"
    )
    clean_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Windows",
        "RUNNER_TEMP": str(runner_temp),
        "FAKE_CARGO_LOG": str(cargo_log),
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
    }
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", wrapper],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    probe = json.loads(probe_out.read_text(encoding="utf-8"))
    assert probe["caught"]
    assert not probe["parent_cargo_target_dir"]

    calls = [json.loads(line) for line in cargo_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(calls) == 1
    assert calls[0]["args"] == [
        "test",
        "--locked",
        "-p",
        "cua-driver-core",
        "-p",
        "platform-windows",
        "--lib",
        "--no-run",
        "--message-format=json",
    ]
    artifact_roots = list(runner_temp.glob("avibe-windows-driver-security-*"))
    assert len(artifact_roots) == 1
    artifact_root = artifact_roots[0]
    fatal_text = (artifact_root / "logs/fatal.txt").read_text(encoding="utf-8")
    assert "TEST_STOP_BEFORE_LOCAL_USER" in fatal_text
    build_stdout = (artifact_root / "logs/build-security-tests.stdout").read_text(encoding="utf-8")
    assert "cua_driver_core-fake.exe" in build_stdout
    assert "platform_windows-fake.exe" in build_stdout
    assert not (artifact_root / "source-work").exists()
    assert not (artifact_root / "fixture").exists()

    if use_external_target:
        assert external_target.is_dir()
        assert (external_target / "debug/deps/cua_driver_core-fake.exe").is_file()
        assert (external_target / "debug/deps/platform_windows-fake.exe").is_file()
        assert Path(calls[0]["CARGO_TARGET_DIR"]).resolve() == external_target.resolve()
        assert calls[0]["CARGO_PROFILE_TEST_DEBUG"] == "0"
        assert calls[0]["CARGO_PROFILE_TEST_INCREMENTAL"] == "false"
    else:
        used_target = Path(calls[0]["CARGO_TARGET_DIR"])
        assert used_target.is_relative_to(artifact_root / "source-work")
        assert not used_target.exists()
        assert calls[0]["CARGO_PROFILE_TEST_DEBUG"] is None
        assert calls[0]["CARGO_PROFILE_TEST_INCREMENTAL"] is None


def test_windows_driver_source_release_only_skips_security_test_cargo_build(tmp_path):
    """SourceReleaseOnly must leave packages empty and skip the unified cargo test build."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required to execute test-windows-driver-source.ps1")

    repo, runner_copy, bin_dir, cargo_log = _stage_hermetic_runner_repo(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    probe_out = tmp_path / "probe-out.json"

    wrapper = (
        "$ErrorActionPreference = 'Stop'\n"
        "function New-LocalUser { throw 'TEST_STOP_BEFORE_LOCAL_USER' }\n"
        "$caught = ''\n"
        f"try {{ & '{runner_copy}' -SourceReleaseOnly }} catch {{ $caught = $_.Exception.Message }}\n"
        "[ordered]@{\n"
        "    caught = $caught\n"
        f"}} | ConvertTo-Json -Compress | Set-Content -LiteralPath '{probe_out}' -Encoding UTF8\n"
    )
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", wrapper],
        cwd=repo,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "GITHUB_ACTIONS": "true",
            "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_OS": "Windows",
            "RUNNER_TEMP": str(runner_temp),
            "FAKE_CARGO_LOG": str(cargo_log),
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    probe = json.loads(probe_out.read_text(encoding="utf-8"))
    assert probe["caught"]
    artifact_roots = list(runner_temp.glob("avibe-windows-driver-security-*"))
    assert len(artifact_roots) == 1
    fatal_text = (artifact_roots[0] / "logs/fatal.txt").read_text(encoding="utf-8")
    assert "TEST_STOP_BEFORE_LOCAL_USER" in fatal_text
    assert not cargo_log.exists()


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
