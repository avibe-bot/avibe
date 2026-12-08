"""Focused contract tests for Linux /dev/shm tmpfs TMPDIR isolation in CI lane runners."""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import ci_migration_release_guard_lanes as mg_lanes
from scripts import ci_unit_test_lanes as unit_lanes

ROOT = Path(__file__).resolve().parents[1]


def _setup_prefork_workspace(
    tmp_path: Path,
    sources: dict[str, str],
    *,
    timings: dict[str, float] | None = None,
) -> None:
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    for name, source in sources.items():
        (tmp_path / "tests" / name).write_text(source, encoding="utf-8")
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", tmp_path / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", tmp_path / "scripts/ci_pytest_metrics.py")
    if timings is not None:
        (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
            json.dumps({"durations_seconds": timings}),
            encoding="utf-8",
        )


def _prefork_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in (
                "CI_UNIT_TEST_NO_TMPFS",
                "CI_UNIT_TEST_TMPFS_DIR",
                "AVIBE_CI_JUNIT_DIR",
                "PYTEST_DEBUG_TEMPROOT",
            )
        },
        "PYTHON": sys.executable,
        "CI_UNIT_TEST_PREFORK": "1",
        "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
    }
    if extra_env:
        env.update(extra_env)
    return env


@pytest.mark.parametrize("module", [unit_lanes, mg_lanes], ids=["unit_lanes", "migration_guard_lanes"])
def test_tmpfs_base_dir_eligibility_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module) -> None:
    """Eligibility enforces opt-out, platform/override, writability, and 2 GiB free space."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    monkeypatch.delenv("CI_UNIT_TEST_NO_TMPFS", raising=False)
    monkeypatch.delenv("CI_UNIT_TEST_TMPFS_DIR", raising=False)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _p: SimpleNamespace(free=module.MIN_TMPFS_FREE_BYTES))

    # Non-Linux without override falls back to default TMPDIR.
    monkeypatch.setattr(module.sys, "platform", "darwin")
    assert module._select_tmpfs_base_dir() is None

    # Linux uses DEFAULT_TMPFS_DIR when writable and >= 2 GiB free.
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "DEFAULT_TMPFS_DIR", str(fake_shm))
    assert module._select_tmpfs_base_dir() == fake_shm.resolve()

    # Insufficient free space (< 2 GiB) falls back transparently.
    monkeypatch.setattr(
        module.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(free=module.MIN_TMPFS_FREE_BYTES - 1),
    )
    assert module._select_tmpfs_base_dir() is None

    # Custom override works even on non-Linux when free space is sufficient.
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _p: SimpleNamespace(free=module.MIN_TMPFS_FREE_BYTES))
    monkeypatch.setenv("CI_UNIT_TEST_TMPFS_DIR", str(fake_shm))
    assert module._select_tmpfs_base_dir() == fake_shm.resolve()

    # Missing directory falls back cleanly.
    monkeypatch.setenv("CI_UNIT_TEST_TMPFS_DIR", str(tmp_path / "does-not-exist"))
    assert module._select_tmpfs_base_dir() is None

    # Explicit opt-out disables tmpfs even with a valid override directory.
    monkeypatch.setenv("CI_UNIT_TEST_TMPFS_DIR", str(fake_shm))
    monkeypatch.setenv("CI_UNIT_TEST_NO_TMPFS", "1")
    assert module._select_tmpfs_base_dir() is None

    # A mount flagged ST_NOEXEC is rejected before creating a tmpfs root.
    monkeypatch.delenv("CI_UNIT_TEST_NO_TMPFS", raising=False)
    monkeypatch.setattr(module.os, "ST_NOEXEC", 8, raising=False)
    monkeypatch.setattr(module.os, "statvfs", lambda _p: SimpleNamespace(f_flag=8), raising=False)
    assert module._select_tmpfs_base_dir() is None

    # Executable mount passes statvfs check, but exec-probe failure (e.g. noexec/LSM)
    # cleans up the created root and falls back to None.
    monkeypatch.setattr(module.os, "statvfs", lambda _p: SimpleNamespace(f_flag=0), raising=False)
    assert module._select_tmpfs_base_dir() == fake_shm.resolve()

    def deny_exec(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(module.subprocess, "run", deny_exec)
    assert module._create_tmpfs_root("avibe-ci-test") is None
    assert list(fake_shm.iterdir()) == []


def test_rmtree_best_effort_removes_readonly_nested_entries(tmp_path: Path) -> None:
    """Cleanup removes read-only files and 0o000/0o500 directories left by tests."""
    root = tmp_path / "ro_tree"
    locked = root / "locked" / "nested"
    locked.mkdir(parents=True)
    secret = locked / "secret.bin"
    secret.write_bytes(b"data")
    secret.chmod(0o400)
    locked.chmod(0o000)
    (root / "locked").chmod(0o500)

    unit_lanes._rmtree_best_effort(root)
    assert not root.exists()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_isolates_child_tmpdir_on_tmpfs_and_cleans_immediately(tmp_path: Path) -> None:
    """Each forked child gets its own TMPDIR/basetemp under tmpfs and is cleaned immediately on exit."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    first_marker = records_dir / "first_tmpdir.txt"
    second_marker = records_dir / "second_tmpdir.txt"

    _setup_prefork_workspace(
        tmp_path,
        {
            "test_a_first.py": (
                "import os, pathlib, tempfile\n"
                "def test_first(tmp_path):\n"
                "    tmpdir = pathlib.Path(os.environ['TMPDIR']).resolve()\n"
                "    assert os.environ['TEMP'] == os.environ['TMPDIR']\n"
                "    assert os.environ['TMP'] == os.environ['TMPDIR']\n"
                "    assert pathlib.Path(tempfile.gettempdir()).resolve() == tmpdir\n"
                f"    fake_shm = pathlib.Path({str(fake_shm.resolve())!r})\n"
                "    tmpdir.relative_to(fake_shm)\n"
                "    tmp_path.resolve().relative_to(tmpdir / 'pytest')\n"
                "    ro_dir = tmp_path / 'readonly'\n"
                "    ro_dir.mkdir()\n"
                "    ro_file = ro_dir / 'file.txt'\n"
                "    ro_file.write_text('locked', encoding='utf-8')\n"
                "    ro_file.chmod(0o400)\n"
                "    ro_dir.chmod(0o500)\n"
                f"    pathlib.Path({str(first_marker)!r}).write_text(str(tmpdir), encoding='utf-8')\n"
            ),
            "test_b_second.py": (
                "import os, pathlib, tempfile\n"
                "def test_second(tmp_path):\n"
                f"    first_dir = pathlib.Path(pathlib.Path({str(first_marker)!r}).read_text(encoding='utf-8'))\n"
                "    assert not first_dir.exists(), f'first child tmpdir was not cleaned immediately: {first_dir}'\n"
                "    tmpdir = pathlib.Path(os.environ['TMPDIR']).resolve()\n"
                "    assert tmpdir != first_dir\n"
                "    assert pathlib.Path(tempfile.gettempdir()).resolve() == tmpdir\n"
                f"    fake_shm = pathlib.Path({str(fake_shm.resolve())!r})\n"
                "    tmpdir.relative_to(fake_shm)\n"
                "    tmp_path.resolve().relative_to(tmpdir / 'pytest')\n"
                f"    pathlib.Path({str(second_marker)!r}).write_text(str(tmpdir), encoding='utf-8')\n"
            ),
        },
        timings={"tests/test_a_first.py": 50.0, "tests/test_b_second.py": 1.0},
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
        cwd=tmp_path,
        env=_prefork_env({"CI_UNIT_TEST_TMPFS_DIR": str(fake_shm)}),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert first_marker.is_file() and second_marker.is_file()
    assert list(fake_shm.iterdir()) == [], f"coordinator root leaked in tmpfs: {list(fake_shm.iterdir())}"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_cleans_tmpfs_root_on_sigterm(tmp_path: Path) -> None:
    """SIGTERM cancellation removes both active child temp dirs and the coordinator tmpfs root."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    started_marker = tmp_path / "started.txt"

    _setup_prefork_workspace(
        tmp_path,
        {
            "test_a_sleep.py": (
                "import os, pathlib, time\n"
                "def test_sleep():\n"
                f"    pathlib.Path({str(started_marker)!r}).write_text(os.environ['TMPDIR'], encoding='utf-8')\n"
                "    time.sleep(30)\n"
            ),
        },
    )

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
        cwd=tmp_path,
        env=_prefork_env({"CI_UNIT_TEST_TMPFS_DIR": str(fake_shm)}),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not started_marker.exists() or not started_marker.read_text(encoding="utf-8").strip():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        child_tmpdir = Path(started_marker.read_text(encoding="utf-8").strip()).resolve()
        child_tmpdir.relative_to(fake_shm.resolve())
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 128 + signal.SIGTERM, stdout + stderr
    assert list(fake_shm.iterdir()) == [], f"tmpfs leaked after SIGTERM: {list(fake_shm.iterdir())}"


def test_xattr_probe_cleans_up_and_reports_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_supports_user_xattr probes once, returns False on EOPNOTSUPP, and removes its probe file."""
    calls: list[tuple[Path, str, bytes]] = []

    def fail_eopnotsupp(path, attr, value) -> None:
        calls.append((Path(path), attr, value))
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "setxattr", fail_eopnotsupp, raising=False)
    assert unit_lanes._supports_user_xattr(tmp_path) is False
    assert len(calls) == 1
    assert calls[0][1] == "user.avibe-xattr-probe"
    assert list(tmp_path.iterdir()) == []

    def succeed(path, attr, value) -> None:
        calls.append((Path(path), attr, value))

    monkeypatch.setattr(os, "setxattr", succeed, raising=False)
    assert unit_lanes._supports_user_xattr(tmp_path) is True
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_routes_xattr_required_files_to_default_tmpdir_when_tmpfs_lacks_xattr(tmp_path: Path) -> None:
    """When tmpfs lacks user.* xattr support, XATTR_REQUIRED_TEST_FILES stay on default disk TMPDIR."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    disk_tmp = tmp_path / "disk_tmp"
    disk_tmp.mkdir()
    out_dir = tmp_path / "observed"
    out_dir.mkdir()

    _setup_prefork_workspace(
        tmp_path,
        {
            "test_mobile_health.py": (
                "import json, os, pathlib, tempfile\n"
                "def test_xattr_stays_on_disk(tmp_path):\n"
                "    payload = {\n"
                "        'tmpdir': str(pathlib.Path(os.environ['TMPDIR']).resolve()),\n"
                "        'gettempdir': str(pathlib.Path(tempfile.gettempdir()).resolve()),\n"
                "        'tmp_path': str(tmp_path.resolve()),\n"
                "    }\n"
                f"    pathlib.Path({str(out_dir / 'mobile_health.json')!r}).write_text(json.dumps(payload), encoding='utf-8')\n"
            ),
            "test_ordinary.py": (
                "import json, os, pathlib, tempfile\n"
                "def test_ordinary_uses_tmpfs(tmp_path):\n"
                "    payload = {\n"
                "        'tmpdir': str(pathlib.Path(os.environ['TMPDIR']).resolve()),\n"
                "        'gettempdir': str(pathlib.Path(tempfile.gettempdir()).resolve()),\n"
                "        'tmp_path': str(tmp_path.resolve()),\n"
                "    }\n"
                f"    pathlib.Path({str(out_dir / 'ordinary.json')!r}).write_text(json.dumps(payload), encoding='utf-8')\n"
            ),
        },
    )

    runner_code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "from scripts import ci_unit_test_lanes as m; "
        "m._supports_user_xattr = lambda _dir: False; "
        "raise SystemExit(m.main(['0', '1', '2']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", runner_code],
        cwd=tmp_path,
        env=_prefork_env(
            {
                "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm),
                "TMPDIR": str(disk_tmp),
                "TEMP": str(disk_tmp),
                "TMP": str(disk_tmp),
            }
        ),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    mobile = json.loads((out_dir / "mobile_health.json").read_text(encoding="utf-8"))
    ordinary = json.loads((out_dir / "ordinary.json").read_text(encoding="utf-8"))

    # test_mobile_health.py stayed on default disk TMPDIR (outside fake_shm).
    assert Path(mobile["tmpdir"]) == disk_tmp.resolve()
    assert Path(mobile["gettempdir"]) == disk_tmp.resolve()
    Path(mobile["tmp_path"]).relative_to(disk_tmp.resolve())
    with pytest.raises(ValueError):
        Path(mobile["tmp_path"]).relative_to(fake_shm.resolve())

    # test_ordinary.py ran inside fake_shm and got cleaned up afterward.
    Path(ordinary["tmpdir"]).relative_to(fake_shm.resolve())
    assert ordinary["gettempdir"] == ordinary["tmpdir"]
    Path(ordinary["tmp_path"]).relative_to(Path(ordinary["tmpdir"]) / "pytest")
    assert list(fake_shm.iterdir()) == []


def test_xattr_required_test_files_matches_tests_using_setxattr() -> None:
    """Drift guard: every non-e2e test file calling os.setxattr must be in XATTR_REQUIRED_TEST_FILES."""
    tests_root = ROOT / "tests"
    discovered: set[str] = set()
    for path in sorted(tests_root.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("tests/e2e/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        uses_setxattr = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                if any(alias.name == "setxattr" for alias in node.names):
                    uses_setxattr = True
                    break
            elif isinstance(node, ast.Call):
                func = node.func
                if (isinstance(func, ast.Attribute) and func.attr == "setxattr") or (
                    isinstance(func, ast.Name) and func.id == "setxattr"
                ):
                    uses_setxattr = True
                    break
        if uses_setxattr:
            discovered.add(rel)

    assert discovered == set(unit_lanes.XATTR_REQUIRED_TEST_FILES), (
        "XATTR_REQUIRED_TEST_FILES in scripts/ci_unit_test_lanes.py drifted from tests calling os.setxattr: "
        f"missing={sorted(discovered - unit_lanes.XATTR_REQUIRED_TEST_FILES)}, "
        f"stale={sorted(unit_lanes.XATTR_REQUIRED_TEST_FILES - discovered)}"
    )


def test_migration_release_guard_lanes_tmpfs_isolation_and_cleanup(tmp_path: Path) -> None:
    """ci_migration_release_guard_lanes isolates per-lane TMPDIR on tmpfs and cleans up on exit and SIGTERM."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    disk_tmp = tmp_path / "disk_tmp"
    disk_tmp.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    launcher = str(ROOT / "scripts/ci_migration_release_guard_lanes.py")

    t_lane0 = tmp_path / "test_mg_lane0.py"
    t_lane1 = tmp_path / "test_mg_lane1.py"
    for idx, target in ((0, t_lane0), (1, t_lane1)):
        target.write_text(
            "import json, os, pathlib, tempfile\n"
            f"def test_lane_{idx}(tmp_path):\n"
            "    payload = {\n"
            "        'tmpdir': str(pathlib.Path(os.environ['TMPDIR']).resolve()),\n"
            "        'temp': str(pathlib.Path(os.environ['TEMP']).resolve()),\n"
            "        'tmp': str(pathlib.Path(os.environ['TMP']).resolve()),\n"
            "        'gettempdir': str(pathlib.Path(tempfile.gettempdir()).resolve()),\n"
            "        'tmp_path': str(tmp_path.resolve()),\n"
            "    }\n"
            f"    pathlib.Path({str(out_dir / f'lane_{idx}.json')!r}).write_text(json.dumps(payload), encoding='utf-8')\n",
            encoding="utf-8",
        )

    base_env = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in (
                "AVIBE_CI_JUNIT_DIR",
                "CI_UNIT_TEST_NO_TMPFS",
                "CI_UNIT_TEST_TMPFS_DIR",
                "PYTEST_DEBUG_TEMPROOT",
            )
        },
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "TMPDIR": str(disk_tmp),
        "TEMP": str(disk_tmp),
        "TMP": str(disk_tmp),
    }

    # Enabled via CI_UNIT_TEST_TMPFS_DIR: distinct per-lane dirs under fake_shm, cleaned after exit.
    ok = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_lane0), "--lane", str(t_lane1)],
        cwd=tmp_path,
        env={**base_env, "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    lane0 = json.loads((out_dir / "lane_0.json").read_text(encoding="utf-8"))
    lane1 = json.loads((out_dir / "lane_1.json").read_text(encoding="utf-8"))
    for lane in (lane0, lane1):
        assert lane["tmpdir"] == lane["temp"] == lane["tmp"] == lane["gettempdir"]
        Path(lane["tmpdir"]).relative_to(fake_shm.resolve())
        Path(lane["tmp_path"]).relative_to(Path(lane["tmpdir"]) / "pytest")
    assert lane0["tmpdir"] != lane1["tmpdir"]
    assert list(fake_shm.iterdir()) == []

    # Opt-out via CI_UNIT_TEST_NO_TMPFS=1 keeps lanes on default TMPDIR.
    opt_out = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_lane0)],
        cwd=tmp_path,
        env={**base_env, "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm), "CI_UNIT_TEST_NO_TMPFS": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert opt_out.returncode == 0, opt_out.stdout + opt_out.stderr
    lane0_disk = json.loads((out_dir / "lane_0.json").read_text(encoding="utf-8"))
    assert Path(lane0_disk["tmpdir"]) == disk_tmp.resolve()
    assert list(fake_shm.iterdir()) == []

    # SIGTERM cancellation cleans up tmpfs root after _stop_and_reap.
    if os.name == "posix":
        started = tmp_path / "mg_started.txt"
        t_sleep = tmp_path / "test_mg_sleep.py"
        t_sleep.write_text(
            "import os, pathlib, time\n"
            "def test_sleep():\n"
            f"    pathlib.Path({str(started)!r}).write_text(os.environ['TMPDIR'], encoding='utf-8')\n"
            "    time.sleep(30)\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [sys.executable, launcher, "--lane", str(t_sleep)],
            cwd=tmp_path,
            env={**base_env, "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not started.exists() or not started.read_text(encoding="utf-8").strip():
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            Path(started.read_text(encoding="utf-8").strip()).resolve().relative_to(fake_shm.resolve())
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        assert proc.returncode == 128 + signal.SIGTERM, stdout + stderr
        assert list(fake_shm.iterdir()) == []
