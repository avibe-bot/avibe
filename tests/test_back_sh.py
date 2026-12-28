"""Unit tests for scripts/back.sh argument resolution, back.env validation, and --check guards."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_SRC = Path(__file__).resolve().parents[1] / "scripts" / "back.sh"

SAMPLE_ENV = """\
# Release pair for testing
TEAM_ID=68B2SQ6YK3

V1_LABEL=rc29
V1_TAG=gh-v3.2.15rc29
V1_DMG=Avibe_3.2.15-rc.29_aarch64-apple-darwin.dmg
V1_SHA256=d2920ca1b311597dffb586094f67fbf5fbbba8dbf6f86330ff0caefd675f72c5

V2_LABEL=rc30
V2_TAG=gh-v3.2.15rc30
V2_DMG=Avibe_3.2.15-rc.30_aarch64-apple-darwin.dmg
V2_SHA256=828a630dbb8e1d62e67927714af2bb71158b7469633b132734909ee70e12a3a0
"""


def _stage_script(tmp_path: Path, env_text: str | None = SAMPLE_ENV) -> Path:
    cache = tmp_path / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    script = cache / "back.sh"
    shutil.copy2(SCRIPT_SRC, script)
    script.chmod(0o755)
    if env_text is not None:
        (cache / "back.env").write_text(env_text, encoding="utf-8")
    return script


def _run_back(script: Path, *args: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "AVIBE_APP_DEST": str(tmp_path / "Applications" / "Avibe.app"),
        "AVIBE_PORT": "5999",
    }
    return subprocess.run(
        ["/bin/bash", str(script), *args],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash script")
def test_back_sh_syntax_and_usage(tmp_path: Path) -> None:
    syntax = subprocess.run(["/bin/bash", "-n", str(SCRIPT_SRC)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    script = _stage_script(tmp_path)
    missing_args = _run_back(script, tmp_path=tmp_path)
    assert missing_args.returncode == 2
    assert "Usage:" in missing_args.stderr

    one_arg = _run_back(script, "rc30", tmp_path=tmp_path)
    assert one_arg.returncode == 2

    bad_flag = _run_back(script, "--bogus", "rc30", "rc29", tmp_path=tmp_path)
    assert bad_flag.returncode == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash script")
def test_back_env_strict_parsing_rejects_shell_injection_and_bad_sha(tmp_path: Path) -> None:
    # Missing back.env fails cleanly.
    script_missing = _stage_script(tmp_path / "missing", env_text=None)
    res_missing = _run_back(script_missing, "--check", "rc30", "rc29", tmp_path=tmp_path / "missing")
    assert res_missing.returncode == 2
    assert "back.env not found" in res_missing.stderr

    # Shell metacharacters / command substitution are rejected without execution.
    marker = tmp_path / "pwned"
    evil_env = SAMPLE_ENV.replace("rc29", f"$(touch {marker})")
    script_evil = _stage_script(tmp_path / "evil", env_text=evil_env)
    res_evil = _run_back(script_evil, "--check", "rc30", "rc29", tmp_path=tmp_path / "evil")
    assert res_evil.returncode == 2
    assert not marker.exists()
    assert "Invalid line" in res_evil.stderr

    # Unknown key rejected.
    script_unk = _stage_script(tmp_path / "unk", env_text=SAMPLE_ENV + "EXTRA_KEY=foo\n")
    res_unk = _run_back(script_unk, "--check", "rc30", "rc29", tmp_path=tmp_path / "unk")
    assert res_unk.returncode == 2
    assert "Unknown key" in res_unk.stderr

    # Non-64-hex SHA-256 rejected.
    bad_sha_env = SAMPLE_ENV.replace(
        "d2920ca1b311597dffb586094f67fbf5fbbba8dbf6f86330ff0caefd675f72c5", "not-a-sha256"
    )
    script_sha = _stage_script(tmp_path / "sha", env_text=bad_sha_env)
    res_sha = _run_back(script_sha, "--check", "rc30", "rc29", tmp_path=tmp_path / "sha")
    assert res_sha.returncode == 2
    assert "Invalid SHA-256" in res_sha.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash script")
def test_back_sh_resolves_both_directions_and_stable_tags(tmp_path: Path) -> None:
    script = _stage_script(tmp_path)

    # Same release on both sides is rejected.
    same = _run_back(script, "--check", "rc30", "3.2.15rc30", tmp_path=tmp_path)
    assert same.returncode == 2
    assert "same release" in same.stderr

    # Unknown version is rejected.
    unknown = _run_back(script, "--check", "rc30", "rc99", tmp_path=tmp_path)
    assert unknown.returncode == 2
    assert "Unknown TO version" in unknown.stderr

    # Rollback direction (rc30 -> rc29) resolves target metadata and reports missing DMG cleanly.
    down = _run_back(script, "--check", "rc30", "rc29", tmp_path=tmp_path)
    assert down.returncode == 1
    assert "direction=rc30(3.2.15rc30) -> rc29(3.2.15rc29)" in down.stdout
    assert "target=gh-v3.2.15rc29 (3.2.15rc29, desktop=3.2.15-rc.29)" in down.stdout
    assert "dmg_check=MISSING" in down.stdout

    # Forward direction using full tag/version tokens (gh-v3.2.15rc29 -> 3.2.15-rc.30).
    up = _run_back(script, "--check", "gh-v3.2.15rc29", "3.2.15-rc.30", tmp_path=tmp_path)
    assert up.returncode == 1
    assert "direction=rc29(3.2.15rc29) -> rc30(3.2.15rc30)" in up.stdout
    assert "target=gh-v3.2.15rc30 (3.2.15rc30, desktop=3.2.15-rc.30)" in up.stdout
    assert "dmg_check=MISSING" in up.stdout

    # Corrupt staged DMG fails with SHA256_MISMATCH before mounting.
    (script.parent / "Avibe_3.2.15-rc.29_aarch64-apple-darwin.dmg").write_bytes(b"corrupt")
    bad_dmg = _run_back(script, "--check", "rc30", "rc29", tmp_path=tmp_path)
    assert bad_dmg.returncode == 1
    assert "dmg_check=SHA256_MISMATCH" in bad_dmg.stderr

    # Stable tag (no rc suffix) derives desktop == pkg version cleanly.
    stable_env = SAMPLE_ENV.replace("V2_LABEL=rc30", "V2_LABEL=stable").replace(
        "V2_TAG=gh-v3.2.15rc30", "V2_TAG=gh-v3.2.15"
    )
    script_stable = _stage_script(tmp_path / "stable", env_text=stable_env)
    to_stable = _run_back(script_stable, "--check", "rc29", "stable", tmp_path=tmp_path / "stable")
    assert to_stable.returncode == 1
    assert "target=gh-v3.2.15 (3.2.15, desktop=3.2.15)" in to_stable.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash script")
def test_back_sh_normalizes_relative_env_path(tmp_path: Path) -> None:
    script = _stage_script(tmp_path)
    custom_dir = tmp_path / "caller"
    custom_dir.mkdir()
    rel_env = custom_dir / "custom.env"
    rel_env.write_text(SAMPLE_ENV, encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "AVIBE_BACK_ENV": "custom.env",
        "AVIBE_APP_DEST": str(tmp_path / "Applications" / "Avibe.app"),
        "AVIBE_PORT": "5999",
    }
    res = subprocess.run(
        ["/bin/bash", str(script), "--check", "rc30", "rc29"],
        cwd=str(custom_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 1
    assert f"env_file={rel_env.resolve()}" in res.stdout
    assert "dmg_check=MISSING" in res.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash script")
def test_back_sh_legacy_home_fallback_and_port_resolution(tmp_path: Path) -> None:
    script = _stage_script(tmp_path)

    # Default port is 5123 when neither AVIBE_PORT nor config.json is set.
    home_default = tmp_path / "home-default"
    home_default.mkdir()
    res_default = subprocess.run(
        ["/bin/bash", str(script), "--check", "rc30", "rc29"],
        cwd="/",
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home_default),
            "AVIBE_APP_DEST": str(tmp_path / "Applications" / "Avibe.app"),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_default.returncode == 1
    assert "running_version=unreachable (port=5123)" in res_default.stdout

    # Legacy ~/.vibe_remote fallback + ui.setup_port from config.json when ~/.avibe is absent.
    home_legacy = tmp_path / "home-legacy"
    cfg_dir = home_legacy / ".vibe_remote" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text('{"ui": {"setup_port": 5998}}\n', encoding="utf-8")
    res_legacy = subprocess.run(
        ["/bin/bash", str(script), "--check", "rc30", "rc29"],
        cwd="/",
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home_legacy),
            "AVIBE_APP_DEST": str(tmp_path / "Applications" / "Avibe.app"),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_legacy.returncode == 1
    assert "(port=5998)" in res_legacy.stdout
