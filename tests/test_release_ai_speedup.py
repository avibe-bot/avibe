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


@pytest.mark.skipif(os.name == "nt", reason="requires Bash and POSIX directory modes")
@pytest.mark.parametrize(("verify_status", "rm_status"), [(0, 0), (0, 74), (23, 74)])
def test_verify_lane_cleanup_preserves_the_primary_status(tmp_path: Path, verify_status: int, rm_status: int) -> None:
    command = _step("release_ai.yml", "build-assets", "Verify built distribution contracts and release regressions")["run"]
    cleanup = re.search(r"^cleanup_verify_lanes\(\) \{.*?^\}\ntrap [^\n]+ EXIT$", command, re.M | re.S)
    assert cleanup is not None
    lanes = tmp_path / "lanes"
    readonly = lanes / "unit/pytest/uv-bin"
    readonly.mkdir(parents=True)
    (readonly / "uv").touch()
    readonly.chmod(0o555)
    # The full-step test below checks the real checkout. Here force a distinct
    # removal error to tell it apart from the original verification failure.
    script = "set -euo pipefail\ngit() { :; }\n" + cleanup[0] + "\n"
    if rm_status:
        script += f"rm() {{ echo 'removal failed' >&2; return {rm_status}; }}\n"
    if verify_status:
        script += f"echo 'unit lane failed'; exit {verify_status}"
    else:
        script += command[command.rindex("\ncleanup_verify_lanes\n"):]
    try:
        result = subprocess.run(
            ["bash", "-c", script], cwd=tmp_path, env={"PATH": os.environ["PATH"], "lanes": str(lanes)},
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == (verify_status or rm_status), result.stderr
        assert lanes.exists() == bool(rm_status)
        if rm_status:
            assert "removal failed" in result.stderr
        if verify_status:
            assert "unit lane failed" in result.stdout
    finally:
        if readonly.exists():
            readonly.chmod(0o755)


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


@pytest.mark.parametrize("outcome", ["both-pass", "exercise-fail", "compact-fail"])
def test_predecessor_shell_executes_parallel_phases_waits_for_both_and_fails_closed(
    tmp_path: Path, outcome: str,
) -> None:
    """Hermetically execute the real launcher flow to verify parallel isolation, sizing, and fail-closed ordering."""
    script_path = ROOT / "scripts/run_sqlite_predecessor_contract.sh"
    raw = script_path.read_text(encoding="utf-8")

    # 1. Validate real script syntax and unmodified --check-env credential boundary.
    subprocess.run(["bash", "-n", str(script_path)], check=True, capture_output=True, text=True)
    clean = subprocess.run(
        ["env", "-i", f"PATH={os.environ['PATH']}", "bash", "--noprofile", "--norc", str(script_path), "--check-env"],
        capture_output=True, text=True, timeout=10,
    )
    assert clean.returncode == 0, clean.stderr
    for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'ACTIONS_RUNTIME_TOKEN', 'AVIBE_SQLITE_RELEASES_TOKEN'):
        leaked = subprocess.run(
            ['env', '-i', f"PATH={os.environ['PATH']}", f'{name}=planted', 'bash', '--noprofile', '--norc',
             str(script_path), '--check-env'], capture_output=True, text=True, timeout=10,
        )
        assert leaked.returncode != 0 and 'planted' not in leaked.stderr

    # 2. Execute the launcher's orchestration in a hermetic workspace where only
    #    root/ext4/GNU-utility boundaries are stubbed.
    workspace = tmp_path / "repo"
    (workspace / "scripts").mkdir(parents=True)
    events_log = tmp_path / "events.jsonl"
    bins = tmp_path / "bin"
    bins.mkdir()

    # Point only hardcoded /usr/bin/sudo and bare system_path lookups at our hermetic stubs.
    stub_path = f"{bins}:/usr/sbin:/usr/bin:/sbin:/bin"
    launcher_copy = workspace / "scripts/run_sqlite_predecessor_contract.sh"
    launcher_copy.write_text(
        raw.replace("local system_path=/usr/sbin:/usr/bin:/sbin:/bin", f"local system_path={stub_path}")
           .replace("/usr/bin/sudo", str(bins / "sudo"))
           .replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin mkfs.ext4", f"PATH={stub_path} mkfs.ext4")
           .replace("PATH=/usr/bin:/bin \"$python\"", f"PATH={stub_path} \"$python\""),
        encoding="utf-8",
    )
    launcher_copy.chmod(0o755)

    def write_stub(name: str, body: str) -> None:
        path = bins / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    write_stub("uname", "#!/bin/sh\necho Linux\n")
    write_stub("uv", "#!/bin/sh\nexit 0\n")
    write_stub("df", "#!/bin/sh\nprintf 'Filesystem 1048576-blocks Used Available Capacity Mounted\\n/dev/disk 65536 1024 64512 2%% /\\n'\n")
    write_stub("fallocate", "#!/bin/sh\ntouch \"$3\"\n")
    write_stub("stat", "#!/bin/sh\necho 99999999\n")
    write_stub("mkfs.ext4", "#!/bin/sh\nexit 0\n")
    write_stub("mountpoint", "#!/bin/sh\nexit 0\n")
    write_stub("git", "#!/bin/sh\necho 0123456789abcdef0123456789abcdef01234567\n")
    write_stub(
        "cp",
        f"#!{sys.executable}\n"
        "import json, pathlib, shutil, sys\n"
        "args = [a for a in sys.argv[1:] if a != '--' and not a.startswith('-')]\n"
        f"with open({str(events_log)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'event': 'cp', 'flags': [a for a in sys.argv[1:] if a.startswith('-')]}) + '\\n')\n"
        "src, dst = pathlib.Path(args[0]), pathlib.Path(args[1])\n"
        "if src.is_dir():\n"
        "    shutil.copytree(src, dst, symlinks=True)\n"
        "else:\n"
        "    shutil.copy2(src, dst)\n",
    )
    write_stub(
        "python",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['-SB', '-m'] and argv[2] == 'scripts.sqlite_compact_roundtrip':\n"
        f"    with open({str(events_log)!r}, 'a') as f:\n"
        "        f.write(json.dumps({'event': 'roundtrip_check', 'receipt': argv[3], 'exists': pathlib.Path(argv[3]).is_file()}) + '\\n')\n"
        "    sys.exit(0)\n"
        "if argv[:2] == ['-B', '-'] and len(argv) >= 3 and argv[2].endswith('verified.json'):\n"
        f"    with open({str(events_log)!r}, 'a') as f:\n"
        "        f.write(json.dumps({'event': 'activate', 'verified': argv[2], 'exists': pathlib.Path(argv[2]).is_file()}) + '\\n')\n"
        "    sys.exit(0)\n"
        f"os.execv({sys.executable!r}, [{sys.executable!r}, *argv])\n",
    )
    write_stub(
        "sudo",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys, time\n"
        "argv = sys.argv[1:]\n"
        "if '--' in argv:\n"
        "    argv = argv[argv.index('--') + 1:]\n"
        "# Strip inner `/usr/bin/env -i PATH=...` wrapper from priv()\n"
        "if argv and argv[0].endswith('/env'):\n"
        "    idx = 1\n"
        "    while idx < len(argv) and (argv[idx].startswith('-') or '=' in argv[idx]):\n"
        "        idx += 1\n"
        "    argv = argv[idx:]\n"
        f"log = pathlib.Path({str(events_log)!r})\n"
        "def emit(obj):\n"
        "    with log.open('a') as f:\n"
        "        f.write(json.dumps(obj) + '\\n')\n"
        "if not argv:\n"
        "    sys.exit(0)\n"
        "cmd = argv[0]\n"
        "if cmd in ('mount', 'chown'):\n"
        "    sys.exit(0)\n"
        "if cmd == 'umount':\n"
        "    emit({'event': 'umount', 'target': argv[1]})\n"
        "    import shutil\n"
        "    target = pathlib.Path(argv[1])\n"
        "    if target.is_dir():\n"
        "        for child in target.iterdir():\n"
        "            shutil.rmtree(child) if child.is_dir() else child.unlink()\n"
        "    sys.exit(0)\n"
        "if cmd == 'unshare':\n"
        "    ns_idx = argv.index('--namespace')\n"
        "    unshare_flags = argv[1:argv.index('--')]\n"
        "    jail, volume = pathlib.Path(argv[ns_idx + 1]), pathlib.Path(argv[ns_idx + 2])\n"
        "    phase = argv[argv.index('--capacity-phase') + 1]\n"
        "    emit({'event': 'phase_start', 'phase': phase, 'jail': str(jail), 'flags': unshare_flags})\n"
        "    if phase == 'seed':\n"
        "        work = volume / 'work'\n"
        "        work.mkdir(parents=True, exist_ok=True)\n"
        "        main_db = work / 'main.sqlite'\n"
        "        main_db.write_bytes(b'm' * (2 * 1024 * 1024))\n"
        "        shared = work / 'venv1' / 'big.bin'\n"
        "        shared.parent.mkdir(parents=True, exist_ok=True)\n"
        "        shared.write_bytes(b'x' * (4 * 1024 * 1024))\n"
        "        for i in (2, 3, 4):\n"
        "            dup = work / f'venv{i}' / 'big.bin'\n"
        "            dup.parent.mkdir(parents=True, exist_ok=True)\n"
        "            os.link(shared, dup)\n"
        "        (work / 'bootstrap.json').write_text(json.dumps({\n"
        "            'allocated_main': main_db.lstat().st_blocks * 512,\n"
        "            'seed': {'floor': 256 * 1024 * 1024},\n"
        "        }))\n"
        "        emit({'event': 'phase_done', 'phase': phase})\n"
        "        sys.exit(0)\n"
        "    if phase == 'exercise':\n"
        "        time.sleep(0.05)\n"
        f"        if {outcome == 'exercise-fail'!r}:\n"
        "            emit({'event': 'phase_done', 'phase': phase, 'rc': 11})\n"
        "            sys.exit(11)\n"
        "        (volume / 'verified.json').write_text(json.dumps({'predecessor_epoch': 4, 'pre_cut_no_copy_epoch': 3}))\n"
        "        emit({'event': 'phase_done', 'phase': phase, 'rc': 0})\n"
        "        sys.exit(0)\n"
        "    if phase == 'compact-fallback':\n"
        "        # Deliberately finish AFTER exercise so missing phase wait would race.\n"
        "        time.sleep(0.25)\n"
        "        print('compact-fallback-output-line', flush=True)\n"
        f"        if {outcome == 'compact-fail'!r}:\n"
        "            emit({'event': 'phase_done', 'phase': phase, 'rc': 13})\n"
        "            sys.exit(13)\n"
        "        (volume / 'compact-result.json').write_text(json.dumps({'status': 'passed'}))\n"
        "        emit({'event': 'phase_done', 'phase': phase, 'rc': 0})\n"
        "        sys.exit(0)\n"
        "sys.exit(1)\n",
    )

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    result = subprocess.run(
        [
            "env", "-i",
            f"PATH={stub_path}",
            f"RUNNER_TEMP={runner_temp}",
            "AVIBE_BUILD_TAG=gh-v3.2.12rc12",
            "SETUPTOOLS_SCM_PRETEND_VERSION=3.2.12rc12",
            "AVIBE_DISPOSABLE_SQLITE_RUNNER=1",
            "bash", "--noprofile", "--norc", str(launcher_copy),
            "--repo", "avibe-bot/avibe", "--release-tag", "gh-v3.2.12rc12", "--activate",
        ],
        cwd=workspace, capture_output=True, text=True, timeout=30,
    )

    events = [json.loads(line) for line in events_log.read_text(encoding="utf-8").splitlines()]
    starts = {e["phase"]: e for e in events if e["event"] == "phase_start"}
    done_idx = {e["phase"]: i for i, e in enumerate(events) if e["event"] == "phase_done"}

    # Both phases always run in distinct jail mountpoints, with --net on compact-fallback
    # and --mount --propagation private --pid on both.
    assert starts["exercise"]["jail"] != starts["compact-fallback"]["jail"]
    assert {"--mount", "--pid", "--fork", "--kill-child"} <= set(starts["exercise"]["flags"])
    assert {"--mount", "--pid", "--net", "--fork", "--kill-child"} <= set(starts["compact-fallback"]["flags"])
    assert "--net" not in starts["exercise"]["flags"]
    assert "compact-fallback-output-line" in result.stdout

    # Final volume size deduplicated the 4 hardlinked 4 MiB files (2 + 4 + 256 + 512 = ~774 MiB, not ~786 MiB).
    final_size_lines = [json.loads(line) for line in result.stdout.splitlines() if '"stage":"final"' in line]
    assert len(final_size_lines) == 1
    final_mib = final_size_lines[0]["capacity_volume_image_bytes"] // (1024 * 1024)
    assert 770 <= final_mib <= 780, final_mib

    # cp -a --reflink=never --sparse=never was preserved for transplanting work/ to final/.
    cp_events = [e for e in events if e["event"] == "cp"]
    assert any({"-a", "--reflink=never", "--sparse=never"} <= set(e["flags"]) for e in cp_events)

    # Unmounting final must never happen before BOTH parallel phases have finished.
    final_umounts = [i for i, e in enumerate(events) if e["event"] == "umount" and e["target"].endswith("/final")]
    assert final_umounts and min(final_umounts) > done_idx["exercise"]
    assert min(final_umounts) > done_idx["compact-fallback"]

    if outcome == "both-pass":
        assert result.returncode == 0, result.stdout + result.stderr
        rt_idx = next(i for i, e in enumerate(events) if e["event"] == "roundtrip_check")
        act_idx = next(i for i, e in enumerate(events) if e["event"] == "activate")
        assert done_idx["exercise"] < rt_idx < act_idx
        assert done_idx["compact-fallback"] < rt_idx < act_idx
        assert events[rt_idx]["exists"] is True
        assert events[act_idx]["exists"] is True
    else:
        assert result.returncode != 0
        assert not any(e["event"] in ("roundtrip_check", "activate") for e in events)


def test_predecessor_shell_namespace_isolates_compact_fallback_loopback_and_ro_work(tmp_path: Path) -> None:
    """Hermetically execute the --namespace branch for compact-fallback to verify loopback + ro bind-mount + no-new-privs."""
    script_path = ROOT / "scripts/run_sqlite_predecessor_contract.sh"
    raw = script_path.read_text(encoding="utf-8")

    # Relax only the EUID == 0 root check in a temp copy so we can execute the real --namespace setup unprivileged.
    ns_script = tmp_path / "ns_launcher.sh"
    root_check = '$EUID == 0 && '
    assert raw.count(root_check) == 1
    ns_script.write_text(raw.replace(root_check, '', 1), encoding="utf-8")
    ns_script.chmod(0o755)

    bins = tmp_path / "bin"
    bins.mkdir()
    calls_log = tmp_path / "ns-calls.jsonl"

    for tool in ("mount", "ip", "chroot", "touch"):
        stub = bins / tool
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"with open({str(calls_log)!r}, 'a') as f:\n"
            f"    f.write(json.dumps({{'tool': {tool!r}, 'argv': sys.argv[1:]}}) + '\\n')\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

    scratch = tmp_path / "scratch"
    root = scratch / "jail-compact"
    volume = scratch / "compact"
    final_work = scratch / "final/work"
    source = tmp_path / "src"
    for directory in (root, volume, final_work, source):
        directory.mkdir(parents=True)

    result = subprocess.run(
        [
            "env", "-i",
            f"PATH={bins}:/usr/bin:/bin",
            "bash", "--noprofile", "--norc", str(ns_script),
            "--namespace", str(root), str(volume), str(source),
            "/usr/bin/python", "/usr", "/usr/bin/uv", "1000", "1000", "",
            "gh-v3.2.12rc12", "3.2.12rc12", "--repo", "avibe-bot/avibe", "--capacity-phase", "compact-fallback",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert any(c["tool"] == "ip" and c["argv"] == ["link", "set", "lo", "up"] for c in calls)
    mount_argvs = [c["argv"] for c in calls if c["tool"] == "mount"]
    assert ["--bind", str(source), f"{root}/src"] in mount_argvs
    assert ["-o", "remount,bind,ro,nosuid,nodev", f"{root}/src"] in mount_argvs
    assert ["--bind", str(final_work), f"{root}/proof/work"] in mount_argvs
    assert ["-o", "remount,bind,ro,nosuid,nodev", f"{root}/proof/work"] in mount_argvs
    assert ["-o", "remount,ro", str(root)] in mount_argvs
    chroot_call, = [c for c in calls if c["tool"] == "chroot"]
    assert chroot_call["argv"][0] == str(root)
    assert "--no-new-privs" in chroot_call["argv"]
    assert "/usr/bin/env" in chroot_call["argv"] and "-i" in chroot_call["argv"]
    assert [arg for arg in chroot_call['argv'] if arg.startswith('AVIBE_BUILD_TAG=')] == ['AVIBE_BUILD_TAG=gh-v3.2.12rc12']
    assert [arg for arg in chroot_call['argv'] if arg.startswith('SETUPTOOLS_SCM_PRETEND_VERSION=')] == [
        'SETUPTOOLS_SCM_PRETEND_VERSION=3.2.12rc12']
    assert not any(arg.startswith('AVIBE_SQLITE_RELEASES_TOKEN=') for arg in chroot_call['argv'])
    assert not any(f'{root}/release-metadata.json' in args for args in mount_argvs)

