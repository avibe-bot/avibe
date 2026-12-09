"""Behavioral and safety-invariant tests for Stage 1 release speedup (Wave 8 PR-2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _step(workflow_name: str, job_name: str, step_name: str) -> dict:
    workflow = yaml.safe_load((ROOT / ".github/workflows" / workflow_name).read_text(encoding="utf-8"))
    step, = [s for s in workflow["jobs"][job_name]["steps"] if s.get("name") == step_name]
    return step


def _fixture_git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        [
            "git", "-C", str(directory),
            "-c", "user.name=Release test",
            "-c", "user.email=release-test@example.invalid",
            "-c", "commit.gpgsign=false",
            *arguments,
        ],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout.strip()


@pytest.mark.parametrize("case", ["all-pass", "dist-fail", "unit-fail", "docker-fail", "dist-mutated"])
def test_release_ai_parallel_verification_step_runs_all_lanes_isolated_and_fails_closed(tmp_path: Path, case: str) -> None:
    """Execute the real release_ai.yml verification shell against isolated stubs."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _fixture_git(workspace, "init")

    test_files = [
        "tests/test_upgrade_flow.py",
        "tests/test_install_script.py",
        "tests/e2e/test_install_command.py",
    ]
    for rel in test_files:
        original = workspace / rel
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(f"# original {rel}\n", encoding="utf-8")
    _fixture_git(workspace, "add", ".")
    _fixture_git(workspace, "commit", "-m", "initial release source")

    overlay = workspace / "release-automation"
    for rel in test_files:
        overlaid = overlay / rel
        overlaid.parent.mkdir(parents=True, exist_ok=True)
        overlaid.write_text(f"# overlaid-from-workflow {rel}\n", encoding="utf-8")
    (overlay / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts/release_dist_manifest.py", overlay / "scripts/release_dist_manifest.py")
    (overlay / "tests").mkdir(parents=True, exist_ok=True)
    (overlay / "tests/test_distribution_artifacts.py").write_text("# contract\n", encoding="utf-8")

    records_dir = tmp_path / "records"
    records_dir.mkdir()
    (overlay / "scripts/verify_release_distributions.py").write_text(
        "import json, os, pathlib, sys\n"
        f"records = pathlib.Path({str(records_dir)!r})\n"
        "(records / 'dist.json').write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'wheel': os.environ.get('AVIBE_CORE_WHEEL'),\n"
        "    'sdist': os.environ.get('AVIBE_CORE_SDIST'),\n"
        "    'tmpdir': os.environ.get('TMPDIR'),\n"
        "}))\n"
        f"if {case == 'dist-mutated'!r}:\n"
        "    pathlib.Path('dist/avibe_os-3.2.12rc11-py3-none-any.whl').write_bytes(b'tampered')\n"
        f"sys.exit({17 if case == 'dist-fail' else 0})\n",
        encoding="utf-8",
    )

    dist = workspace / "dist"
    dist.mkdir()
    (dist / "avibe_os-3.2.12rc11-py3-none-any.whl").write_bytes(b"real wheel bytes")
    (dist / "avibe_os-3.2.12rc11.tar.gz").write_bytes(b"real sdist bytes")

    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "python").symlink_to(sys.executable)
    docker = binaries / "docker"
    docker.write_text("#!/bin/sh\ntest \"$1\" = info\n", encoding="utf-8")
    docker.chmod(0o755)

    pytest_stub = binaries / "pytest"
    pytest_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "argv = sys.argv[1:]\n"
        "is_docker = any('test_install_command.py' in arg for arg in argv)\n"
        "lane = 'docker' if is_docker else 'unit'\n"
        "for arg in argv:\n"
        "    if arg.startswith('tests/'):\n"
        "        assert pathlib.Path(arg).read_text().startswith('# overlaid-from-workflow '), arg\n"
        "basetemp = argv[argv.index('--basetemp') + 1]\n"
        "cache_arg = argv[argv.index('-o') + 1]\n"
        f"records = pathlib.Path({str(records_dir)!r})\n"
        "(records / f'{lane}.json').write_text(json.dumps({\n"
        "    'argv': argv,\n"
        "    'wheel': os.environ.get('VIBE_INSTALL_TEST_WHEEL'),\n"
        "    'tmpdir': os.environ.get('TMPDIR'),\n"
        "    'basetemp': basetemp,\n"
        "    'cache': cache_arg,\n"
        "}))\n"
        f"if (lane == 'unit' and {case == 'unit-fail'!r}) or (lane == 'docker' and {case == 'docker-fail'!r}):\n"
        "    print(f'failing {lane}')\n"
        "    sys.exit(23)\n"
        "print(f'passed {lane}')\n",
        encoding="utf-8",
    )
    pytest_stub.chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    command = _step("release_ai.yml", "build-assets", "Verify built distribution contracts and release regressions")["run"]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", command],
        cwd=workspace,
        env={
            **os.environ,
            "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(runner_temp),
        },
        capture_output=True, text=True, timeout=30,
    )

    if case == "all-pass":
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0, result.stdout + result.stderr

    # Every lane ran with distinct TMPDIR, and pytest lanes got distinct basetemp/cache dirs.
    dist_rec = json.loads((records_dir / "dist.json").read_text())
    unit_rec = json.loads((records_dir / "unit.json").read_text())
    docker_rec = json.loads((records_dir / "docker.json").read_text())
    assert len({dist_rec["tmpdir"], unit_rec["tmpdir"], docker_rec["tmpdir"]}) == 3
    assert unit_rec["basetemp"] != docker_rec["basetemp"]
    assert unit_rec["cache"] != docker_rec["cache"]
    assert dist_rec["wheel"] == unit_rec["wheel"] == docker_rec["wheel"] == "dist/avibe_os-3.2.12rc11-py3-none-any.whl"
    assert dist_rec["sdist"] == "dist/avibe_os-3.2.12rc11.tar.gz"
    assert dist_rec["argv"] == ["release-automation/tests/test_distribution_artifacts.py"]

    # Overlaid test files must ALWAYS be restored to original release source, even on failure.
    for rel in test_files:
        assert (workspace / rel).read_text(encoding="utf-8") == f"# original {rel}\n"
    assert not list(runner_temp.glob("release-verify-lanes.*"))


def test_predecessor_shell_parallel_isolation_and_hardlink_size_invariants(tmp_path: Path) -> None:
    """Guard security/isolation boundaries and hardlink-deduplicated sizing in the shell launcher."""
    script_path = ROOT / "scripts/run_sqlite_predecessor_contract.sh"
    text = script_path.read_text(encoding="utf-8")

    # Shell syntax must be valid.
    subprocess.run(["bash", "-n", str(script_path)], check=True, capture_output=True, text=True)

    # Credential-stripping --check-env negative control must still fail closed on planted tokens.
    clean = subprocess.run(
        ["env", "-i", f"PATH={os.environ['PATH']}", "bash", "--noprofile", "--norc", str(script_path), "--check-env"],
        capture_output=True, text=True, timeout=10,
    )
    assert clean.returncode == 0, clean.stderr
    leaked = subprocess.run(
        ["env", "-i", f"PATH={os.environ['PATH']}", "GH_TOKEN=planted", "bash", "--noprofile", "--norc", str(script_path), "--check-env"],
        capture_output=True, text=True, timeout=10,
    )
    assert leaked.returncode != 0

    # Security boundaries must remain intact in the launcher.
    assert "unshare --mount --propagation private --pid" in text
    assert "--net" in text and "ip link set lo up" in text
    assert 'rb "${volume%/*}/final/work" /proof/work' in text
    assert 'rb "$source" /src' in text
    assert "--no-new-privs" in text
    assert "cp -a --reflink=never --sparse=never" in text
    assert text.index('wait "$compact_pid"') < text.index("scripts.sqlite_compact_roundtrip")
    assert text.index("scripts.sqlite_compact_roundtrip") < text.index("activate_build(facts)")

    # Execute the exact embedded hardlink-deduplicated size calculator on a real directory.
    match = re.search(r"size=\$\(\$python -IB - \"\$bootstrap\" <<'PY'\n(.*?)\nPY\n\)", text, re.S)
    assert match is not None
    snippet = match.group(1)

    bootstrap = tmp_path / "bootstrap"
    work = bootstrap / "work"
    work.mkdir(parents=True)
    main_db = work / "main.sqlite"
    main_db.write_bytes(b"m" * (2 * 1024 * 1024))
    shared = work / "venv1" / "big.bin"
    shared.parent.mkdir()
    shared.write_bytes(b"x" * (4 * 1024 * 1024))
    for idx in (2, 3, 4):
        dup = work / f"venv{idx}" / "big.bin"
        dup.parent.mkdir()
        os.link(shared, dup)
    allocated_main = main_db.lstat().st_blocks * 512
    (work / "bootstrap.json").write_text(json.dumps({
        "allocated_main": allocated_main,
        "seed": {"floor": 256 * 1024 * 1024},
    }))
    sized = subprocess.run([sys.executable, "-IB", "-c", snippet, str(bootstrap)], check=True, capture_output=True, text=True)
    # 2 MiB main + 4 MiB deduplicated shared (NOT 16 MiB!) + 256 MiB floor + 256 MiB buffer = ~518 MiB.
    mib = int(sized.stdout.strip())
    assert 515 <= mib <= 525, mib
