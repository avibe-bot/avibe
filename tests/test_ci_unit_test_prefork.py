"""Focused contract tests for the prefork dynamic-queue unit-test lane launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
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


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_failure_diagnostics_dispatch_info_logs_and_summary(tmp_path: Path) -> None:
    """Dispatch lines name slot/file/pid/start time; failures show INFO logs; passing runs stay quiet."""
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    result = _run_prefork(
        tmp_path,
        {
            "test_passing_info.py": (
                "import logging, os, pathlib, pytest\n"
                "@pytest.fixture\n"
                "def info_caplog(caplog):\n"
                "    caplog.set_level(logging.INFO)\n"
                "    return caplog\n"
                "def test_pass_quiet():\n"
                f"    pathlib.Path({str(pid_dir)!r}, 'pass').write_text(str(os.getpid()))\n"
                "    logging.getLogger('diag.passing').info('PASSING_INFO_MUST_NOT_APPEAR')\n"
                "def test_caplog_fixture_opt_in_still_captures_info(info_caplog):\n"
                "    logging.getLogger('diag.optin').info('CAPLOG_OPTIN_INFO')\n"
                "    assert [r.getMessage() for r in info_caplog.records] == ['CAPLOG_OPTIN_INFO']\n"
                "def test_caplog_keeps_default_warning_threshold(caplog):\n"
                "    logging.getLogger('diag.caplog').info('CAPLOG_UNREQUESTED_INFO')\n"
                "    assert caplog.records == []\n"
                "    logging.getLogger('diag.caplog').warning('CAPLOG_EXPECTED_WARNING')\n"
                "    assert [r.getMessage() for r in caplog.records] == ['CAPLOG_EXPECTED_WARNING']\n"
                "def test_caplog_logger_scoped_info_ignores_unrelated_loggers(caplog):\n"
                "    with caplog.at_level('INFO', logger='diag.scoped'):\n"
                "        logging.getLogger('diag.scoped').info('SCOPED_ALLOWED_INFO')\n"
                "        logging.getLogger('diag.unrelated').info('UNRELATED_INFO_MUST_NOT_LEAK')\n"
                "    assert [r.getMessage() for r in caplog.records] == ['SCOPED_ALLOWED_INFO']\n"
                "def test_caplog_captures_explicitly_enabled_named_logger_without_set_level(caplog):\n"
                "    named = logging.getLogger('diag.named_explicit')\n"
                "    old = named.level\n"
                "    named.setLevel(logging.INFO)\n"
                "    try:\n"
                "        named.info('NAMED_EXPLICIT_INFO')\n"
                "        logging.getLogger('diag.still_notset').info('STILL_NOTSET_INFO')\n"
                "    finally:\n"
                "        named.setLevel(old)\n"
                "    assert [r.getMessage() for r in caplog.records] == ['NAMED_EXPLICIT_INFO']\n"
                "def test_caplog_at_level_info_restores_warning_threshold_on_exit(caplog):\n"
                "    with caplog.at_level(logging.INFO):\n"
                "        logging.getLogger('diag.inside_ctx').info('INSIDE_CTX_INFO')\n"
                "    assert [r.getMessage() for r in caplog.records] == ['INSIDE_CTX_INFO']\n"
                "    caplog.clear()\n"
                "    logging.getLogger('diag.after_ctx').info('AFTER_CTX_INFO')\n"
                "    assert caplog.records == []\n"
                "def _emit_via_helper(log):\n"
                "    log.info('HELPER_STACKLEVEL_INFO', stacklevel=2)\n"
                "def test_enabled_info_and_log_preserve_caller_metadata(caplog):\n"
                "    log = logging.getLogger('diag.caller')\n"
                "    with caplog.at_level(logging.INFO, logger='diag.caller'):\n"
                "        log.info('DIRECT_INFO')\n"
                "        log.log(logging.INFO, 'DIRECT_LOG')\n"
                "        _emit_via_helper(log)\n"
                "    assert [(r.funcName, r.filename) for r in caplog.records] == [\n"
                "        ('test_enabled_info_and_log_preserve_caller_metadata', 'test_passing_info.py'),\n"
                "        ('test_enabled_info_and_log_preserve_caller_metadata', 'test_passing_info.py'),\n"
                "        ('test_enabled_info_and_log_preserve_caller_metadata', 'test_passing_info.py'),\n"
                "    ]\n"
            ),
            "test_failing_fixture_info.py": (
                "import logging, os, pathlib, pytest\n"
                "def _log_redacted_error():\n"
                "    q = 'synthetic-' + 'query-secret'\n"
                "    u = 'synthetic-' + 'url-secret'\n"
                "    b = 'sk-synthetic-' + 'bearer-999'\n"
                "    try:\n"
                "        raise RuntimeError(f'upstream https://mcp.example/mcp/?tavilyApiKey={q} Authorization: Bearer {b}')\n"
                "    except RuntimeError:\n"
                "        logging.getLogger('diag.opener').info('failed request url=https://mcp.example/mcp/?api_key=%s', u, exc_info=True)\n"
                "@pytest.fixture\n"
                "def prepared_state():\n"
                "    logging.getLogger('diag.fixture').info('fixture_setup_info_marker state=starting')\n"
                "    return 'waiting'\n"
                "def test_fails_with_info(prepared_state):\n"
                f"    pathlib.Path({str(pid_dir)!r}, 'fail').write_text(str(os.getpid()))\n"
                "    logging.getLogger('diag.opener').info('device_storage_start state=%s reason=census pid=4242', prepared_state)\n"
                "    _log_redacted_error()\n"
                "    assert prepared_state == 'ready'\n"
            ),
        },
        lanes=2,
    )
    assert result.returncode == 1, result.stdout + result.stderr

    pass_pid = int((pid_dir / "pass").read_text())
    fail_pid = int((pid_dir / "fail").read_text())
    dispatch_re = re.compile(
        r"^\[lane (?P<lane>\d+)\] Starting (?P<file>tests/\S+) "
        r"\(slot=(?P<slot>\d+), pid=(?P<pid>\d+), started=(?P<started>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z), "
        r"timeout \d+s(?:, budgeted from its recorded [^)]+)?\)\.$"
    )
    dispatches: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        match = dispatch_re.match(line)
        if match:
            assert match.group("lane") == match.group("slot")
            dispatches[match.group("file")] = match.groupdict()

    assert set(dispatches) == {"tests/test_passing_info.py", "tests/test_failing_fixture_info.py"}
    assert int(dispatches["tests/test_passing_info.py"]["pid"]) == pass_pid
    assert int(dispatches["tests/test_failing_fixture_info.py"]["pid"]) == fail_pid
    assert "Starting tests/" not in result.stderr

    # Failing fixture test displays captured INFO logs (from both fixture setup and call)
    # and redacts credentials from rendered messages and exception tracebacks.
    assert "Captured INFO log call" in result.stdout
    assert "INFO diag.fixture: fixture_setup_info_marker state=starting" in result.stdout
    assert "INFO diag.opener: device_storage_start state=waiting reason=census pid=4242" in result.stdout
    assert "failed request url=https://mcp.example/mcp/" in result.stdout
    assert "synthetic-query-secret" not in result.stdout
    assert "synthetic-url-secret" not in result.stdout
    assert "sk-synthetic-bearer-999" not in result.stdout

    # Passing tests emit no INFO log output and preserve default caplog behavior.
    assert "test_pass_quiet PASSED" in result.stdout
    assert "test_caplog_fixture_opt_in_still_captures_info PASSED" in result.stdout
    assert "test_caplog_keeps_default_warning_threshold PASSED" in result.stdout
    assert "test_caplog_logger_scoped_info_ignores_unrelated_loggers PASSED" in result.stdout
    assert "test_caplog_captures_explicitly_enabled_named_logger_without_set_level PASSED" in result.stdout
    assert "test_caplog_at_level_info_restores_warning_threshold_on_exit PASSED" in result.stdout
    assert "test_enabled_info_and_log_preserve_caller_metadata PASSED" in result.stdout
    assert "PASSING_INFO_MUST_NOT_APPEAR" not in result.stdout
    assert "PASSING_INFO_MUST_NOT_APPEAR" not in result.stderr
    assert "CAPLOG_OPTIN_INFO" not in result.stdout
    assert "CAPLOG_OPTIN_INFO" not in result.stderr
    assert "CAPLOG_UNREQUESTED_INFO" not in result.stdout
    assert "CAPLOG_UNREQUESTED_INFO" not in result.stderr
    assert "SCOPED_ALLOWED_INFO" not in result.stdout
    assert "UNRELATED_INFO_MUST_NOT_LEAK" not in result.stdout
    assert "NAMED_EXPLICIT_INFO" not in result.stdout
    assert "STILL_NOTSET_INFO" not in result.stdout
    assert "INSIDE_CTX_INFO" not in result.stdout
    assert "AFTER_CTX_INFO" not in result.stdout

    # Final FAILED files summary names slot, file, and worker pid.
    fail_slot = dispatches["tests/test_failing_fixture_info.py"]["slot"]
    stdout_lines = result.stdout.splitlines()
    assert stdout_lines[-2:] == [
        "FAILED files:",
        f"  slot={fail_slot} file=tests/test_failing_fixture_info.py pid={fail_pid}",
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_bounds_captured_info_logs_per_failed_test(tmp_path: Path) -> None:
    """Failure INFO log capture is capped at MAX_FAILURE_LOG_LINES per failing test."""
    result = _run_prefork(
        tmp_path,
        {
            "test_chatty_fail.py": (
                "import logging\n"
                "def test_chatty_failure():\n"
                "    log = logging.getLogger('diag.chatty')\n"
                "    for i in range(250):\n"
                "        log.info('burst_line_%03d', i)\n"
                "    assert False\n"
            ),
            "test_quiet_pass.py": "def test_ok():\n    pass\n",
        },
        lanes=1,
    )
    assert result.returncode == 1, result.stdout + result.stderr

    lines = result.stdout.splitlines()
    header_idx = next(i for i, line in enumerate(lines) if "Captured INFO log call" in line)
    section_lines: list[str] = []
    for line in lines[header_idx + 1 :]:
        payload = line.removeprefix("[lane 0] ")
        if payload.startswith(("=", "_")) or (payload.startswith("-") and "Captured " in payload):
            break
        section_lines.append(payload)

    assert len(section_lines) == 200
    assert section_lines[0] == "... (51 earlier log line(s) omitted; showing last 199 of 250) ..."
    assert any("burst_line_051" in line for line in section_lines)
    assert any("burst_line_249" in line for line in section_lines)
    assert not any("burst_line_000" in line for line in section_lines)
    assert not any("burst_line_050" in line for line in section_lines)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_single_file_collect_skips_unrelated_siblings_and_loads_conftest(tmp_path: Path) -> None:
    """Package collection in a prefork worker ignores unrelated sibling test files while preserving conftest.py."""
    result = _run_prefork(
        tmp_path,
        {
            "__init__.py": "",
            "conftest.py": (
                "import pytest\n"
                "@pytest.fixture\n"
                "def shared_marker():\n"
                "    return 'from-conftest'\n"
            ),
            "test_target.py": (
                "def test_uses_conftest(shared_marker):\n"
                "    assert shared_marker == 'from-conftest'\n"
            ),
            "test_unrelated_sibling.py": (
                "def test_sibling():\n"
                "    assert True\n"
            ),
        },
        lanes=1,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_uses_conftest PASSED" in result.stdout
    assert "test_sibling PASSED" in result.stdout

    from scripts import ci_unit_test_lanes

    plugin = ci_unit_test_lanes._make_single_file_collect_plugin(str(tmp_path / "tests" / "test_target.py"))
    assert plugin.pytest_ignore_collect(tmp_path / "tests" / "test_target.py", None) is None
    assert plugin.pytest_ignore_collect(tmp_path / "tests" / "conftest.py", None) is None
    assert plugin.pytest_ignore_collect(tmp_path / "tests" / "__init__.py", None) is None
    assert plugin.pytest_ignore_collect(tmp_path / "tests", None) is None
    assert plugin.pytest_ignore_collect(tmp_path / "tests" / "test_unrelated_sibling.py", None) is True
