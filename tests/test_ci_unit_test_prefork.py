"""Focused contract tests for the prefork dynamic-queue unit-test lane launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run_prefork(
    tmp_path: Path,
    sources: dict[str, str],
    *,
    lanes: int = 2,
    timeout: str = "15",
    timings: dict[str, float] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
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
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "CI_UNIT_TEST_PREFORK": "1",
        "CI_TEST_FILE_TIMEOUT_SECONDS": timeout,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        **(extra_env or {}),
    }
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", str(lanes)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )


def _metrics(result: subprocess.CompletedProcess[str]) -> list[dict]:
    prefix = "CI_TEST_METRICS "
    return [
        json.loads(line.removeprefix(prefix))
        for line in result.stderr.splitlines()
        if line.startswith(prefix)
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_isolates_sys_modules_and_pids_across_files(tmp_path: Path) -> None:
    """Every test file executes in its own forked PID with isolated sys.modules."""
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    result = _run_prefork(
        tmp_path,
        {
            "test_pollute_a.py": (
                f"import os, pathlib, sys, types\n"
                f"sys.modules['fake_stub_only_in_a'] = types.ModuleType('fake_stub_only_in_a')\n"
                f"def test_a():\n"
                f"    pathlib.Path({str(pid_dir)!r}, 'a').write_text(str(os.getpid()))\n"
                f"    assert 'fake_stub_only_in_a' in sys.modules\n"
                f"    assert 'core' not in sys.modules\n"
            ),
            "test_clean_b.py": (
                f"import os, pathlib, sys\n"
                f"def test_b():\n"
                f"    pathlib.Path({str(pid_dir)!r}, 'b').write_text(str(os.getpid()))\n"
                f"    assert 'fake_stub_only_in_a' not in sys.modules\n"
                f"    assert 'core' not in sys.modules\n"
            ),
            "test_integration_only.py": (
                "import pytest\n"
                "@pytest.mark.integration\n"
                "def test_skipped_integration():\n"
                "    assert False\n"
            ),
        },
        lanes=2,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (pid_dir / "a").read_text() != (pid_dir / "b").read_text()
    assert "No unit tests collected (skipped):" in result.stdout
    assert "  tests/test_integration_only.py" in result.stdout
    records = {row["file"]: row["exit_code"] for row in _metrics(result)}
    assert records == {
        "tests/test_pollute_a.py": 0,
        "tests/test_clean_b.py": 0,
        "tests/test_integration_only.py": 5,
    }


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_runs_four_lanes_concurrently_with_default_sigint(tmp_path: Path) -> None:
    """Four prefork slots execute concurrently and preserve default SIGINT."""
    barrier_dir = tmp_path / "barrier4"
    barrier_dir.mkdir()
    template = (
        "import pathlib, signal, time\n"
        f"ROOT = pathlib.Path({str(barrier_dir)!r})\n"
        "def test_four_way():\n"
        "    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler\n"
        "    (ROOT / '{me}').touch()\n"
        "    deadline = time.monotonic() + 10\n"
        "    while len(list(ROOT.iterdir())) < 4:\n"
        "        assert time.monotonic() < deadline, 'expected 4 concurrent lanes'\n"
        "        time.sleep(0.02)\n"
    )
    result = _run_prefork(
        tmp_path,
        {f"test_w{i}.py": template.format(me=f"w{i}") for i in range(4)},
        lanes=4,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("test_four_way PASSED") == 4


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
@pytest.mark.parametrize("phase", ["test", "shutdown"])
def test_prefork_watchdog_catches_hung_test_and_leaked_thread(tmp_path: Path, phase: str) -> None:
    """Per-file watchdog catches both hung tests and non-daemon thread leaks."""
    hung = (
        "import time\ndef test_hang():\n    time.sleep(3600)\n"
        if phase == "test"
        else "import threading\ndef test_leak():\n    threading.Thread(target=threading.Event().wait).start()\n"
    )
    result = _run_prefork(
        tmp_path,
        {
            "test_a_hung.py": hung,
            "test_b_ok.py": "def test_ok():\n    pass\n",
        },
        lanes=2,
        timeout="3",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Timeout (0:00:03)!" in result.stderr
    assert "test_ok PASSED" in result.stdout
    assert "FAILED files:" in result.stdout
    assert "  tests/test_a_hung.py" in result.stdout
    assert "hit its 3s watchdog." in result.stdout


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_orders_dynamic_queue_by_descending_planning_weight(tmp_path: Path) -> None:
    """Heavier files start ahead of alphabetically earlier lighter files."""
    result = _run_prefork(
        tmp_path,
        {
            "test_a_light.py": "def test_light():\n    pass\n",
            "test_m_medium.py": "def test_medium():\n    pass\n",
            "test_z_heavy.py": "def test_heavy():\n    pass\n",
        },
        lanes=1,
        timings={
            "tests/test_a_light.py": 1.0,
            "tests/test_m_medium.py": 10.0,
            "tests/test_z_heavy.py": 80.0,
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    starts = [
        line.split()[3]
        for line in result.stdout.splitlines()
        if " Starting tests/" in line
    ]
    assert starts == [
        "tests/test_z_heavy.py",
        "tests/test_m_medium.py",
        "tests/test_a_light.py",
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_bounds_pipe_drain_when_descendant_holds_output_open(tmp_path: Path) -> None:
    """A leaked descendant holding stdout/stderr open cannot stall the coordinator."""
    import time as _time

    started = _time.monotonic()
    result = _run_prefork(
        tmp_path,
        {
            "test_leaked_descendant.py": (
                "import os, subprocess, sys\n"
                "def test_spawns_descendant():\n"
                "    # Spawn a detached descendant inheriting stdout/stderr for 10s.\n"
                "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], start_new_session=True)\n"
            ),
            "test_after.py": "def test_after():\n    pass\n",
        },
        lanes=1,
        timeout="5",
        extra_env={"CI_UNIT_TEST_POST_EXIT_DRAIN_SECONDS": "0.2"},
    )
    elapsed = _time.monotonic() - started
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_after PASSED" in result.stdout
    assert elapsed < 4.5, f"Coordinator stalled waiting on leaked descendant pipe ({elapsed:.2f}s)"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_stops_dequeuing_remaining_files_after_sigterm(tmp_path: Path) -> None:
    """SIGTERM cancels active children, stops starting pending files, and returns 143."""
    import signal as _signal
    import time as _time

    marker = tmp_path / "started"
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "tests/test_a_first.py").write_text(
        f"import pathlib, time\n"
        f"def test_first():\n"
        f"    pathlib.Path({str(marker)!r}).touch()\n"
        f"    time.sleep(30)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/test_b_second.py").write_text("def test_second():\n    pass\n", encoding="utf-8")
    (tmp_path / "tests/test_c_third.py").write_text("def test_third():\n    pass\n", encoding="utf-8")
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", tmp_path / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", tmp_path / "scripts/ci_pytest_metrics.py")
    (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
        json.dumps({"durations_seconds": {"tests/test_a_first.py": 50.0, "tests/test_b_second.py": 1.0, "tests/test_c_third.py": 1.0}}),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "CI_UNIT_TEST_PREFORK": "1",
        "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
    }
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = _time.monotonic() + 10
        while not marker.exists() and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert marker.exists(), "First test file never started"
        proc.send_signal(_signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 128 + _signal.SIGTERM, stdout + stderr
    assert "Starting tests/test_b_second.py" not in stdout
    assert "Starting tests/test_c_third.py" not in stdout
    assert "cancelled by signal" in stdout


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_planner_failure_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/ci_unit_test_shards.py").write_text("raise SystemExit(7)\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "6", "4"],
        cwd=tmp_path,
        env={**os.environ, "CI_UNIT_TEST_PREFORK": "1"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert "All unit test files passed" not in result.stdout
