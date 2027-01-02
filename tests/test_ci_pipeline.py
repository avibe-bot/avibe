from __future__ import annotations

from collections import Counter
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import shlex
import subprocess
import sys

import pytest
import yaml

from scripts.ci_docs_only import BROWSER_CHECKOUT, in_browser_checkout
from scripts.ci_scenario_evidence import pytest_commands


ROOT = Path(__file__).resolve().parents[1]

# The mode/routing gate contract is exercised at its owner in test_ci_scope.py.


def _jobs() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text())["jobs"]


def _run_isolated_unit_files(
    tmp_path: Path,
    sources: dict[str, str],
    *,
    timeout: str = "15",
    timings: dict[str, float] | None = None,
    lanes: int | None = None,
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    for name, source in sources.items():
        (tmp_path / "tests" / name).write_text(source, encoding="utf-8")
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", tmp_path / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", tmp_path / "scripts/ci_pytest_metrics.py")
    if timings is not None:
        (tmp_path / "scripts" / "ci_unit_test_timings.json").write_text(
            json.dumps({"durations_seconds": timings}), encoding="utf-8",
        )
    command = ["bash", str(ROOT / "scripts/ci_unit_tests.sh")]
    if lanes is not None:
        command = [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", str(lanes)]
    return subprocess.run(
        command, cwd=tmp_path,
        env={**os.environ, "PYTHON": sys.executable, "CI_TEST_FILE_TIMEOUT_SECONDS": timeout,
             "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        capture_output=True, text=True, timeout=40,
    )


@pytest.mark.parametrize('planner', ['raise SystemExit(7)', 'pass', "print('tests/a.py\\t15\\t1'); raise SystemExit(2)"])
def test_unit_file_planner_errors_cannot_turn_into_empty_green(tmp_path: Path, planner: str) -> None:
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/ci_unit_test_shards.py').write_text(planner)
    result = subprocess.run(['bash', str(ROOT / 'scripts/ci_unit_tests.sh'), '0', '32'],
                            cwd=tmp_path, env={**os.environ, 'PYTHON': sys.executable}, capture_output=True, text=True)
    assert result.returncode != 0 and 'All unit test files passed' not in result.stdout
    assert 'Starting tests/' not in result.stdout


def test_unit_shard_has_an_outer_deadline_without_weakening_failure_propagation() -> None:
    shard = _jobs()["unit-test-shards"]
    assert shard["timeout-minutes"] == 20
    assert shard["strategy"]["fail-fast"] is False
    assert not shard.get("continue-on-error")
    assert all(not step.get("continue-on-error") for step in shard["steps"])


def test_unit_shard_rejects_opus_skips_even_when_pytest_succeeds(tmp_path: Path) -> None:
    from scripts.ci_device_opus import check_reports

    steps = _jobs()["unit-test-shards"]["steps"]
    install, = [s for s in steps if "libopus0" in s.get("run", "")]
    run, = [s for s in steps if "scripts/ci_unit_test_lanes.py" in s.get("run", "")]
    check, = [s for s in steps if s.get("run") == "python -I scripts/ci_device_opus.py ci-junit"]
    assert steps.index(install) < steps.index(run) < steps.index(check)
    assert "if" not in install and "if" not in check

    (tmp_path / "ok.xml").write_text(
        '<testsuite><testcase classname="tests.test_device_listener"><skipped message="macOS only"/></testcase>'
        '<testcase classname="tests.scenarios.auth_setup.test_auth_setup_scenarios">'
        '<skipped message="no libopus resolvable here without a child process"/></testcase></testsuite>'
    )
    check_reports(tmp_path)
    (tmp_path / "voice.xml").write_text(
        '<testsuite><testcase classname="tests.test_device_streaming_speech_contract" name="test_stream">'
        '<skipped message="no libopus on this machine"/></testcase>'
        '<testcase classname="tests.test_voice_codec_runtime" name="test_codec">'
        '<skipped message="libopus found by name only"/></testcase></testsuite>'
    )
    with pytest.raises(SystemExit, match="Missing Opus skipped 2 device tests"):
        check_reports(tmp_path)


@pytest.mark.parametrize("phase", ["collection", "test", "shutdown"])
def test_unit_file_watchdog_dumps_stacks_and_continues_fail_closed(tmp_path: Path, phase: str) -> None:
    sources = {
        "collection": "import time\ntime.sleep(3600)\n",
        "test": "import time\ndef test_stuck():\n    time.sleep(3600)\n",
        "shutdown": (
            "import threading\n"
            "def test_stuck():\n"
            "    threading.Thread(target=threading.Event().wait).start()\n"
        ),
    }
    result = _run_isolated_unit_files(tmp_path, {
        "test_a_stuck.py": sources[phase],
        "test_b_pass.py": "def test_after_stuck_file():\n    pass\n",
    }, timeout="3")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Starting tests/test_a_stuck.py (timeout 3s)." in result.stdout
    assert "Timeout (0:00:03)!" in result.stderr
    assert "most recent call first" in result.stderr
    assert "Finished tests/test_b_pass.py" in result.stdout
    assert "test_after_stuck_file PASSED" in result.stdout
    assert "FAILED files:\n  tests/test_a_stuck.py" in result.stdout
    assert "All unit test files passed." not in result.stdout
    # The dump names whichever frame the main thread held at the deadline, which
    # in a file whose cost is spread across many tests is an ordinary cheap one.
    # Saying so is the difference between reading the trace as evidence and
    # reading it as a verdict on the test it happens to name.
    assert "^ tests/test_a_stuck.py hit its 3s watchdog." in result.stdout
    assert "No recorded duration for this file, so it ran on the 3s floor" in result.stdout
    assert "not necessarily where it stalled" in result.stdout
    records = _metrics(result)
    assert records[-1]["file"] == "tests/test_b_pass.py"
    if phase == "shutdown":
        assert records[0]["file"] == "tests/test_a_stuck.py"
        assert records[0]["boundary"] == "pytest_returned_before_interpreter_shutdown"
    else:
        assert len(records) == 1


def test_unit_file_watchdog_budget_follows_the_file_own_recorded_cost(tmp_path: Path) -> None:
    """A file the snapshot knows is slow gets headroom measured against itself.

    The fixed budget this replaces could not tell "hung" from "slow": it was
    generous for a 1s file and thin for the suite's slowest, so a uniformly
    slow runner killed the slowest file first and named it as the culprit.
    """
    result = _run_isolated_unit_files(
        tmp_path,
        {
            "test_a_stuck.py": "import time\ndef test_stuck():\n    time.sleep(3600)\n",
            "test_b_pass.py": "def test_after_stuck_file():\n    pass\n",
        },
        timeout="4",
        timings={"tests/test_a_stuck.py": 1.0},
    )

    assert result.returncode == 1, result.stdout + result.stderr
    # 8x its own second, not the 4s floor the same run gives an unknown file.
    assert "Starting tests/test_a_stuck.py (timeout 8s, budgeted from its recorded 1s)." in result.stdout
    assert "Timeout (0:00:08)!" in result.stderr
    assert "^ tests/test_a_stuck.py hit its 8s watchdog." in result.stdout
    assert "That budget is a multiple of this file's own recorded 1s" in result.stdout
    # An unknown file keeps the floor, and the line it prints is unchanged.
    assert "Starting tests/test_b_pass.py (timeout 4s)." in result.stdout
    assert "test_after_stuck_file PASSED" in result.stdout
    assert "FAILED files:\n  tests/test_a_stuck.py" in result.stdout


@pytest.mark.parametrize("failed", [False, True])
def test_unit_file_runner_preserves_assertions_and_integration_selection(tmp_path: Path, failed: bool) -> None:
    result = _run_isolated_unit_files(tmp_path, {
        "test_assertion.py": f"def test_assertion():\n    assert {not failed}\n",
        "test_integration.py": "import pytest\n@pytest.mark.integration\ndef test_excluded():\n    assert False\n",
    })
    assert result.returncode == int(failed), result.stdout + result.stderr
    assert "Ran 2 unit test file(s), one process each" in result.stdout
    assert "No unit tests collected (skipped):\n  tests/test_integration.py" in result.stdout
    records = _metrics(result)
    assert [(row["file"], row["exit_code"]) for row in records] == [
        ("tests/test_assertion.py", int(failed)), ("tests/test_integration.py", 5),
    ]


def test_unit_shard_lanes_run_planned_files_concurrently_and_fail_closed(tmp_path: Path) -> None:
    """Lanes keep one process per file and every failure, and run files at the same time.

    Each barrier file waits for the other's marker: run one after the other, the
    first would time out. The signal file guards the inherited SIGINT disposition
    that shell background jobs would silently turn into "ignored".
    """
    barrier = (
        "import pathlib, time\n"
        f"ROOT = pathlib.Path({str(tmp_path / 'barrier')!r})\n"
        "def test_meets_the_other_lane():\n"
        "    ROOT.mkdir(exist_ok=True)\n"
        "    (ROOT / '{me}').touch()\n"
        "    deadline = time.monotonic() + 10\n"
        "    while not (ROOT / '{other}').exists():\n"
        "        assert time.monotonic() < deadline, 'the other lane never ran alongside'\n"
        "        time.sleep(0.05)\n"
    )
    result = _run_isolated_unit_files(
        tmp_path,
        {
            "test_barrier_a.py": barrier.format(me="a", other="b"),
            "test_barrier_b.py": barrier.format(me="b", other="a"),
            "test_fails.py": "def test_fails():\n    assert False\n",
            "test_signal.py": (
                "import signal\n"
                "def test_sigint_keeps_python_default():\n"
                "    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler\n"
            ),
        },
        timings={
            "tests/test_barrier_a.py": 10.0, "tests/test_barrier_b.py": 10.0,
            "tests/test_fails.py": 1.0, "tests/test_signal.py": 1.0,
        },
        lanes=2,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    finished = [line for line in result.stdout.splitlines() if " Finished tests/" in line]
    assert sorted(line.split()[3] for line in finished) == [
        "tests/test_barrier_a.py", "tests/test_barrier_b.py", "tests/test_fails.py", "tests/test_signal.py",
    ]
    assert {line.split()[1] for line in finished} == {"0]", "1]"}
    assert result.stdout.count("test_meets_the_other_lane PASSED") == 2
    assert "test_sigint_keeps_python_default PASSED" in result.stdout
    # The relay preserves order within a lane, not between lanes. Under dynamic
    # work-stealing, whichever lane picks up test_fails.py reports it last.
    failed_lanes = [
        slot for slot in (0, 1)
        if f"[lane {slot}]   tests/test_fails.py" in result.stdout.splitlines()
    ]
    assert len(failed_lanes) == 1, result.stdout
    fail_slot = failed_lanes[0]
    fail_lane_lines = [line for line in result.stdout.splitlines() if line.startswith(f"[lane {fail_slot}] ")]
    assert fail_lane_lines[-2:] == [f"[lane {fail_slot}] FAILED files:", f"[lane {fail_slot}]   tests/test_fails.py"]
    assert f"Failed lane(s): [{fail_slot}]." in result.stdout


def _metrics(result) -> list[dict]:
    prefix = "CI_TEST_METRICS "
    return [json.loads(line.removeprefix(prefix)) for line in result.stderr.splitlines() if line.startswith(prefix)]


def test_file_metrics_observe_real_phases_and_waited_child_cpu(tmp_path: Path) -> None:
    result = _run_isolated_unit_files(tmp_path, {"test_metrics.py": (
        "import subprocess, sys, time, pytest\n"
        "time.sleep(0.03)\n"
        "@pytest.fixture\n"
        "def prepared():\n"
        "    time.sleep(0.03)\n"
        "    yield\n"
        "    time.sleep(0.03)\n"
        "def test_work(prepared):\n"
        "    started = time.process_time()\n"
        "    while time.process_time() - started < 0.03: pass\n"
        "    subprocess.run([sys.executable, '-c', "
        "'import time; start=time.process_time()\\nwhile time.process_time()-start<0.03: pass'], check=True)\n"
    )})
    assert result.returncode == 0, result.stdout + result.stderr
    record, = _metrics(result)
    assert record["schema_version"] == 1
    assert record["boundary"] == "pytest_returned_before_interpreter_shutdown"
    assert record["file"] == "tests/test_metrics.py"
    assert record["exit_code"] == 0
    assert record["phase_counts"] == {"collection": 1, "setup": 1, "call": 1, "teardown": 1}
    assert all(value >= 0.02 for value in record["phase_seconds"].values())
    assert record["outside_phases_seconds"] >= 0
    assert record["wall_seconds"] >= sum(record["phase_seconds"].values())
    observation = record["wait_observation"]
    assert observation["interval"] == "metrics_initialization_to_pytest_return"
    assert 0.02 <= observation["launcher_thread_cpu_seconds"] <= observation["wall_seconds"]
    assert observation["wall_seconds"] <= record["wall_seconds"]
    assert observation["linux_scheduler"]["scope"] == "launcher_thread"
    assert observation["linux_host_pressure"]["scope"] == "host"
    assert "full_seconds" not in observation["linux_host_pressure"]["cpu"]
    if sys.platform != "win32":
        usage = record["process_usage"]
        for scope in ("self", "waited_children"):
            assert usage[scope]["user_cpu_seconds"] + usage[scope]["system_cpu_seconds"] >= 0.02
        assert usage["self"]["peak_rss_bytes"] > 0
    if sys.platform == "linux":
        assert record["linux_proc_io"]["rchar"] > 0
        assert record["cpu_affinity_count"] >= 1
    assert {row["phase"] for row in record["slowest_phases"]} == {"setup", "call", "teardown"}


def test_file_metrics_do_not_double_count_subtests_or_grow_with_test_count(tmp_path: Path) -> None:
    result = _run_isolated_unit_files(tmp_path, {"test_subtests.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('case', range(8))\n"
        "def test_subtests(case, subtests):\n"
        "    for item in range(4):\n"
        "        with subtests.test(item=item):\n"
        "            assert item < 4\n"
    )})
    assert result.returncode == 0, result.stdout + result.stderr
    record, = _metrics(result)
    assert record["phase_counts"] == {"collection": 1, "setup": 8, "call": 8, "teardown": 8}
    assert len(record["slowest_phases"]) == 5


def test_file_metrics_do_not_turn_collection_errors_into_success(tmp_path: Path) -> None:
    result = _run_isolated_unit_files(tmp_path, {"test_collection.py": "raise RuntimeError('collection failed')\n"})
    assert result.returncode == 1
    record, = _metrics(result)
    assert record["exit_code"] == 2
    assert record["phase_counts"] == {"collection": 1, "setup": 0, "call": 0, "teardown": 0}


@pytest.mark.parametrize("phase", ["setup", "teardown"])
def test_file_metrics_preserve_fixture_failures(tmp_path: Path, phase: str) -> None:
    setup = "    raise RuntimeError('setup failed')\n" if phase == "setup" else ""
    teardown = "    raise RuntimeError('teardown failed')\n" if phase == "teardown" else ""
    result = _run_isolated_unit_files(tmp_path, {"test_fixture.py": (
        "import pytest\n@pytest.fixture\ndef broken():\n" + setup + "    yield\n" + teardown
        + "def test_fixture(broken): pass\n"
    )})
    assert result.returncode == 1
    record, = _metrics(result)
    assert record["exit_code"] == 1
    assert record["phase_counts"]["call"] == (0 if phase == "setup" else 1)
    assert record["phase_counts"][phase] == 1


def test_file_metrics_mark_unavailable_platform_counters_explicitly(monkeypatch) -> None:
    from scripts import ci_pytest_metrics

    monkeypatch.setattr(ci_pytest_metrics, "resource", None)
    assert ci_pytest_metrics.process_usage() is None

    def denied(_path):
        raise PermissionError("proc is unavailable")

    monkeypatch.setattr(ci_pytest_metrics.Path, "read_text", denied)
    monkeypatch.setattr(ci_pytest_metrics.os, "sched_getaffinity", denied, raising=False)
    assert ci_pytest_metrics.linux_io() is None
    stream = io.StringIO()
    metrics = ci_pytest_metrics.FileMetrics("tests/test_unavailable.py", ci_pytest_metrics.time.perf_counter())
    metrics.emit(stream, 0)
    payload = json.loads(stream.getvalue().removeprefix("CI_TEST_METRICS "))
    assert payload["cpu_affinity_count"] is None
    observation = payload["wait_observation"]
    assert observation["linux_scheduler"]["enabled_at_start"] is None
    assert observation["linux_scheduler"]["runqueue_seconds"] is None
    assert observation["linux_host_pressure"]["io"] == {"some_seconds": None, "full_seconds": None}


@pytest.mark.parametrize("enabled,contents,expected", [
    ("1", "3000000000 7000000000 12", {"enabled": True, "run_ns": 3000000000, "runqueue_ns": 7000000000}),
    ("0", "3 0 12", {"enabled": False, "run_ns": 3, "runqueue_ns": 0}),
    ("unknown", "3 4 12", None),
    ("1", "3 4", None),
    ("1", "3 bad 12", None),
    ("1", "3 -4 12", None),
])
def test_wait_scheduler_parses_only_known_nonnegative_counters(monkeypatch, enabled, contents, expected):
    from scripts import ci_pytest_metrics as metrics

    paths = {
        "/proc/sys/kernel/sched_schedstats": enabled,
        "/proc/thread-self/schedstat": contents,
    }
    monkeypatch.setattr(metrics.Path, "read_text", lambda path: paths[str(path)])
    assert metrics.linux_scheduler() == expected


@pytest.mark.parametrize("resource_name,contents,expected", [
    ("cpu", "some avg10=1.00 avg60=0.00 avg300=0.00 total=123\nfull total=0", {"some": 123}),
    ("io", "some total=123\nfull total=100", {"some": 123, "full": 100}),
    ("memory", "some total=2\nfull total=1", {"some": 2, "full": 1}),
    ("cpu", "some total=0", {"some": 0}),
    ("io", "some total=123", None),
    ("io", "some total=-1\nfull total=0", None),
    ("cpu", "some total=123\nsome total=124", None),
    ("cpu", "some avg10=1.00", None),
    ("cpu", "some total=invalid", None),
    ("cpu", "", None),
])
def test_wait_pressure_has_explicit_host_scope_and_units(monkeypatch, resource_name, contents, expected):
    from scripts import ci_pytest_metrics as metrics

    def read(path):
        assert str(path) == f"/proc/pressure/{resource_name}"
        return contents

    monkeypatch.setattr(metrics.Path, "read_text", read)
    assert metrics.linux_pressure(resource_name) == expected


def _wait_counter_snapshot(*, multiplier=1, thread=7, enabled=True):
    return {
        "wall": 20 * multiplier, "cpu": 2 * multiplier, "thread": thread,
        "scheduler": {"enabled": enabled, "run_ns": 2_000_000_000 * multiplier,
                      "runqueue_ns": 3_000_000_000 * multiplier},
        "pressure": {name: {"some": 9_000_000 * multiplier, "full": 5_000_000 * multiplier}
                     for name in ("cpu", "io", "memory")},
    }


def test_wait_interval_deltas_do_not_mix_thread_and_host_counters():
    from scripts.ci_pytest_metrics import wait_observation

    result = wait_observation(_wait_counter_snapshot(), _wait_counter_snapshot(multiplier=2))
    assert result["wall_seconds"] == 20
    assert result["launcher_thread_cpu_seconds"] == 2
    assert result["linux_scheduler"] == {
        "scope": "launcher_thread", "enabled_at_start": True, "enabled_at_end": True,
        "run_seconds": 2, "runqueue_seconds": 3,
    }
    assert result["linux_host_pressure"] == {
        "scope": "host", "cpu": {"some_seconds": 9},
        "io": {"some_seconds": 9, "full_seconds": 5},
        "memory": {"some_seconds": 9, "full_seconds": 5},
    }


@pytest.mark.parametrize("first_enabled,last_enabled", [(False, False), (False, True), (True, False), (None, True)])
def test_wait_interval_never_treats_disabled_accounting_as_no_wait(first_enabled, last_enabled):
    from scripts.ci_pytest_metrics import wait_observation

    result = wait_observation(_wait_counter_snapshot(enabled=first_enabled),
                              _wait_counter_snapshot(multiplier=2, enabled=last_enabled))
    assert result["linux_scheduler"]["enabled_at_start"] is first_enabled
    assert result["linux_scheduler"]["enabled_at_end"] is last_enabled
    assert result["linux_scheduler"]["runqueue_seconds"] is None
    assert result["linux_scheduler"]["run_seconds"] is None
    assert result["launcher_thread_cpu_seconds"] == 2


def test_wait_interval_rejects_reset_counters_and_changed_thread_identity():
    from scripts.ci_pytest_metrics import wait_observation

    reset = wait_observation(_wait_counter_snapshot(multiplier=2), _wait_counter_snapshot())
    assert reset["linux_scheduler"]["runqueue_seconds"] is None
    assert reset["linux_host_pressure"]["io"]["some_seconds"] is None
    changed = wait_observation(_wait_counter_snapshot(), _wait_counter_snapshot(multiplier=2, thread=8))
    assert changed["launcher_thread_cpu_seconds"] is None
    assert changed["linux_scheduler"]["runqueue_seconds"] is None
    assert changed["linux_host_pressure"]["io"]["some_seconds"] == 9


@pytest.mark.parametrize("timeout", ["0", "00", "-1", "invalid"])
def test_unit_file_runner_rejects_invalid_deadline(tmp_path: Path, timeout: str) -> None:
    result = _run_isolated_unit_files(tmp_path, {"test_one.py": "def test_one():\n    pass\n"}, timeout=timeout)
    assert result.returncode == 2
    assert "must be a positive integer" in result.stderr


def test_scenario_evidence_waits_for_every_declared_junit_producer() -> None:
    jobs = _jobs()
    producers = {name for name, job in jobs.items() if "AVIBE_CI_JUNIT_DIR" in job.get("env", {})}
    assert set(jobs["scenario-evidence"]["needs"]) == {"changes", *producers}


def test_ui_checks_run_once_without_fencing_artifact_consumers() -> None:
    jobs = _jobs()
    checks = jobs["ui-checks"]
    build = jobs["build-linux-artifacts"]
    assert checks.get("needs") == "changes"
    assert build.get("needs") == "changes"
    assert set(jobs["unit-tests"]["needs"]) == {
        "changes", "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests",
        "ui-browser-checks", "model-hub-hosted-wire", "model-hub-lifecycle-native", "macos-native-checks",
        "manifest-consistency", "python-smoke", "desktop-shell", "ruff",
        "show-router-integration", "build-linux-artifacts", "migration-release-guard", "npm-wrapper", "rehearsal-contract",
    }
    assert "ios-shell" not in jobs and "advisory-ios" not in jobs
    # Captures are an explicit design-review command, not routine CI work.
    # Inspect commands in both steps and matrices, not just the old job name.
    scheduled = yaml.safe_dump(jobs)
    for capture in ("design:shot", "design:export", "design-shot.mjs", "design-export.mjs"):
        assert capture not in scheduled
    browsers = jobs["ui-browser-checks"]
    assert browsers.get("needs") == "changes"

    check_steps = [step for step in checks["steps"] if "run" in step]
    ui_check_steps = [step for step in check_steps if step.get("working-directory") == "ui"]
    desktop_check_steps = [step for step in check_steps if step.get("working-directory") == "desktop"]
    python_contract_steps = [
        step for step in check_steps
        if step.get("name") == "Verify UI-wide Python contracts when Python shards are skipped"
    ]
    build_steps = [step for step in build["steps"] if step.get("working-directory") == "ui"]
    assert len(ui_check_steps) + len(desktop_check_steps) + len(python_contract_steps) == len(check_steps)
    assert len(python_contract_steps) == 1
    assert python_contract_steps[0]["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['unit-test-shards'] != 'run'"
    assert not python_contract_steps[0].get("continue-on-error")
    assert len(desktop_check_steps) == 1
    desktop_step = desktop_check_steps[0]
    assert desktop_step["if"] == "needs.changes.outputs.desktop_bootstrap == 'run'"
    assert not desktop_step.get("continue-on-error")
    assert desktop_step["run"].splitlines() == ["npm ci", "npm run build"]
    assert checks["steps"].index(desktop_step) > checks["steps"].index(ui_check_steps[0])
    # Static checks and Vitest run independently. Only the former is in MG_THIN.
    shared_text = "\n".join(step["run"] for step in ui_check_steps)
    shared = [line.strip() for line in shared_text.splitlines()]
    assert "npm ci" in shared
    vitest = jobs["ui-tests"]
    assert vitest["strategy"]["matrix"]["shard"] == "${{ fromJSON(needs.changes.outputs.ui_test_shards) }}"
    changes_outputs = jobs["changes"]["outputs"]
    assert changes_outputs["ui_test_mode"] == "${{ steps.scope.outputs.ui_test_mode }}"
    assert changes_outputs["ui_test_shards"] == "${{ steps.scope.outputs.ui_test_shards }}"
    assert changes_outputs["ui_test_selected_files"] == "${{ steps.scope.outputs.ui_test_selected_files }}"
    assert not vitest["strategy"]["fail-fast"] and not vitest.get("continue-on-error")
    assert "ui-tests" in jobs["fast-gate"]["needs"]
    assert all(not step.get("if") and not step.get("continue-on-error") for step in vitest["steps"])
    test_text = "\n".join(step.get("run", "") for step in vitest["steps"])
    check_text = f"{shared_text}\n{test_text}"
    build_commands = "\n".join(step["run"] for step in build_steps).splitlines()
    for command in (
        "npm run validate:theme", "npm run lint", "npm run typecheck:tests",
        "npm run typecheck:design", "npm run typecheck:e2e", "npm run test:dev-event-proxy",
        'node scripts/ci_vitest_shard.mjs --shard "${UI_TEST_SHARD}" --total "${UI_TEST_TOTAL}" --run',
    ):
        assert check_text.count(command) == 1
        assert command not in build_commands
    # Suites no browser lane runs are type-checked only through this script.
    ui_scripts = json.loads((ROOT / "ui/package.json").read_text(encoding="utf-8"))["scripts"]
    assert ui_scripts["typecheck:e2e"] == "node scripts/typecheck-e2e.mjs"
    assert build_commands.count("npm run build") == 1
    assert "npm ci" in build_commands
    python_fallback_if = "fromJSON(needs.changes.outputs.dispatch_jobs)['unit-test-shards'] != 'run'"
    for name, job in (("ui-checks", checks), ("build-linux-artifacts", build)):
        assert job["if"] == f"fromJSON(needs.changes.outputs.dispatch_jobs)['{name}'] == 'run'"
        assert not job.get("continue-on-error")
        assert all(not step.get("continue-on-error") for step in job["steps"])
        assert all(
            not step.get("if")
            for step in job["steps"]
            if not (name == "ui-checks" and (step is desktop_step or step.get("if") == python_fallback_if))
        )
    assert browsers["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['ui-browser-checks'] == 'run'"
    assert not browsers.get("continue-on-error")
    assert all(not step.get("continue-on-error") for step in browsers["steps"])
    browser_artifacts = [
        step for step in browsers["steps"] if step.get("name") == "Upload browser failure artifacts"
    ]
    assert len(browser_artifacts) == 1
    artifact = browser_artifacts[0]
    assert artifact["if"] == "${{ failure() }}"
    assert artifact["uses"] == (
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    )
    assert artifact["with"] == {
        "name": "ui-browser-checks-${{ matrix.lane }}-failure",
        "path": "ui/e2e/.artifacts",
        "if-no-files-found": "ignore",
        "retention-days": 7,
        "include-hidden-files": True,
    }
    assert browsers["steps"][-1] is artifact
    assert {leg["lane"] for leg in browsers["strategy"]["matrix"]["include"]} == {1, 2, 3, 4, 5}
    assert jobs["install-upgrade-shards"]["needs"] == ["changes", "build-linux-artifacts"]
    assert jobs["windows-install-smoke-runners"]["needs"] == ["changes", "build-linux-artifacts"]


def test_browser_lanes_use_matching_preinstalled_engines_without_runtime_apt() -> None:
    browsers = _jobs()["ui-browser-checks"]
    lock = json.loads((ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
    version = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert lock["packages"]["node_modules/playwright-core"]["version"] == version
    assert browsers["container"] == {
        "image": f"mcr.microsoft.com/playwright:v{version}-noble",
        "options": "--init --ipc=host",
    }
    # Container run steps otherwise default to sh; the suite wrapper uses Bash
    # and must preserve its existing fail-fast semantics.
    assert browsers["defaults"]["run"]["shell"] == "bash"
    assert browsers["timeout-minutes"] == 45
    steps = browsers["steps"]
    verify, = [step for step in steps if step.get("name") == "Verify preinstalled browsers"]
    assert verify["timeout-minutes"] == 10
    assert not verify.get("if") and not verify.get("continue-on-error")
    assert "import { chromium, webkit } from 'playwright';" in verify["run"]
    assert "for (const engine of [chromium, webkit])" in verify["run"]
    assert "await engine.launch()" in verify["run"]
    assert "await browser.close()" in verify["run"]
    commands = "\n".join(step.get("run", "") for step in steps)
    for forbidden in ("apt-get", "apt install", "playwright install", "playwright-apt"):
        assert forbidden not in commands
    assert not any(step.get("uses", "").startswith("actions/cache@") for step in steps)
    suites, = [step for step in steps if "${{ matrix.suites }}" in step.get("run", "")]
    assert steps.index(verify) < steps.index(suites)


def test_browser_lanes_check_out_exactly_the_paths_the_classifier_treats_as_their_input() -> None:
    """A browser lane can only read what it checks out, so a change outside that set may skip the lanes.

    The checkout is the enforcement: a suite reading anything else fails on
    every run, including full ones. The build's out-of-tree import check reads
    the Dockerfile's ui-builder copies, so everything that stage copies in must
    be part of the same set.
    """
    browsers = _jobs()["ui-browser-checks"]
    checkouts = [step for step in browsers["steps"] if step.get("uses", "").startswith("actions/checkout@")]
    checkout, = checkouts
    assert browsers["steps"][0] is checkout
    assert checkout["with"]["sparse-checkout-cone-mode"] is False
    patterns = checkout["with"]["sparse-checkout"].split()
    assert all(pattern.startswith("/") for pattern in patterns)
    assert [pattern.removeprefix("/") for pattern in patterns] == list(BROWSER_CHECKOUT)
    assert "Dockerfile" in BROWSER_CHECKOUT

    stage = (ROOT / "Dockerfile").read_text(encoding="utf-8").split("\nFROM ")
    ui_builder, = [block for block in stage if " AS ui-builder" in block.splitlines()[0]]
    sources = [
        source for line in ui_builder.splitlines() if line.startswith("COPY ") and "--from" not in line
        for source in line.split()[1:-1]
    ]
    assert sources and all(in_browser_checkout(source) for source in sources), sources


def test_ios_ancestor_opt_in_is_confined_to_trusted_publishers() -> None:
    workflows = ROOT / ".github/workflows"
    trusted = {"release_ai.yml", "publish.yml", "desktop-release.yml"}
    for path in workflows.glob("*.y*ml"):
        text = path.read_text()
        assert ("--allow-ancestor" in text) == (path.name in trusted), path
        if path.name not in trusted:
            continue
        workflow = yaml.safe_load(text)
        assert set(workflow[True]) <= {"push", "workflow_dispatch"}
        assert "branches" not in workflow[True].get("push", {})
        assert not re.search(r"allow[-_]ancestor", text.replace("--allow-ancestor", ""), re.I)
        job = workflow["jobs"]["release-backstop"]
        for key in ("ios_gate_proof_mode", "ios_gate_proof_sha"):
            assert job["outputs"][key] == "${{ steps.verify.outputs." + key + " }}"
        checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
        assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
        verify = next(s for s in job["steps"] if s.get("id") == "verify")
        commands = [line for line in verify["run"].splitlines() if "ci_release_backstop.py" in line]
        assert len(commands) == (2 if path.name == "release_ai.yml" else 1)
        assert all(shlex.split(line)[-1] == "--allow-ancestor" for line in commands)


@pytest.mark.parametrize(("workflow", "job_name", "publish"), [
    ("release_ai.yml", "release", "gh release upload"),
    ("release_ai.yml", "release", "github_release.py finalize"),
    ("release_ai.yml", "release", "Update official release notes"),
    ("publish.yml", "build", "gh release upload"),
    ("publish.yml", "finalize-github-release", "github_release.py finalize"),
    ("publish.yml", "publish-avibe-os", "pypa/gh-action-pypi-publish@"),
    ("publish.yml", "publish-vibe-remote", "pypa/gh-action-pypi-publish@"),
    ("desktop-release.yml", "stage-macos", "desktop_release.py stage"),
    ("desktop-release.yml", "stage-rc-macos", "desktop_release.py stage"),
    ("desktop-release.yml", "stage-desktop", "desktop_release.py stage"),
    ("desktop-release.yml", "announce-stable", "github_release.py announce"),
])
def test_ios_proof_rechecked_at_each_publication(workflow, job_name, publish) -> None:
    # Exercise the resolved YAML (including aliases), not just a flag somewhere in the file.
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    job = jobs[job_name]
    assert job["permissions"]["actions"] in {"read", "write"}
    assert job["permissions"]["contents"] in {"read", "write"}
    steps = job["steps"]
    index, = [i for i, s in enumerate(steps) if any(publish in s.get(k, "") for k in ("uses", "run", "name"))]
    # Stable notes skip the RC-only upload and finalization steps.
    preceding = [s for s in steps[:index] if not (publish == "Update official release notes" and
                                                 s.get("if") == "startsWith(steps.tag.outputs.tag, 'gh-v')")]
    gate = preceding[-1]
    assert not gate.get("continue-on-error") and gate.get("if") in (None, steps[index].get("if"))
    checkout = next(s for s in reversed(preceding) if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["path"] == gate["working-directory"]
    assert {"scripts", "ios/scripts"} <= set(checkout["with"]["sparse-checkout"].split())
    env = gate["env"]
    desktop = workflow == "desktop-release.yml"
    assert env["GH_TOKEN"] == "${{ github.token }}"
    assert env["RELEASE_TAG"] == ("${{ inputs.tag }}" if desktop else "${{ needs.release-backstop.outputs.tag }}")
    source = "resolve-desktop-release" if desktop else "release-backstop"
    assert source in job["needs"] and env["SOURCE_SHA"] == "${{ needs." + source + ".outputs.source_sha }}"
    if workflow == "release_ai.yml":
        for field in ("job", "reason", "go"):
            assert env[f"RELEASE_UNVERIFIED_{field.upper()}"] == "${{ github.event.inputs.unverified_" + field + " }}"
    args = shlex.split(gate["run"])
    assert args == [
        "python3", "-ES", "scripts/ci_release_backstop.py",
        "--repository", "$GITHUB_REPOSITORY", "--tag", "$RELEASE_TAG",
        *(["--unverified-from-notes"] if desktop else []), "--allow-ancestor", "--expected-source-sha", "$SOURCE_SHA",
    ]


def test_publish_gate_ignores_editable_install_of_build_source(tmp_path: Path) -> None:
    # publish.yml installs the tagged source editable. Its .pth must not select the
    # tag's verifier when the dispatch is running a different workflow revision.
    job = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())["jobs"]["build"]
    gate, = [s for s in job["steps"] if "ci_release_backstop.py" in s.get("run", "")]
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = subprocess.check_output([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True)
    site_packages = Path(site.strip()).resolve()
    assert site_packages.is_relative_to(venv.resolve())
    (site_packages / "editable.pth").write_text(str(tmp_path) + "\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/__init__.py").write_text("raise RuntimeError('loaded tagged scripts')\n")
    args = shlex.split(gate["run"])
    subprocess.run([python, *args[1:args.index("--repository")], "--help"], cwd=ROOT, check=True)


def test_ios_mobile_captures_are_on_demand_and_bound_to_the_real_merged_bundle() -> None:
    # The dispatch/asset-path contract is the owning boundary: a static fixture
    # or an automatic PR trigger would silently mislabel expensive final captures.
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ios-mobile-captures.yml").read_text(encoding="utf-8")
    )
    assert set(workflow[True]) == {"workflow_dispatch"}
    assert workflow[True]["workflow_dispatch"]["inputs"]["source_sha"]["required"] is True
    steps = workflow["jobs"]["captures"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ inputs.source_sha }}"
    commands = "\n".join(step.get("run", "") for step in steps)
    assert 'git merge-base --is-ancestor "$SOURCE_SHA" origin/master' in commands
    assert 'git rev-parse HEAD' in commands
    assert commands.index("npm run build:mobile") < commands.index("build-for-testing")
    assert "diff -qr ios/Avibe/Resources/MobileApp" in commands
    assert "AvibeSheetFixture.app/MobileApp" in commands
    assert "-only-testing:AvibeSheetFixtureTests/RealBundleCaptureUITests" in commands
    assert "xcresulttool export attachments" in commands
    assert "CODE_SIGNING_ALLOWED=NO" in commands
    ios_gate = yaml.safe_load((ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8"))
    assert "simulator" not in ios_gate["jobs"]
    from ios.scripts.method_gate_plan import Policy
    owners = Policy.load().owners
    for method in (
        "AvibeSheetFixtureTests/RealBundleCaptureUITests/testInformationalMainThreadStallInputReceipts",
        "AvibeSheetFixtureTests/RealBundleCaptureUITests/testRealBundledPageCaptureMatrix",
    ):
        assert owners[method] == ("external", ".github/workflows/ios-mobile-captures.yml")


def test_ios_gate_builds_the_mobile_bundle_before_building_app_schemes() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8")
    )
    assert workflow["name"] == "ios-gate"
    assert "format('ios-gate drill {0}', inputs.source_sha)" in workflow["run-name"]
    assert "format('ios-gate rc {0}', inputs.source_sha)" in workflow["run-name"]
    assert set(workflow[True]) == {"workflow_dispatch"}
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"source_sha", "drill"}
    assert inputs["source_sha"]["required"] is True
    # PR / merge_group / master push lint.yml has zero iOS simulator jobs or placeholders.
    lint_jobs = _jobs()
    assert "ios-shell" not in lint_jobs
    assert "advisory-ios" not in lint_jobs
    assert "native_path_receipt" not in lint_jobs["changes"]["outputs"]
    assert "ios_fast_native" not in lint_jobs["changes"]["outputs"]
    mc_run = "\n".join(s.get("run", "") for s in lint_jobs["manifest-consistency"]["steps"])
    assert "tests/test_ios_method_gate.py" in mc_run
    assert "tests/test_ios_candidate_proof.py" in mc_run
    assert "tests/test_testflight_source_gate.py" in mc_run

    jobs = workflow["jobs"]
    assert set(jobs) == {
        "prepare",
        "gate-build",
        "gate-shard",
        "ios-gate-verdict",
    }
    assert "simulator" not in jobs

    # The 4-shard gate producer builds the mobile bundle before compiling Xcode schemes.
    steps = jobs["gate-build"]["steps"]
    setup_node, = [
        (index, step) for index, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/setup-node@")
    ]
    node_index, node_step = setup_node
    assert node_step["with"] == {
        "node-version": "26.13.1",
        "cache": "npm",
        "cache-dependency-path": "ui/package-lock.json",
    }
    prepare_index, prepare_step = next(
        (index, step) for index, step in enumerate(steps)
        if step.get("name") == "Prepare published iroh App artifact"
    )
    bundle_index, bundle_step = next(
        (index, step) for index, step in enumerate(steps)
        if step.get("name") == "Build bundled mobile UI"
    )
    verify_index, verify_step = next(
        (index, step) for index, step in enumerate(steps)
        if step.get("name") == "Verify bundled mobile UI"
    )
    generate_index, generate_step = next(
        (index, step) for index, step in enumerate(steps)
        if step.get("name") == "Generate the App's license notices"
    )
    assert prepare_index < node_index < bundle_index < generate_index < verify_index
    assert prepare_step["run"] == (
        "python3 ios/scripts/prepare_iroh_app.py stage --staging ios/Avibe/IrohLib"
    )
    assert generate_step["run"] == (
        "python3 ios/scripts/app_licenses.py generate --bundle ios/Avibe/Resources/MobileApp --support-zip ios/Avibe/IrohLib/IrohLib-support.zip"
    )
    assert bundle_step["working-directory"] == "ui"
    assert bundle_step["run"].splitlines() == ["npm ci", "npm run build:mobile"]
    assert verify_step["run"] == (
        "ios/scripts/verify_mobile_bundle.sh ios/Avibe/Resources/MobileApp"
    )

    # 4-shard gate topology: trusted prepare -> shared build -> 4 parallel workers without rebuild -> Linux verdict.
    gate_build = jobs["gate-build"]
    gate_shard = jobs["gate-shard"]
    gate_verdict = jobs["ios-gate-verdict"]
    assert gate_build["needs"] == "prepare"
    assert gate_build["runs-on"] == gate_shard["runs-on"] == "xcode-27"
    assert gate_verdict["runs-on"] == "ubuntu-latest"
    assert gate_shard["needs"] == ["prepare", "gate-build"]
    assert gate_shard["strategy"] == {"fail-fast": False, "max-parallel": 4, "matrix": {"shard": [0, 1, 2, 3]}}
    assert gate_verdict["needs"] == [
        "prepare",
        "gate-build",
        "gate-shard",
    ]
    assert gate_verdict["if"] == "always()"
    assert not any(job.get("continue-on-error") for job in jobs.values())

    build_steps = gate_build["steps"]
    build_step, = [s for s in build_steps if s.get("name") == "Build both simulator test schemes once"]
    prepare_gate, = [s for s in build_steps if s.get("id") == "prepare"]
    upload_gate, = [s for s in build_steps if s.get("id") == "products"]
    assert "for scheme in Avibe AvibeSheetFixture; do" in build_step["run"]
    assert '-derivedDataPath "$RUNNER_TEMP/AvibeDerivedData"' in build_step["run"]
    assert "build-for-testing" in build_step["run"]
    assert "python3 -m ios.scripts.method_gate prepare" in prepare_gate["run"]
    assert upload_gate["with"]["name"] == "ios-gate-input-${{ github.run_attempt }}"
    assert gate_build["outputs"] == {
        "plan": "${{ steps.prepare.outputs.plan }}",
        "products": "${{ steps.products.outputs.artifact-id }}",
        "build_attempt": "${{ github.run_attempt }}",
        "node_fixture_shards": "${{ steps.prepare.outputs.node_fixture_shards }}",
        "node_fixture": "${{ steps.node_fixture.outputs.artifact-id }}",
    }

    assert "build-for-testing" not in yaml.safe_dump(gate_shard)
    assert any("python3 -m ios.scripts.method_gate shard-node ${{ matrix.shard }}" in s.get("run", "") for s in gate_shard["steps"])
    assert any("python3 -m ios.scripts.method_gate collect ${{ matrix.shard }}" in s.get("run", "") for s in gate_shard["steps"])
    assert any("python3 -m ios.scripts.method_gate verdict" in s.get("run", "") for s in gate_verdict["steps"])
    assert "xctest_stall_retry" not in yaml.safe_dump(jobs)

    scheme = (
        ROOT / "ios/Avibe.xcodeproj/xcshareddata/xcschemes/Avibe.xcscheme"
    ).read_text(encoding="utf-8")
    assert 'parallelizable = "NO"' in scheme


@pytest.mark.parametrize("inventory", ["ordered", "reversed", "missing-runtime", "wrong-device", "unavailable"])
def test_ios_gate_selects_only_the_pinned_simulator(tmp_path: Path, inventory: str) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["gate-build"]["steps"]
    selection_index, selection = next(
        (index, step) for index, step in enumerate(steps)
        if step.get("name") == "Select the pinned iPhone 18 Pro / iOS 27.2 simulator"
    )
    assert steps[selection_index + 1]['name'] == 'Build both simulator test schemes once'
    boot_index = next(i for i, step in enumerate(steps) if step.get('name') == 'Boot the pinned simulator')
    boot = steps[boot_index]
    assert 'if' not in boot and not boot.get('continue-on-error')
    assert boot["run"].splitlines()[-1] == 'xcrun simctl bootstatus "$SIMULATOR_ID" -b'
    after_boot = steps[boot_index + 1:]
    assert after_boot[0]['id'] == 'prepare'
    assert 'python3 -m ios.scripts.method_gate prepare' in after_boot[0]['run']
    shell = selection["run"]
    subprocess.run(["bash", "-n"], input=shell, text=True, check=True)
    assert "python3 ios/scripts/select_simulator.py" in shell
    pinned = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
    devices = {
        "com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
            {"name": "iPhone 18 Pro", "isAvailable": True, "udid": "old"},
        ],
        pinned: [
            {"name": "iPhone 18 Pro", "isAvailable": True, "udid": "z"},
            {"name": "iPhone 18 Pro", "isAvailable": True, "udid": "a"},
        ],
    }
    if inventory == "reversed":
        devices = dict(reversed(list(devices.items())))
        devices[pinned].reverse()
    elif inventory == "missing-runtime":
        del devices[pinned]
    elif inventory == "wrong-device":
        for device in devices[pinned]:
            device["name"] = "iPhone 17"
    elif inventory == "unavailable":
        for device in devices[pinned]:
            device["isAvailable"] = False
    source = tmp_path / "simulators.json"
    source.write_text(json.dumps({"devices": devices}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "ios/scripts/select_simulator.py"), str(source)],
        env={**os.environ, "IOS_SIMULATOR_RUNTIME": pinned, "IOS_SIMULATOR_DEVICE": "iPhone 18 Pro"},
        capture_output=True, text=True, timeout=10,
    )
    if inventory in {"ordered", "reversed"}:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "a"
    else:
        assert result.returncode != 0
        assert result.stdout == ""
        assert f"No available iPhone 18 Pro simulator for {pinned}" in result.stderr


@pytest.mark.parametrize(("workflow_name", "cache_action"), [
    ("ios-gate", "actions/cache"),
    ("ios-optional-pr", "actions/cache/restore"),
])
def test_ios_gate_caches_verified_iroh_and_avoids_simulator_boot_io_contention(
    workflow_name: str, cache_action: str,
) -> None:
    workflow = yaml.safe_load(
        (ROOT / f".github/workflows/{workflow_name}.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["gate-build"]
    assert "permissions" not in workflow["jobs"]["gate-shard"]

    build_steps = workflow["jobs"]["gate-build"]["steps"]
    cache_steps = [
        (index, step) for index, step in enumerate(build_steps)
        if step.get("uses", "").startswith("actions/cache")
    ]
    assert len(cache_steps) == 1
    cache_index, cache_step = cache_steps[0]
    assert cache_step["uses"] == f"{cache_action}@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    assert cache_step["with"] == {
        "path": "ios/Avibe/IrohLib",
        "key": "ios-iroh-app-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('packaging/iroh-apple/release.json') }}",
    }
    assert "restore-keys" not in cache_step["with"]

    def step_index(steps: list[dict], name: str) -> int:
        return next(index for index, step in enumerate(steps) if step.get("name") == name)

    prepare_index = step_index(build_steps, "Prepare published iroh App artifact")
    build_setup_node_index, build_setup_node = next(
        (index, step) for index, step in enumerate(build_steps)
        if step.get("uses", "").startswith("actions/setup-node@")
    )
    assert build_setup_node["with"]["node-version"] == "26.13.1"
    build_mobile_ui_index = step_index(build_steps, "Build bundled mobile UI")
    build_licenses_index = step_index(build_steps, "Generate the App's license notices")
    build_verify_mobile_ui_index = step_index(build_steps, "Verify bundled mobile UI")
    build_select_index = step_index(build_steps, "Select the pinned iPhone 18 Pro / iOS 27.2 simulator")
    build_schemes_index = step_index(build_steps, "Build both simulator test schemes once")
    build_boot_index = step_index(build_steps, "Boot the pinned simulator")

    assert cache_index + 1 == prepare_index
    assert "if" not in build_steps[prepare_index]
    assert build_steps[prepare_index]["run"] == "python3 ios/scripts/prepare_iroh_app.py stage --staging ios/Avibe/IrohLib"
    assert (
        prepare_index
        < build_setup_node_index
        < build_mobile_ui_index
        < build_licenses_index
        < build_verify_mobile_ui_index
        < build_select_index
    )
    assert build_select_index + 1 == build_schemes_index
    assert build_schemes_index + 1 == build_boot_index
    build = build_steps[build_schemes_index]["run"]
    assert '-destination "platform=iOS Simulator,id=$SIMULATOR_ID"' in build
    assert "COMPILER_INDEX_STORE_ENABLE=NO" in build and "build-for-testing" in build
    assert "verify_iroh_app_product.sh" not in yaml.safe_dump(build_steps)
    assert "method_gate prepare" in build_steps[build_boot_index + 1]["run"]
    upload, = [step for step in build_steps if step.get("id") == "products"]
    assert upload["with"]["compression-level"] == 0

    shard_steps = workflow["jobs"]["gate-shard"]["steps"]
    shard_toolchain_index = step_index(shard_steps, "Check pinned Xcode toolchain")
    shard_select_index = step_index(shard_steps, "Select the pinned iPhone 18 Pro / iOS 27.2 simulator")
    shard_download_products = step_index(shard_steps, "Download prebuilt test products and gate plan")
    shard_inspect_node = step_index(shard_steps, "Inspect shard Node fixture requirement")
    shard_download_node = step_index(shard_steps, "Download sealed pinned Node fixture bundle (consumer shard only)")
    shard_setup_node_index = step_index(shard_steps, "Set up pinned Node (consumer shard fallback only)")
    assert shard_steps[shard_setup_node_index]["uses"].startswith("actions/setup-node@")
    assert shard_steps[shard_setup_node_index]["with"]["node-version"] == "26.13.1"
    shard_install_ui_index = step_index(shard_steps, "Install UI dependencies (consumer shard fallback only)")
    shard_boot_index = step_index(shard_steps, "Boot the pinned simulator")

    assert (
        shard_toolchain_index
        < shard_download_products
        < shard_inspect_node
        < shard_download_node
        < shard_setup_node_index
        < shard_install_ui_index
        < shard_select_index
        < shard_boot_index
    )
    assert shard_steps[shard_download_node]["if"] == "steps.shard_node.outputs.mode == 'artifact'"
    for index in (shard_setup_node_index, shard_install_ui_index):
        assert shard_steps[index]["if"] == "steps.shard_node.outputs.mode == 'setup'"
    assert shard_steps[shard_install_ui_index]["run"] == "npm ci"
    assert "method_gate collect" in shard_steps[shard_boot_index + 1]["run"]

    for steps, boot_index in ((build_steps, build_boot_index), (shard_steps, shard_boot_index)):
        checkout, = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
        assert checkout["with"] == {"ref": "${{ needs.prepare.outputs.source_sha }}", "fetch-depth": 1}
        assert not any("simctl boot" in step.get("run", "") for step in steps[:boot_index])
        boot = steps[boot_index]
        assert "if" not in boot and not boot.get("continue-on-error")
        assert boot["run"].splitlines() == [
            'xcrun simctl boot "$SIMULATOR_ID" || echo "Checking simulator readiness below."',
            'xcrun simctl bootstatus "$SIMULATOR_ID" -b',
        ]


@pytest.mark.parametrize("pin_state", ["pending", "published"])
def test_xcode_mobile_bundle_guard_is_actionable_and_checks_vite_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_state: str,
) -> None:
    from tests.test_app_licenses import archive, pending_pin, published_pin, support_members

    # Exercise the real scripts in a test-owned checkout. A repository pin promotion
    # must not turn this synthetic bundle test into a public-network download.
    fixture_root = tmp_path / "checkout"
    for relative in (
        "ios/scripts/verify_mobile_bundle.sh", "ios/scripts/app_licenses.py",
        "packaging/iroh-apple/license-sources.json", "scripts/cargo_notices.py",
    ):
        destination = fixture_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    pin = pending_pin()
    support_args = []
    if pin_state == "published":
        data = archive(support_members())
        support = tmp_path / "fixture-support.zip"
        support.write_bytes(data)
        pin = published_pin(data)
        support_args = ["--support-zip", str(support)]
    (fixture_root / "packaging/iroh-apple/release.json").write_text(json.dumps(pin), encoding="utf-8")
    # Subprocesses cannot accidentally reach public endpoints, even outside CI's
    # network namespace. The published fixture still checks its real size/hash.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    script = fixture_root / "ios/scripts/verify_mobile_bundle.sh"
    missing = subprocess.run(
        ["/bin/sh", str(script), str(tmp_path / "MobileApp")],
        capture_output=True,
        text=True,
    )
    assert missing.returncode == 1
    assert "npm run build:mobile" in missing.stderr

    bundle = tmp_path / "MobileApp"
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    (bundle / "mobile.html").write_text(
        '<script src="./assets/mobile.js"></script>'
        '<link href="./assets/mobile.css" rel="stylesheet">',
        encoding="utf-8",
    )
    (assets / "mobile.js").write_text("", encoding="utf-8")
    incomplete = subprocess.run(
        ["/bin/sh", str(script), str(bundle)],
        capture_output=True,
        text=True,
    )
    assert incomplete.returncode == 1
    assert "npm run build:mobile" in incomplete.stderr

    (assets / "mobile.css").write_text("", encoding="utf-8")
    unlicensed = subprocess.run(
        ["/bin/sh", str(script), str(bundle)],
        capture_output=True,
        text=True,
    )
    assert unlicensed.returncode == 1
    assert "app_licenses.py generate" in unlicensed.stderr

    (bundle / "licenses-web.json").write_text(json.dumps({"schema_version": 1, "packages": [
        {"name": "react", "version": "19.3.1", "license": "MIT", "files": [{"name": "LICENSE", "text": "MIT"}]},
    ]}), encoding="utf-8")
    generated = subprocess.run(
        [sys.executable, str(fixture_root / "ios/scripts/app_licenses.py"), "generate", "--bundle", str(bundle),
         *support_args],
        capture_output=True,
        text=True,
    )
    assert generated.returncode == 0, generated.stderr
    complete = subprocess.run(
        ["/bin/sh", str(script), str(bundle)],
        capture_output=True,
        text=True,
    )
    assert complete.returncode == 0, complete.stderr

    # Data left from another pin fails the guard rather than shipping stale notices.
    stale = json.loads((bundle / "licenses.json").read_text(encoding="utf-8"))
    stale["native"]["release_tag"] = "iroh-apple-v0.0.0-1"
    (bundle / "licenses.json").write_text(json.dumps(stale), encoding="utf-8")
    mismatched = subprocess.run(
        ["/bin/sh", str(script), str(bundle)],
        capture_output=True,
        text=True,
    )
    assert mismatched.returncode == 1
    assert "different iroh pin" in mismatched.stderr

    project = (ROOT / "ios/Avibe.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    target_phases = project.split("buildPhases = (", 1)[1].split(");", 1)[0]
    assert target_phases.index("Verify Mobile App Bundle") < target_phases.index("Sources")
    # User script sandboxing lets the phase read only its declared inputs.
    assert '"$(SRCROOT)/Avibe/Resources/MobileApp/licenses.json",' in project
    assert (
        'shellScript = "AVIBE_MOBILE_BUNDLE_EXISTENCE_ONLY=1 '
        '/bin/sh \\"$SRCROOT/scripts/verify_mobile_bundle.sh\\"'
    ) in project


def test_ios_app_builds_carry_their_webcredentials_domains() -> None:
    """Passkeys need these entitlements on every app build.

    avibe.bot is the account passkey's relying party, used natively.
    sandbox.avibe.bot is the Protected Vault passkey's, used by the sandbox in
    the web view. *.avibe.bot covers each Avibe's own address, the relying party
    of the passkey that lets in a new device; its association file is the one of
    avibe.bot. Simulator CI builds without signing, so a configuration that
    loses one still passes there while that passkey fails on a device. Each
    host's apple-app-site-association lists this app.
    """
    entitlements = plistlib.loads((ROOT / "ios/Avibe/Avibe.entitlements").read_bytes())
    assert entitlements == {
        "aps-environment": "development",
        "com.apple.developer.healthkit": True,
        "com.apple.developer.healthkit.background-delivery": True,
        "com.apple.developer.associated-domains": [
            "webcredentials:avibe.bot",
            "webcredentials:sandbox.avibe.bot",
            "webcredentials:*.avibe.bot",
        ],
        "com.apple.security.application-groups": ["group.bot.avibe.ios"],
        "keychain-access-groups": [
            "$(AppIdentifierPrefix)bot.avibe.ios",
            "$(AppIdentifierPrefix)bot.avibe.ios.push",
        ],
        # Sign in with Apple (owner, 2026-11-18); the App Store profile must grant it.
        "com.apple.developer.applesignin": ["Default"],
    }
    app_info = plistlib.loads((ROOT / "ios/Avibe/Resources/Info.plist").read_bytes())
    extension_info = plistlib.loads((ROOT / "ios/NotificationService/Info.plist").read_bytes())
    assert app_info["AVIBE_PUSH_KEYCHAIN_ACCESS_GROUP"] == (
        "$(AppIdentifierPrefix)bot.avibe.ios.push"
    )
    assert app_info["AVIBE_PRIVATE_KEYCHAIN_ACCESS_GROUP"] == (
        "$(AppIdentifierPrefix)bot.avibe.ios"
    )
    assert extension_info["AVIBE_PUSH_KEYCHAIN_ACCESS_GROUP"] == (
        "$(AppIdentifierPrefix)bot.avibe.ios.push"
    )

    project = (ROOT / "ios/Avibe.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    app_configurations = [
        block
        for block in project.split("isa = XCBuildConfiguration;")[1:]
        if "PRODUCT_BUNDLE_IDENTIFIER = bot.avibe.ios;" in block.split("name = ", 1)[0]
    ]
    assert len(app_configurations) == 2
    for block in app_configurations:
        assert "CODE_SIGN_ENTITLEMENTS = Avibe/Avibe.entitlements;" in block.split("name = ", 1)[0]


# The PR browser coverage contract: preserve these exact callers, including
# project and spec filters, rather than deriving expected coverage from the
# matrix. New consumers join this inventory together with their workflow command.
_BROWSER_COMMANDS = (
    "run test:safe-browser",
    "run test:show-system-entry",
    "run test:citations -- --project=desktop citations-egress.spec.ts",
    "run test:workbench-general -- --project=chromium --reporter=list version-update-check.spec.ts unacknowledged-send.spec.ts home-bound-pending-work.spec.ts",
    "run test:badge-triggers -- --project=desktop update-popover.spec.ts",
    "run test:vault-integrity -- --project=chromium integrity.spec.ts entry.spec.ts",
    "run test:onboarding-fidelity -- --project=chromium hub-ownership.spec.ts provider-gate.spec.ts mobile-otp.spec.ts",
    "run test:home-media -- media.spec.ts sheet-suspension.spec.ts",
    "run test:address-retired",
    "run test:vault-integrity -- --project=webkit integrity.spec.ts",
)

# Scheduled nightly browser coverage (non-gating layout, settings detail, and
# secondary-engine alignment suites moved out of PR/master lanes).
_NIGHTLY_BROWSER_COMMANDS = (
    "run test:chat-scroll",
    "run test:chat-selection",
    "run test:chat-interactions",
    "run test:inbox-return",
    "run test:chat-paging",
    "run test:project-order",
    "run test:workbench-general -- sidebar-floating.spec.ts desktop-window-chrome.spec.ts "
    "show-controls-cleanup.spec.ts composer-route-trigger.spec.ts skills-dialog.spec.ts bots.spec.ts "
    "project-expansion-return.spec.ts cocoon-script-editor.spec.ts geometry.spec.ts native-keyboard.spec.ts "
    "inbox-two.spec.ts topic-rows.spec.ts topic-row-swipe.spec.ts",
    "run test:workbench-general-build -- composer-mention-picker.spec.ts inbox-skeleton-loading.spec.ts "
    "page-file-failure.spec.ts",
    "run test:model-provider",
    "run test:web-fetch",
    "run test:voice-shortcut",
    "run test:home-media -- media-nightly.spec.ts sheet-suspension-nightly.spec.ts",
    "run test:onboarding-fidelity -- --project=chromium hub-ownership-narrow.spec.ts provider-gate-nightly.spec.ts lineup.spec.ts",
    "run test:onboarding-fidelity -- --project=webkit-narrow mobile-otp.spec.ts",
    "run test:pdf-preview",
    "run test:motion",
    "run test:citations -- --project=mobile --project=mobile-webkit citations-egress.spec.ts",
    "run test:citations -- citations.spec.ts",
    "run test:session-dot",
    "run test:badge-triggers -- --project=mobile --project=mobile-webkit update-popover.spec.ts",
    "run test:badge-triggers -- badges.spec.ts badges-zh-webkit.spec.ts",
    "run test:vault-integrity -- --project=webkit entry.spec.ts",
    "run test:vault-integrity -- --project=chromium entry-save-layout.spec.ts",
)


def _npm_suites(script: str) -> set[str]:
    return {line.split()[2] for line in script.splitlines() if line.strip().startswith("npm run test:")}


def _parse_playwright_slice(command: tuple[str, ...]) -> tuple[str, frozenset[str], frozenset[str]]:
    """Return (suite, projects, specs) for disjointness checks between gate and nightly."""
    assert command[:1] == ("run",)
    suite = command[1]
    extra = command[3:] if len(command) > 2 and command[2] == "--" else ()
    projects = frozenset(arg.split("=", 1)[1] for arg in extra if arg.startswith("--project="))
    specs = frozenset(arg for arg in extra if arg.endswith(".spec.ts"))
    return suite, projects, specs


def _slices_overlap(
    left: tuple[str, frozenset[str], frozenset[str]],
    right: tuple[str, frozenset[str], frozenset[str]],
) -> bool:
    l_suite, l_projects, l_specs = left
    r_suite, r_projects, r_specs = right
    if l_suite != r_suite:
        return False
    projects_overlap = not l_projects or not r_projects or bool(l_projects & r_projects)
    specs_overlap = not l_specs or not r_specs or bool(l_specs & r_specs)
    return projects_overlap and specs_overlap


def test_nightly_model_hub_regression_runs_only_suites_no_browser_lane_runs(tmp_path: Path) -> None:
    """Nightly runs every moved non-gating browser slice with zero overlap against PR/master lanes."""
    nightly = yaml.safe_load(
        (ROOT / ".github/workflows/model-hub-ui-regression.yml").read_text(encoding="utf-8")
    )
    triggers = nightly.get(True) or nightly.get("on") or {}
    assert set(triggers) == {"workflow_dispatch"}
    nightly_slot = (triggers["workflow_dispatch"] or {}).get("inputs", {}).get("nightly_slot", {})
    assert nightly_slot.get("type") == "string"
    assert nightly_slot.get("required") is False
    assert nightly_slot.get("default") == ""

    catalog_suites = set().union(*(
        _npm_suites(step.get("run", "")) for step in nightly["jobs"]["model-hub-ui"]["steps"]
    ))
    assert catalog_suites == {"test:model-catalog"}

    job = nightly["jobs"]["browser-nightly"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 45
    assert job["defaults"]["run"]["shell"] == "bash"
    assert job["needs"] == ["model-hub-ui", "pet-mini"]
    assert "!cancelled()" in job["if"] and "needs.pet-mini.result == 'failure'" in job["if"]
    assert not job.get("continue-on-error")
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["max-parallel"] == 2

    lock = json.loads((ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
    version = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert job["container"] == {
        "image": f"mcr.microsoft.com/playwright:v{version}-noble",
        "options": "--init --ipc=host",
    }

    steps = job["steps"]
    assert all(not step.get("continue-on-error") for step in steps)
    verify, = [step for step in steps if step.get("name") == "Verify preinstalled browsers"]
    assert not verify.get("if")
    assert "import { chromium, webkit } from 'playwright';" in verify["run"]
    assert "for (const engine of [chromium, webkit])" in verify["run"]
    all_step_runs = "\n".join(step.get("run", "") for step in steps)
    for forbidden in ("apt-get", "apt install", "playwright install", "playwright-apt"):
        assert forbidden not in all_step_runs

    run_step, = [step for step in steps if "${{ matrix.suites }}" in step.get("run", "")]
    assert run_step["working-directory"] == "ui"
    assert not run_step.get("if") and not run_step.get("continue-on-error")
    assert run_step["timeout-minutes"] == 30
    assert steps.index(verify) < steps.index(run_step)

    artifact = steps[-1]
    assert artifact["name"] == "Upload browser-nightly failure artifacts"
    assert artifact["if"] == "${{ failure() }}"
    assert artifact["with"]["path"].splitlines() == ["ui/e2e/.artifacts", "ui/e2e/.failed-suites"]
    assert artifact["with"]["include-hidden-files"] is True
    assert "${{ matrix.shard }}" in artifact["with"]["name"]

    legs = job["strategy"]["matrix"]["include"]
    assert len({leg["shard"] for leg in legs}) == len(legs) == 5
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls.jsonl"
    npm = binary / "npm"
    npm.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['NPM_CALLS'], 'a') as stream: stream.write(json.dumps(args) + '\\n')\n"
        "# Reuse one trace path, as successive slices of the same Playwright suite do.\n"
        "trace = Path('e2e/.artifacts/shared/trace.zip')\n"
        "trace.parent.mkdir(parents=True, exist_ok=True)\n"
        "trace.write_text(' '.join(args))\n"
        "sys.exit(json.loads(os.environ['SUITE_EXITS']).get(' '.join(args), 0))\n",
        encoding="utf-8",
    )
    npm.chmod(0o755)

    def run_script(script: str, exits: dict[str, int], cwd: Path):
        calls.write_text("", encoding="utf-8")
        cwd.mkdir()
        result = subprocess.run(
            [*_GITHUB_LINUX_SHELLS["bash"], "-c", script], cwd=cwd,
            env={
                **os.environ,
                "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
                "NPM_CALLS": str(calls),
                "SUITE_EXITS": json.dumps(exits),
            },
            capture_output=True, text=True, timeout=10,
        )
        return result, [tuple(json.loads(line)) for line in calls.read_text().splitlines()]

    observed_nightly: list[tuple[str, ...]] = []
    for leg in legs:
        rendered = run_step["run"].replace("${{ matrix.suites }}", leg["suites"])
        commands = [tuple(shlex.split(line)[1:]) for line in leg["suites"].splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
        assert commands, f"nightly shard {leg['shard']} must not be empty"
        names = [" ".join(command) for command in commands]
        cases = [{}, *({name: 17} for name in names)]
        if len(names) >= 3:
            cases.append({names[0]: 137, names[2]: 23})
        for case, exits in enumerate(cases):
            cwd = tmp_path / f"{leg['shard']}-{case}"
            result, calls_seen = run_script(rendered, exits, cwd)
            assert calls_seen == commands, (leg["shard"], result.stdout, result.stderr)
            if not exits:
                observed_nightly.extend(calls_seen)
            statuses = [f"exit={exits.get(name, 0)} command=npm {name}" for name in names]
            lines = result.stdout.splitlines()
            for line, status in zip(lines[:-1], statuses, strict=True):
                assert re.fullmatch(r"CI_BROWSER_SUITE seconds=\d+ " + re.escape(status), line)
            assert lines[-1] == "CI_BROWSER_SHARD_SUMMARY | " + " | ".join(statuses)
            assert result.returncode == next((exits[name] for name in names if name in exits), 0)
            for index, name in enumerate(names, 1):
                if name in exits:
                    trace = cwd / f"e2e/.failed-suites/{index}/shared/trace.zip"
                    assert trace.read_text() == name

    expected_nightly = [tuple(shlex.split(command)) for command in _NIGHTLY_BROWSER_COMMANDS]
    assert Counter(observed_nightly) == Counter(expected_nightly)

    gate_commands = [tuple(shlex.split(command)) for command in _BROWSER_COMMANDS]
    gate_slices = [_parse_playwright_slice(command) for command in gate_commands]
    nightly_slices = [_parse_playwright_slice(command) for command in observed_nightly]
    gate_suites = {suite for suite, _, _ in gate_slices}
    nightly_browser_suites = {suite for suite, _, _ in nightly_slices}
    for dedicated in ("test:model-catalog", "test:pet-mini"):
        assert dedicated not in gate_suites
        assert dedicated not in nightly_browser_suites
    for g_cmd, g_slice in zip(gate_commands, gate_slices, strict=True):
        for n_cmd, n_slice in zip(observed_nightly, nightly_slices, strict=True):
            assert not _slices_overlap(g_slice, n_slice), (g_cmd, n_cmd)

    # Named gate invariants: Vault integrity WebKit (19), retired-address WebKit (3, 0 skip),
    # Chromium citation zero-egress, and U1 update-check contract stay gated.
    assert "run test:vault-integrity -- --project=webkit integrity.spec.ts" in _BROWSER_COMMANDS
    assert "run test:address-retired" in _BROWSER_COMMANDS
    assert "run test:citations -- --project=desktop citations-egress.spec.ts" in _BROWSER_COMMANDS
    assert "test.skip" not in (ROOT / "ui/e2e/address-retired/retired.spec.ts").read_text(encoding="utf-8")
    assert "retired.chromium-headers.spec.ts" in (
        ROOT / "ui/playwright.address-retired.config.ts"
    ).read_text(encoding="utf-8")

    smoke = yaml.safe_load(
        (ROOT / ".github/workflows/ui-browser-main-flow-smoke.yml").read_text(encoding="utf-8")
    )
    u1_steps = "\n".join(step.get("run", "") for step in smoke["jobs"]["update-check-contract-u1"]["steps"])
    assert "npm run test:workbench-general -- --project=chromium version-update-check.spec.ts" in u1_steps


def test_browser_matrix_runs_complete_disjoint_commands_and_propagates_each_failure(tmp_path: Path) -> None:
    """Execute actual workflow commands: scheduling must not drop/duplicate work or swallow an exit code.

    Structural scheduling tests do not cover the selections or the timing
    wrapper. A recording npm replaces only the expensive external suites.
    """
    job = _jobs()["ui-browser-checks"]
    assert job["strategy"]["fail-fast"] is False
    legs = job["strategy"]["matrix"]["include"]
    assert len({leg["lane"] for leg in legs}) == len(legs) == 5
    step, = [step for step in job["steps"] if "${{ matrix.suites }}" in step.get("run", "")]
    scripts = [step["run"].replace("${{ matrix.suites }}", leg["suites"]) for leg in legs]
    expected = [tuple(shlex.split(command)) for command in _BROWSER_COMMANDS]
    assert step["working-directory"] == "ui"
    assert not step.get("if") and not step.get("continue-on-error")
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls.jsonl"
    npm = binary / "npm"
    npm.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "with open(os.environ['NPM_CALLS'], 'a') as stream: stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(17 if sys.argv[1:] == json.loads(os.environ['FAIL_COMMAND']) else 0)\n",
        encoding="utf-8",
    )
    npm.chmod(0o755)

    def run(script: str, failing: tuple = ()):
        calls.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-e", "-c", script], cwd=tmp_path,
            env={**os.environ, "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
                 "NPM_CALLS": str(calls), "FAIL_COMMAND": json.dumps(failing)},
            capture_output=True, text=True, timeout=10,
        )
        return result, [tuple(json.loads(line)) for line in calls.read_text().splitlines()]

    observed = []
    for script in scripts:
        result, commands = run(script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands, "No applicable matrix lane may silently do no work"
        observed.extend(commands)
        for command in commands:
            failed, _ = run(script, command)
            assert failed.returncode == 17, (command, failed.stdout, failed.stderr)
            assert "exit=17 command=npm " + " ".join(command) in failed.stdout
    assert Counter(observed) == Counter(expected)


def test_pet_mini_runs_full_engine_shard_matrix_on_nightly_only(tmp_path: Path) -> None:
    """PR/master browser gate runs zero pet-mini; scheduled nightly runs all 4 project/shard legs with failure visibility."""
    config_text = (ROOT / "ui/playwright.pet-mini.config.ts").read_text(encoding="utf-8")
    assert re.search(r"\bfullyParallel:\s*true\b", config_text)
    assert re.search(r"\bworkers:\s*1\b", config_text)
    assert re.search(r"\bretries:\s*0\b", config_text)
    projects_block = re.search(r"projects:\s*\[(?P<body>.*?)\]", config_text, re.DOTALL)
    assert projects_block is not None
    declared_projects = re.findall(r"name:\s*['\"]([^'\"]+)['\"]", projects_block.group("body"))
    assert declared_projects == ["chromium", "webkit"]

    # PR/master browser gate has zero pet-mini commands, and no other workflow duplicates it.
    pr_legs = _jobs()["ui-browser-checks"]["strategy"]["matrix"]["include"]
    for leg in pr_legs:
        commands = [
            line.strip() for line in leg["suites"].splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert commands, f"lane {leg['lane']} must not be empty"
        assert all("test:pet-mini" not in command for command in commands), (leg["lane"], commands)
    workflows_with_pet_mini = [
        path.name
        for path in sorted((ROOT / ".github/workflows").iterdir())
        if path.suffix in {".yml", ".yaml"} and "test:pet-mini" in path.read_text(encoding="utf-8")
    ]
    assert workflows_with_pet_mini == ["model-hub-ui-regression.yml"]

    nightly = yaml.safe_load(
        (ROOT / ".github/workflows/model-hub-ui-regression.yml").read_text(encoding="utf-8")
    )
    triggers = nightly.get(True) or nightly.get("on") or {}
    assert set(triggers) == {"workflow_dispatch"}
    nightly_slot = (triggers["workflow_dispatch"] or {}).get("inputs", {}).get("nightly_slot", {})
    assert nightly_slot.get("type") == "string"
    assert nightly_slot.get("required") is False
    assert nightly_slot.get("default") == ""

    job = nightly["jobs"]["pet-mini"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 45
    assert job["defaults"]["run"]["shell"] == "bash"
    assert job["needs"] == ["model-hub-ui"]
    assert "!cancelled()" in job["if"] and "needs.model-hub-ui.result == 'failure'" in job["if"]
    assert not job.get("continue-on-error")
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["max-parallel"] == 2

    lock = json.loads((ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
    version = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert job["container"] == {
        "image": f"mcr.microsoft.com/playwright:v{version}-noble",
        "options": "--init --ipc=host",
    }

    steps = job["steps"]
    assert all(not step.get("continue-on-error") for step in steps)
    verify, = [step for step in steps if step.get("name") == "Verify preinstalled browsers"]
    assert not verify.get("if")
    assert "import { chromium, webkit } from 'playwright';" in verify["run"]
    assert "for (const engine of [chromium, webkit])" in verify["run"]
    all_step_runs = "\n".join(step.get("run", "") for step in steps)
    for forbidden in ("apt-get", "apt install", "playwright install", "playwright-apt"):
        assert forbidden not in all_step_runs

    run_step, = [step for step in steps if "npm run test:pet-mini" in step.get("run", "")]
    assert run_step["working-directory"] == "ui"
    assert not run_step.get("if") and not run_step.get("continue-on-error")
    assert steps.index(verify) < steps.index(run_step)

    artifact = steps[-1]
    assert artifact["name"] == "Upload pet-mini failure artifacts"
    assert artifact["if"] == "${{ failure() }}"
    assert artifact["with"]["path"] == "ui/e2e/.artifacts"
    assert "${{ matrix.project }}" in artifact["with"]["name"]
    assert "${{ matrix.shard_id }}" in artifact["with"]["name"]

    legs = job["strategy"]["matrix"]["include"]
    assert len(legs) == 4
    shards_by_project: dict[str, list[tuple[int, int]]] = {project: [] for project in declared_projects}
    artifact_keys: set[tuple[str, str]] = set()
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls.jsonl"
    npm = binary / "npm"
    npm.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "with open(os.environ['NPM_CALLS'], 'a') as stream: stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(17 if os.environ.get('FAIL') == '1' else 0)\n",
        encoding="utf-8",
    )
    npm.chmod(0o755)

    for leg in legs:
        project = leg["project"]
        shard = leg["shard"]
        shard_id = leg["shard_id"]
        assert project in shards_by_project
        assert "/" not in shard_id
        artifact_keys.add((project, shard_id))
        match = re.fullmatch(r"(\d+)/(\d+)", shard)
        assert match is not None, shard
        shards_by_project[project].append((int(match.group(1)), int(match.group(2))))

        rendered = (
            run_step["run"]
            .replace("${{ matrix.project }}", project)
            .replace("${{ matrix.shard }}", shard)
        )
        expected_cmd = ("run", "test:pet-mini", "--", f"--project={project}", f"--shard={shard}")
        calls.write_text("", encoding="utf-8")
        ok = subprocess.run(
            ["bash", "-e", "-c", rendered], cwd=tmp_path,
            env={**os.environ, "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}", "NPM_CALLS": str(calls)},
            capture_output=True, text=True, timeout=10,
        )
        assert ok.returncode == 0, ok.stdout + ok.stderr
        recorded = [tuple(json.loads(line)) for line in calls.read_text().splitlines()]
        assert recorded == [expected_cmd]

        failed = subprocess.run(
            ["bash", "-e", "-c", rendered], cwd=tmp_path,
            env={
                **os.environ,
                "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
                "NPM_CALLS": str(calls),
                "FAIL": "1",
            },
            capture_output=True, text=True, timeout=10,
        )
        assert failed.returncode == 17, (leg, failed.stdout, failed.stderr)
        assert "exit=17 command=npm " + " ".join(expected_cmd) in failed.stdout

    assert len(artifact_keys) == 4
    for project, shards in shards_by_project.items():
        assert sorted(shards) == [(1, 2), (2, 2)], (project, shards)


def test_windows_platform_checks_route_prs_and_always_run_on_master() -> None:
    jobs = _jobs()
    assert jobs["windows-model-hub"]["needs"] == ["changes", "build-linux-artifacts"]
    assert jobs["windows-model-hub"]["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['windows-model-hub'] == 'run'"
    assert jobs["windows-control-ipc"]["needs"] == ["changes", "build-linux-artifacts"]
    assert jobs["windows-control-ipc"]["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['windows-control-ipc'] == 'run'"
    skill_step = next(
        step for step in jobs["windows-control-ipc"]["steps"]
        if step.get("name") == "Verify Skill discovery keeps real directory identities"
    )
    assert "tests/test_managed_skills.py" in skill_step["run"]
    assert "zero_directory_entry_identities" in skill_step["run"]
    ipc_steps = jobs["windows-control-ipc"]["steps"]
    mutation_step = next(step for step in ipc_steps if step.get("name") == "Verify CLI mutations over Windows control IPC")
    assert "tests/test_cli_mutation_control_requests.py" in mutation_step["run"]
    assert not mutation_step.get("if") and not mutation_step.get("continue-on-error")
    vault_step = next(step for step in ipc_steps if step.get("name") == "Verify Vault waiter and Show snapshot on Windows")
    assert "tests/test_show_vault.py" in vault_step["run"]
    assert "tests/test_vault_control_requests.py" in vault_step["run"]
    assert not vault_step.get("if") and not vault_step.get("continue-on-error")
    node = next(step for step in ipc_steps if step.get("uses", "").startswith("actions/setup-node@"))
    assert node["with"]["node-version"] == "26.13.1"
    install = next(step for step in ipc_steps if step.get("name") == "Install package and focused test dependency")
    assert "pytest-asyncio" in install["run"]
    assert "uv pip install --system" in install["run"]
    wmh_steps = jobs["windows-model-hub"]["steps"]
    wmh_install = next(step for step in wmh_steps if step.get("name") == "Install package and test dependency")
    assert "uv pip install --system --python $env:AVIBE_CI_PYTHON" in wmh_install["run"]
    agent_cache = next(step for step in jobs["windows-agent"]["steps"] if step.get("uses", "").startswith("actions/cache@"))
    for win_job_name, win_steps in (("windows-model-hub", wmh_steps), ("windows-control-ipc", ipc_steps)):
        uv_env = next(step for step in win_steps if step.get("name") == "Point uv at the saved cache")
        assert r"UV_CACHE_DIR=$HOME\.cache\uv" in uv_env["run"], win_job_name
        uv_restore = next(
            step for step in win_steps
            if step.get("uses", "").startswith("actions/cache/restore@")
            and step.get("with", {}).get("path") == "~/.cache/uv"
        )
        assert uv_restore["with"]["path"] == agent_cache["with"]["path"], win_job_name
        assert uv_restore["with"]["key"] == agent_cache["with"]["key"], win_job_name
    assert jobs["windows-agent"]["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['windows-agent'] == 'run'"

    smoke = jobs["windows-install-smoke-runners"]
    assert smoke["strategy"]["matrix"]["runner"] == ["windows-latest", "windows-11-arm"]
    smoke_steps = {step["name"]: step for step in smoke["steps"] if "name" in step}
    assert "if" not in smoke_steps["Run Windows installer smoke test"]
    assert jobs["windows-install-smoke"]["needs"] == [
        "changes", "windows-install-smoke-runners", "web-fetch-runtime", "macos-native-checks",
        "windows-agent", "windows-model-hub", "windows-control-ipc",
    ]
    assert jobs["windows-install-smoke"]["if"] == "always() && needs.changes.outputs.portfolio != 'true'"


def test_windows_agent_isolates_the_full_arm_installer_regardless_of_smoke() -> None:
    from scripts.ci_scenario_evidence import matrix_size

    job = _jobs()["windows-agent"]
    assert job["timeout-minutes"] == "${{ matrix.minutes }}"
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"] == {"include": [
        {"os": "windows-latest", "suite": "agent", "minutes": 20},
        {"os": "windows-11-arm", "suite": "agent", "minutes": 20},
        {"os": "windows-11-arm", "suite": "installer", "minutes": 30},
    ]}
    assert matrix_size(job) == 3  # scenario-evidence must expect the extra JUnit artifact
    steps = job["steps"]
    assert not any(step.get("continue-on-error") for step in steps)
    installer = "tests/test_windows_install_release.py"
    checks = [step for step in steps if "python -m pytest" in step.get("run", "")]
    release, = [step for step in checks if installer in step["run"]]
    assert release["if"] == "matrix.os == 'windows-latest' || matrix.suite == 'installer'"
    assert shlex.split(release["run"])[3:] == ["-v", "-ra", "--durations=0", "--durations-min=0", installer]
    agent = [step for step in checks if step is not release]
    assert all(step["if"] == "matrix.suite == 'agent'" for step in agent)
    assert {"tests/test_install_network_guidance.py", "tests/test_install_status.py", "tests/test_watch_worker.py"} <= {
        token for step in agent for token in shlex.split(step["run"])
    }


def test_install_suites_run_independently_without_losing_checks() -> None:
    jobs = _jobs()
    shards = jobs["install-upgrade-shards"]
    macos = jobs["macos-native-checks"]
    assert shards["strategy"]["fail-fast"] is False
    suites = shards["strategy"]["matrix"]["suite"]
    assert len(suites) == len(set(suites)) == 1
    assert shards["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['install-upgrade-shards'] == 'run'"
    assert not shards.get("continue-on-error")
    assert all(not step.get("continue-on-error") for step in shards["steps"])
    steps = {step["name"]: step for step in shards["steps"] if "name" in step}
    macos_steps = {step["name"]: step for step in macos["steps"] if "name" in step}
    safety = macos_steps["Verify Python 3.15 acceptance harness isolation on macOS"]
    assert safety["if"] == "matrix.target == 'macos-15' && fromJSON(needs.changes.outputs.macos_native_checks)['installer'] == 'run'"
    assert "pytest -q tests/test_python315_install_regression.py" in safety["run"]
    assert not steps["Install package and test dependencies"].get("if")
    test_steps = [steps["Run install and upgrade regressions"]]
    for suite in suites:
        selected = [step for step in test_steps if step["if"] == f"matrix.suite == '{suite}' && runner.os == 'Linux'"]
        assert len(selected) == 1, f"Every suite must select exactly one regression command: {suite}"
    # The installer consumes the built core wheel.
    prepare = steps["Prepare Show Runtime manifest for fixture wheels"]
    assert prepare.get("if") == "runner.os == 'Linux'"
    assert "python scripts/prepare_local_show_runtime_manifest.py" in prepare["run"]
    for test_file in (
        "tests/test_upgrade_flow.py", "tests/test_install_script.py",
        "tests/e2e/test_install_command.py",
    ):
        assert test_file in test_steps[0]["run"]
    assert "docker info" in test_steps[0]["run"]
    assert shards["strategy"]["matrix"]["runner"] == ["ubuntu-latest"]
    acceptance = steps["Verify Python 3.15 locked install and public 3.2.5 upgrade"]
    assert not acceptance.get("if") and not acceptance.get("continue-on-error")
    assert "scripts/python315_install_regression.py" in acceptance["run"]
    assert any(step.get("with", {}).get("python-version") == "3.15" for step in shards["steps"])
    macos_acceptance = macos_steps["Verify Python 3.15 locked install and public 3.2.5 upgrade"]
    assert macos_acceptance["if"] == "matrix.target == 'macos-15' && fromJSON(needs.changes.outputs.macos_native_checks)['installer'] == 'run'"
    assert not macos_acceptance.get("continue-on-error")
    assert "scripts/python315_install_regression.py" in macos_acceptance["run"]
    assert any(step.get("with", {}).get("python-version") == "3.15" for step in macos["steps"])
    windows = jobs["windows-install-smoke-runners"]
    windows_acceptance = next(step for step in windows["steps"] if step.get("name") == acceptance["name"])
    matrix = windows["strategy"]["matrix"]
    assert matrix["runner"] == ["windows-latest", "windows-11-arm"]
    assert windows_acceptance["if"] == "matrix.runner == 'windows-latest'"
    # Tie every referenced matrix key to the actual job, not a copied string.
    for step in windows["steps"]:
        if step.get("id") == "windows_python315" or step is windows_acceptance:
            key = step["if"].split("matrix.", 1)[1].split()[0]
            assert key in matrix
    assert "scripts/python315_install_regression.py" in windows_acceptance["run"]
    assert "$LASTEXITCODE -ne 0" in windows_acceptance["run"]
    native = next(step for step in windows["steps"] if step.get("name") == "Verify native vibe.exe deferred self-upgrade")
    assert not native.get("if") and not native.get("continue-on-error")
    assert "-m scripts.windows_launcher_upgrade_regression --wheel $wheel" in native["run"]
    assert "$LASTEXITCODE -ne 0" in native["run"]
    assert jobs["install-upgrade-regression"]["needs"] == ["changes", "install-upgrade-shards", "macos-native-checks"]


def test_distribution_contracts_consume_same_run_artifacts_without_fencing_other_installers() -> None:
    jobs = _jobs()
    build = jobs["build-linux-artifacts"]
    installers = jobs["install-upgrade-shards"]
    uploads = {
        step["with"]["name"]: step
        for step in build["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")
    }
    assert uploads["vibe-wheel-linux"]["with"]["path"] == "dist/*.whl"
    companion = uploads["vibe-package-contracts-linux"]
    assert set(companion["with"]["path"].splitlines()) == {
        "dist/*.tar.gz",
    }
    assert companion["with"]["if-no-files-found"] == "error"
    assert not companion.get("if") and not companion.get("continue-on-error")
    downloads = [
        step for step in installers["steps"]
        if step.get("with", {}).get("name") == "vibe-package-contracts-linux"
    ]
    download, = downloads
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["if"] == "matrix.suite == 'installer'"
    assert download["with"] == {"name": "vibe-package-contracts-linux", "path": "dist"}
    assert not download.get("continue-on-error")
    owners = [
        (name, step) for name, job in jobs.items() for step in job.get("steps", [])
        if "tests/test_distribution_artifacts.py" in step.get("run", "")
    ]
    (owner, contracts), = owners
    assert owner == "install-upgrade-shards"
    assert contracts["if"] == "matrix.suite == 'installer' && runner.os == 'Linux'"
    assert installers["strategy"]["matrix"]["suite"].count("installer") == 1
    assert installers["steps"].index(download) < installers["steps"].index(contracts)
    build_environment = next(step["env"] for step in build["steps"] if step.get("name") == "Build package artifact")
    assert contracts["env"] == {"AVIBE_PACKAGE_CONTRACT_VERSION": build_environment["AVIBE_PACKAGE_CONTRACT_VERSION"]}
    assert 'AVIBE_CORE_WHEEL="$(ls dist/avibe_os-*.whl)"' in contracts["run"]
    assert 'AVIBE_CORE_SDIST="$(ls dist/avibe_os-*.tar.gz)"' in contracts["run"]
    assert "pytest tests/test_distribution_artifacts.py -v -ra" in contracts["run"]
    assert not contracts.get("continue-on-error")
    assert jobs["install-upgrade-regression"]["needs"] == ["changes", "install-upgrade-shards", "macos-native-checks"]
    assert jobs["windows-install-smoke-runners"]["needs"] == ["changes", "build-linux-artifacts"]
    # Branch protection requires `windows-install-smoke`; the per-runner matrix
    # reports under other names, so the required name gates on all of them.
    assert jobs["windows-install-smoke"]["needs"] == [
        "changes", "windows-install-smoke-runners", "web-fetch-runtime", "macos-native-checks",
        "windows-agent", "windows-model-hub", "windows-control-ipc",
    ]
    assert jobs["windows-install-smoke"]["if"] == "always() && needs.changes.outputs.portfolio != 'true'"


@pytest.mark.parametrize(("pytest_exit", "summary"), [(0, "21 passed"), (1, "1 failed"), (0, "14 passed, 7 skipped")])
def test_distribution_contract_command_fails_on_errors_and_skips(tmp_path, pytest_exit, summary):
    for directory, filename in (("dist", "avibe_os-test.whl"), ("dist", "avibe_os-test.tar.gz")):
        (tmp_path / directory).mkdir(exist_ok=True)
        (tmp_path / directory / filename).touch()
    binary = tmp_path / "bin"
    binary.mkdir()
    pytest_stub = binary / "pytest"
    pytest_stub.write_text(f"#!/bin/sh\nprintf '%s\\n' '{summary}'\nexit {pytest_exit}\n")
    pytest_stub.chmod(0o755)
    step = next(
        step for step in _jobs()["install-upgrade-shards"]["steps"]
        if step.get("name") == "Verify built distribution contracts"
    )
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path,
        env={**os.environ, "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)},
        capture_output=True, text=True,
    )
    assert (result.returncode == 0) == (pytest_exit == 0 and "skipped" not in summary), result.stdout + result.stderr


def test_hosted_wire_gate_judges_a_pull_requests_engine_change_and_blocks_merge(tmp_path: Path) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text())
    jobs = workflow["jobs"]
    job = jobs["model-hub-hosted-wire"]
    # A failure reaches branch protection through the required aggregate.
    assert "model-hub-hosted-wire" in jobs["unit-tests"]["needs"]
    # Labeling re-runs the gate, which reads the labels as they are when it runs.
    assert {"labeled", "unlabeled"} <= set(workflow[True]["pull_request"]["types"])
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert job["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    steps = job["steps"]
    detect = next(index for index, step in enumerate(steps) if step.get("id") == "manifest")
    for step in steps[detect + 1:]:
        assert "steps.manifest.outputs.changed == 'true'" in step["if"], step
    gate, = [step for step in steps if "scripts/model_hub_hosted_wire_gate.py" in step.get("run", "")]
    assert '--base "$BASE_SHA"' in gate["run"] and '--pull-request "$PR_NUMBER"' in gate["run"]
    # The downloaded engines and the cases run where only loopback answers.
    assert gate["run"].split().count("--loopback-only") == 1
    assert gate["env"] == {"GH_TOKEN": "${{ github.token }}", "PR_NUMBER": "${{ github.event.pull_request.number }}"}

    repo = tmp_path / "repo"
    manifest = repo / "vibe/model_hub_runtime/cliproxyapi_manifest.json"
    manifest.parent.mkdir(parents=True)

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit() -> str:
        git("add", "-A")
        git("-c", "user.name=CI Fixture", "-c", "user.email=ci@example.invalid", "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sleep_stub = bin_dir / "sleep"
    sleep_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep_stub.chmod(0o755)

    def changed(base: str, head: str, event: str = "pull_request") -> tuple[int, str]:
        git("checkout", "-q", head)
        output = tmp_path / "output"
        output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", steps[detect]["run"]], cwd=repo,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "BASE_SHA": base,
                "GITHUB_EVENT_NAME": event,
                "GITHUB_OUTPUT": str(output),
            },
            capture_output=True, text=True,
        )
        return result.returncode, output.read_text()

    git("init", "-q")
    manifest.write_text('{"asset_release_tag": "model-hub-engine-v8.0.23-3"}\n')
    base = commit()
    (repo / "README.md").write_text("unrelated\n")
    unrelated = commit()
    manifest.write_text('{"asset_release_tag": "model-hub-engine-v8.0.28-1"}\n')
    engine = commit()

    assert changed(base, unrelated) == (0, "changed=false\n")
    assert changed(base, engine) == (0, "changed=true\n")
    # The label lives on the pull request, so a push is not judged again.
    assert changed("", engine, event="push") == (0, "changed=false\n")
    # An unreachable or missing base fails the job; it never reads as "unchanged".
    for missing in ("0" * 40, ""):
        status, output = changed(missing, engine)
        assert status != 0 and output == ""


def test_every_linux_engine_e2e_runner_has_only_loopback() -> None:
    """Hosted and engine E2E cases start a real engine; on Linux only the namespace keeps it off the network."""
    release = yaml.safe_load((ROOT / ".github/workflows/model-hub-e2e.yml").read_text())
    runs = [step["run"] for job in release["jobs"].values() for step in job["steps"] if "e2e_model_hub" in step.get("run", "")]
    assert runs, "the release E2E runs no engine scenarios"
    for run in runs:
        assert run.lstrip().startswith("bash scripts/ci_loopback_only.sh python -m pytest -m e2e_model_hub"), run
    gate, = [step for step in _jobs()["model-hub-hosted-wire"]["steps"]
             if "scripts/model_hub_hosted_wire_gate.py" in step.get("run", "")]
    assert "--loopback-only" in gate["run"].split()


# How GitHub runs a step's script on Linux: the default shell has no pipefail;
# `shell: bash` adds it (docs: "Defaults: bash -e {0}" vs "bash --noprofile --norc -eo pipefail {0}").
_GITHUB_LINUX_SHELLS = {
    None: ["bash", "-e"],
    "bash": ["bash", "--noprofile", "--norc", "-eo", "pipefail"],
}


def _workflow_steps():
    for workflow in sorted((ROOT / ".github/workflows").iterdir()):
        if workflow.suffix not in {".yml", ".yaml"}:
            continue
        data = yaml.safe_load(workflow.read_text())
        default = ((data.get("defaults") or {}).get("run") or {}).get("shell")
        for job_id, job in (data.get("jobs") or {}).items():
            job_default = ((job.get("defaults") or {}).get("run") or {}).get("shell") or default
            for step in job.get("steps") or []:
                yield workflow.name, job_id, step, step.get("shell") or job_default


def test_release_publishers_do_not_replace_latest_product_release() -> None:
    """Runtime assets must not displace the stable product release as GitHub's Latest.

    Product stable promotion belongs to scripts/github_release.py finalize and
    is covered by test_github_release.py; direct workflow publishers opt out.
    """
    unguarded = []
    for workflow, job_id, step, _ in _workflow_steps():
        location = f"{workflow} {job_id}: {step.get('name')}"
        if step.get("uses", "").startswith("softprops/action-gh-release@"):
            if str((step.get("with") or {}).get("make_latest")).lower() != "false":
                unguarded.append(location)
        # Join shell continuations, but never borrow --latest=false from another
        # command (including another create in the same step) or from a comment.
        for line in (step.get("run") or "").replace("\\\n", "").splitlines():
            if "gh" not in line or "create" not in line:
                continue
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            tokens = list(lexer)
            for index in range(len(tokens) - 2):
                if tokens[index:index + 3] != ["gh", "release", "create"]:
                    continue
                arguments = []
                for token in tokens[index + 3:]:
                    if all(char in ";&|()" for char in token):
                        break
                    arguments.append(token)
                latest = [arg for arg in arguments if arg == "--latest" or arg.startswith("--latest=")]
                if latest != ["--latest=false"]:
                    unguarded.append(location)
    assert not unguarded, f"Release publishers must explicitly opt out of Latest: {unguarded}"


def test_steps_that_tee_a_command_keep_its_exit_status() -> None:
    """A `cmd | tee log` pipeline exits with tee's status unless pipefail is on, hiding cmd's failure."""

    unguarded = [
        f"{workflow} {job_id}: {step.get('name')}"
        for workflow, job_id, step, shell in _workflow_steps()
        if "| tee" in (step.get("run") or "")
        and shell != "bash"
        and "pipefail" not in (step.get("run") or "")
    ]
    assert unguarded == []


RELEASE_E2E_SHARDS = ("model-hub-e2e-wire-mock", "model-hub-e2e-remaining")


@pytest.mark.parametrize("shard", RELEASE_E2E_SHARDS)
@pytest.mark.parametrize(
    ("pytest_exit", "evidence_exit", "expected"),
    [(0, 0, 0), (1, 0, 1), (0, 1, 1), (2, 1, 2)],
    ids=["green", "pytest-failed", "evidence-failed", "both-failed"],
)
def test_release_e2e_gate_fails_when_its_tests_or_evidence_fail(
    tmp_path: Path, shard: str, pytest_exit: int, evidence_exit: int, expected: int,
) -> None:
    """Each release E2E shard step, run as GitHub runs it, exits with pytest's failure, else the gate's.

    Its pytest output goes through `| tee`; before the step ran with pipefail every
    failing release E2E run (three cases from 2026-10-27) still concluded success.
    """

    release = yaml.safe_load((ROOT / ".github/workflows/model-hub-e2e.yml").read_text())
    step, = [step for step in release["jobs"][shard]["steps"] if "e2e_model_hub" in step.get("run", "")]
    (tmp_path / "model-hub-e2e-evidence").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci_loopback_only.sh").write_text(
        f'echo "pytest ran: $*"\nexit {pytest_exit}\n', encoding="utf-8",
    )
    (tmp_path / "scripts" / "ci_scenario_evidence.py").write_text(
        f"raise SystemExit({evidence_exit})\n", encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8")

    result = subprocess.run(
        [*_GITHUB_LINUX_SHELLS[step.get("shell")], str(script)],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)},
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == expected, result.stdout + result.stderr
    assert "pytest ran: python -m pytest -m e2e_model_hub" in (tmp_path / "model-hub-e2e-evidence" / "pytest.log").read_text()


@pytest.mark.skipif(shutil.which("jq") is None, reason="the join step reads the engine manifest with jq")
def test_release_e2e_shards_record_what_they_ran_against_and_the_join_pins_the_engine(tmp_path: Path) -> None:
    """Each shard records its own commit, run, attempt, CLIs and engine archive; the join names its checkout's engine.

    The join tells a mixed run from a whole one only by these records. A shard
    that recorded the manifest's digest instead of its archive's, or a join that
    compared the engine in another form, would let a different engine through or
    fail every run.
    """

    import hashlib
    import importlib.metadata

    release = yaml.safe_load((ROOT / ".github/workflows/model-hub-e2e.yml").read_text())["jobs"]
    sha = "c" * 40
    archive = tmp_path / "engine archive.tar.gz"
    archive.write_bytes(b"the engine this run installs")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    # The checkout's manifest pins another digest than the archive a shard was handed.
    pinned = {"asset_release_tag": "model-hub-engine-v1", "assets": [
        {"platform": "darwin-arm64", "sha256": "0" * 64, "url": "https://example.invalid/darwin"},
        {"platform": "linux-amd64", "sha256": "1" * 64, "url": "https://example.invalid/linux"},
    ]}
    (tmp_path / "vibe" / "model_hub_runtime").mkdir(parents=True)
    (tmp_path / "vibe" / "model_hub_runtime" / "cliproxyapi_manifest.json").write_text(json.dumps(pinned))
    offline = json.loads(json.dumps(pinned))
    offline["assets"][1]["url"] = archive.as_uri()
    (tmp_path / "offline-manifest.json").write_text(json.dumps(offline))

    def tools(name: str, python: str) -> Path:
        bin_dir = tmp_path / name
        bin_dir.mkdir()
        for tool, script in {
            "python": python, "git": f'echo "{sha}"', "codex": 'echo "codex-cli 9.9.9"', "opencode": 'echo "8.8.8"',
        }.items():
            (bin_dir / tool).write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
            (bin_dir / tool).chmod(0o755)
        return bin_dir

    def run_step(step: dict, bin_dir: Path, runner_temp: Path, **env: str) -> subprocess.CompletedProcess:
        runner_temp.mkdir(exist_ok=True)
        return subprocess.run(
            [*_GITHUB_LINUX_SHELLS[step.get("shell")], "-c", step["run"]], cwd=tmp_path,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(runner_temp),
                 "GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "3", "GITHUB_SHA": sha, **env},
            capture_output=True, text=True, check=False,
        )

    real_python = tools("shard-bin", f'exec "{sys.executable}" "$@"')
    for shard in RELEASE_E2E_SHARDS:
        step, = [step for step in release[shard]["steps"] if "provenance.json" in step.get("run", "")]
        result = run_step(step, real_python, tmp_path / shard,
                          VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH=str(tmp_path / "offline-manifest.json"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads((tmp_path / shard / "model-hub-e2e-evidence" / "provenance.json").read_text()) == {
            "sha": sha, "run_id": "77", "run_attempt": "3",
            "versions": {
                "codex": "codex-cli 9.9.9", "opencode": "8.8.8",
                "claude-agent-sdk": importlib.metadata.version("claude-agent-sdk"),
                "model-hub-engine": f"model-hub-engine-v1 sha256:{digest}",
            },
        }

    # The join hands the checker its own checkout's pin, in the form the shards record.
    step, = [step for step in release["model-hub-e2e"]["steps"] if "--release-join" in step.get("run", "")]
    recording = tools("join-bin", f'printf "%s\\n" "$@" > "{tmp_path}/join-args"')
    result = run_step(step, recording, tmp_path / "join")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "join-args").read_text().splitlines() == [
        "scripts/ci_scenario_evidence.py", "--release-join", f"{tmp_path}/join/model-hub-e2e-evidence",
        "--workflow", ".github/workflows/model-hub-e2e.yml", "--pytest-root", ".",
        "--expect-version", f"model-hub-engine=model-hub-engine-v1 sha256:{'1' * 64}",
    ]
    # A join checkout that is not the run's commit stops before it judges anything.
    (tmp_path / "join-args").unlink()
    assert run_step(step, recording, tmp_path / "join", GITHUB_SHA="d" * 40).returncode != 0
    assert not (tmp_path / "join-args").exists()


WEB_FETCH_TESTS = (
    "-m pytest -q tests/test_model_hub_fetch_policy.py tests/test_model_hub_fetch_transport.py "
    "tests/test_model_hub_fetch_tls.py tests/test_model_hub_local_fetch.py "
    "tests/test_desktop_runtime_bundle_builder.py -k not packaged_cli_survives"
)


@pytest.mark.parametrize("workflow,job_name,python_key", [
    ("web-fetch-runtime.yml", "runtime", "${{ matrix.label }}"),
    ("lint.yml", "model-hub-lifecycle-native", "py3.12-${{ matrix.python_arch }}"),
    ("lint.yml", "macos-native-checks", "py3.12-${{ matrix.target }}"),
])
def test_native_dependency_downloads_are_cached_and_bounded(workflow, job_name, python_key) -> None:
    job = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"][job_name]
    assert job["timeout-minutes"] == 15
    assert {key: job["env"][key] for key in (
        "UV_HTTP_CONNECT_TIMEOUT", "UV_HTTP_TIMEOUT", "UV_HTTP_RETRIES", "UV_CONCURRENT_DOWNLOADS",
    )} == {
        "UV_HTTP_CONNECT_TIMEOUT": "30", "UV_HTTP_TIMEOUT": "60",
        "UV_HTTP_RETRIES": "3", "UV_CONCURRENT_DOWNLOADS": "4",
    }
    cache, = [step for step in job["steps"] if step.get("uses", "").startswith("actions/cache@")]
    assert cache["with"]["path"] == "${{ env.UV_CACHE_DIR }}"
    assert job["env"]["UV_CACHE_DIR"].startswith("${{ github.workspace }}/.ci-")
    key = cache["with"]["key"]
    for part in ("${{ runner.os }}", "${{ runner.arch }}", "uv-0.13.7", python_key,
                 "${{ hashFiles('pyproject.toml', 'uv.lock') }}"):
        assert part in key
    assert "restore-keys" not in cache["with"]
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "uv export --frozen --no-dev --no-emit-project" in commands or "uv sync --locked" in commands
    # Cache only downloaded artifacts, not environments or test outcomes.
    assert all(not step.get("continue-on-error") for step in job["steps"] if "pytest" in step.get("run", ""))
    assert job["steps"].index(cache) < next(
        index for index, step in enumerate(job["steps"]) if "uv==0.13.7" in step.get("run", "")
    )


@pytest.mark.parametrize("failing", [(), ("3.11", "3.13")])
def test_web_fetch_runtime_verifies_every_python_in_its_own_interpreter(tmp_path: Path, failing: tuple) -> None:
    """One ubuntu job covers all five Pythons; every version runs, and each failure names its version."""
    job = yaml.safe_load((ROOT / ".github/workflows/web-fetch-runtime.yml").read_text())["jobs"]["runtime"]
    calls = _jobs()
    legs = json.loads(calls["web-fetch-runtime"]["with"]["platforms"])
    assert "web-fetch-macos" not in calls
    assert job["strategy"]["fail-fast"] is False
    assert [leg["os"] for leg in legs].count("ubuntu-latest") == 1
    assert {(leg["os"], version) for leg in legs for version in leg["python"].split()} == {
        *(("ubuntu-latest", version) for version in ("3.10", "3.11", "3.12", "3.13", "3.14")),
        *((runner, "3.12") for runner in ("ubuntu-24.04-arm", "windows-latest")),
    }
    macos_job = calls["macos-native-checks"]
    assert macos_job["strategy"]["fail-fast"] is False
    assert macos_job["runs-on"] == '${{ fromJSON(\'{"macos-15":"macos-15","macos-15-intel":"macos-15-intel"}\')[matrix.target] }}'
    macos_web_fetch = next(
        s for s in macos_job["steps"]
        if s.get("name") == "Verify native resources, pinned transports and disposable workers offline"
    )
    assert macos_web_fetch["if"] == "fromJSON(needs.changes.outputs.macos_native_checks)['web_fetch'] == 'run'"
    assert "--require-hashes --only-binary=:all: --no-binary claude-agent-sdk --no-binary http-ece" in macos_web_fetch["run"]
    assert pytest_commands(ROOT / ".github/workflows/lint.yml")["macos-native-checks"].count((
        "tests/test_model_hub_fetch_policy.py", "tests/test_model_hub_fetch_transport.py",
        "tests/test_model_hub_fetch_tls.py", "tests/test_model_hub_local_fetch.py",
        "tests/test_desktop_runtime_bundle_builder.py", "-k", "not packaged_cli_survives",
    )) == 1
    step, = [step for step in job["steps"] if "PYTHON_VERSIONS" in step.get("env", {})]
    assert step["env"]["PYTHON_VERSIONS"] == "${{ matrix.python }}"
    # The evidence gate reads what this job selects from the workflow text.
    assert pytest_commands(ROOT / ".github/workflows/web-fetch-runtime.yml")["runtime"] == [(
        "tests/test_model_hub_fetch_policy.py", "tests/test_model_hub_fetch_transport.py",
        "tests/test_model_hub_fetch_tls.py", "tests/test_model_hub_local_fetch.py",
        "tests/test_desktop_runtime_bundle_builder.py", "-k", "not packaged_cli_survives",
    )]

    # Stub uv and one interpreter per version; record every call they receive.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    (bin_dir / "uv").write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "python find" ]; then for last; do :; done; echo "$STUB_BIN/python$last"; exit 0; fi\n'
        f'echo "uv $*" >> {calls}\n'
    )
    for version in ("3.10", "3.11", "3.12", "3.13", "3.14"):
        (bin_dir / f"python{version}").write_text(
            "#!/bin/sh\n"
            f'echo "python{version} $*" >> {calls}\n'
            f'if [ "$2" = pytest ] && [ "{version in failing}" = True ]; then exit 1; fi\n'
        )
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "avibe_os-1-py3-none-any.whl").touch()

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_BIN": str(bin_dir),
             "PYTHON_VERSIONS": legs[0]["python"]},
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == (1 if failing else 0), result.stdout + result.stderr
    log = calls.read_text().splitlines()
    for version in ("3.10", "3.11", "3.12", "3.13", "3.14"):
        interpreter = f"{bin_dir}/python{version}"
        assert log.count(f"python{version} {WEB_FETCH_TESTS}") == 1
        assert log.count(
            f"uv pip install --system --python {interpreter} --require-hashes --only-binary=:all: "
            "--no-binary claude-agent-sdk --no-binary http-ece -r fetch-requirements.txt"
        ) == 1
        assert log.count(f"uv pip install --system --python {interpreter} --no-deps dist/avibe_os-1-py3-none-any.whl") == 1
        assert log.count(
            f"uv pip install --system --python {interpreter} "
            "-c fetch-requirements.txt -c dev-constraints.txt pytest pytest-asyncio jsonschema"
        ) == 1
        named = f"::error::web-fetch-runtime failed on Python {version}" in result.stdout
        assert named == (version in failing)
    if failing:
        assert "web-fetch-runtime failed on Python: 3.11 3.13" in result.stdout


def test_iroh_apple_gate_pr_paths_exclude_unrelated_release_backstop() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/iroh-apple-gate.yml").read_text(encoding="utf-8")
    )
    paths = workflow[True]["pull_request"]["paths"]
    assert "packaging/iroh-apple/**" in paths
    assert "scripts/cargo_notices.py" in paths
    assert "scripts/ci_release_backstop.py" not in paths


def test_iroh_android_gate_pr_paths_exclude_unrelated_release_backstop() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/iroh-android-gate.yml").read_text(encoding="utf-8")
    )
    paths = workflow[True]["pull_request"]["paths"]
    assert "packaging/iroh-android/**" in paths
    assert "scripts/cargo_notices.py" in paths
    assert "scripts/ci_release_backstop.py" not in paths


def _extract_cargo_invocations(script: str) -> list[list[str]]:
    """Parse executed `cargo` commands from bash/pwsh scripts, ignoring comments."""
    normalized = script.replace("\\\n", " ").replace("`\n", " ")
    invocations: list[list[str]] = []
    for raw_line in normalized.splitlines():
        lexer = shlex.shlex(raw_line, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        segments: list[list[str]] = [[]]
        for token in tokens:
            if token in {"{", "}"} or all(ch in ";&|()" for ch in token):
                segments.append([])
            else:
                segments[-1].append(token)
        for seg in segments:
            if "cargo" not in seg:
                continue
            idx = seg.index("cargo")
            prefix = seg[:idx]
            is_env_prefix = all("=" in tok and not tok.startswith("-") for tok in prefix)
            is_ps_assign = len(prefix) >= 2 and prefix[-1] == "=" and prefix[0].startswith("$")
            if prefix and not (is_env_prefix or is_ps_assign or prefix == ["&"]):
                continue
            cmd = [tok for tok in seg[idx:] if tok not in {"2>&1", "2>"}]
            if len(cmd) >= 2:
                invocations.append(cmd)
    return invocations


def _split_cargo_args(cmd: list[str]) -> tuple[str, list[str], list[str]]:
    subcommand = cmd[1]
    rest = cmd[2:]
    if "--" in rest:
        sep = rest.index("--")
        return subcommand, rest[:sep], rest[sep + 1 :]
    return subcommand, rest, []


def _cargo_option_values(args: list[str], long_flag: str, short_flag: str | None = None) -> list[str]:
    values: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == long_flag or (short_flag and arg == short_flag):
            if i + 1 < len(args):
                values.append(args[i + 1])
                i += 2
                continue
        elif arg.startswith(f"{long_flag}="):
            values.append(arg.split("=", 1)[1])
        elif short_flag and arg.startswith(f"{short_flag}="):
            values.append(arg.split("=", 1)[1])
        i += 1
    return values


def test_desktop_shell_moves_full_clippy_to_nightly_and_reuses_workspace_targets() -> None:
    from scripts.ci_manifest_guard import WORKFLOW_NAMES

    shell = yaml.safe_load(
        (ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8")
    )
    assert set(shell["jobs"]) == {"windows-driver", "shell"}

    steps = shell["jobs"]["shell"]["steps"]
    all_shell_cargo: list[tuple[int, dict, list[str]]] = []
    for index, step in enumerate(steps):
        for cmd in _extract_cargo_invocations(step.get("run") or ""):
            all_shell_cargo.append((index, step, cmd))

    # No Clippy command remains in the PR desktop-shell workflow.
    assert not any(cmd[1] == "clippy" for _, _, cmd in all_shell_cargo)

    # Cross-platform steps keep lib/bin/integration tests, doctests, and the
    # release-consumed `verify_update` example compiled and tested on both OSes.
    unconditional_cargo = [
        _split_cargo_args(cmd)
        for _, step, cmd in all_shell_cargo
        if not step.get("if")
    ]
    assert any(
        sub == "test"
        and {"--locked", "--workspace", "--all-features", "--lib", "--bins", "--tests"}.issubset(args)
        and "--no-run" not in args
        for sub, args, _ in unconditional_cargo
    )
    assert any(
        sub == "test"
        and {"--locked", "--workspace", "--all-features", "--doc"}.issubset(args)
        and "--no-run" not in args
        for sub, args, _ in unconditional_cargo
    )
    assert any(
        sub == "build"
        and {"--locked", "--workspace", "--all-features"}.issubset(args)
        and "verify_update" in _cargo_option_values(args, "--example")
        for sub, args, _ in unconditional_cargo
    )

    # `Test Rust` keeps its own independent timeout rather than sharing a step
    # timeout window with DSMOKE.
    test_rust_step = next(step for step in steps if step.get("name") == "Test Rust")
    assert test_rust_step.get("if") is None
    assert test_rust_step.get("timeout-minutes") == 20
    assert "run_desktop_main_flow_smoke.py" not in (test_rust_step.get("run") or "")

    # Desktop crate builds only the `rlib` consumed by desktop binaries, probes,
    # and tests; mobile-only `staticlib`/`cdylib` targets would archive and link
    # the full dependency graph on every `avibe_desktop_lib` build.
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    tauri_manifest = tomllib.loads((ROOT / "desktop/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
    assert tauri_manifest["lib"]["name"] == "avibe_desktop_lib"
    assert tauri_manifest["lib"]["crate-type"] == ["rlib"]

    # Every --all-features test/build invocation stays on the unified workspace
    # feature graph rather than recompiling a single `-p` package.
    all_features_cmds = [
        cmd
        for _, _, cmd in all_shell_cargo
        if cmd[1] in {"test", "build"} and "--all-features" in _split_cargo_args(cmd)[1]
    ]
    assert all_features_cmds
    for cmd in all_features_cmds:
        _, args, _ = _split_cargo_args(cmd)
        assert "--workspace" in args, cmd
        assert not _cargo_option_values(args, "--package", "-p"), cmd

    # Before macOS verifies LC_BUILD_VERSION on target/debug/avibe-desktop, the
    # most recent macOS-applicable shell build restores the default-feature binary.
    def _has_executed_token(script: str, expected: str) -> bool:
        for line in script.replace("\\\n", " ").splitlines():
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            try:
                if expected in list(lexer):
                    return True
            except ValueError:
                continue
        return False

    sdk_check_indices = [
        index
        for index, step in enumerate(steps)
        if _has_executed_token(step.get("run") or "", "verify-macos-build-version")
    ]
    assert len(sdk_check_indices) == 1
    sdk_check_index = sdk_check_indices[0]
    macos_builds_before_sdk = [
        (index, _split_cargo_args(cmd))
        for index, step, cmd in all_shell_cargo
        if index < sdk_check_index
        and "Windows" not in str(step.get("if") or "")
        and cmd[1] in {"build", "test"}
    ]
    assert macos_builds_before_sdk
    _, (last_sub, last_args, _) = macos_builds_before_sdk[-1]
    assert last_sub == "build"
    assert {"--locked", "--workspace"}.issubset(last_args)
    assert "--all-features" not in last_args

    # Ordinary-user Windows Computer Use script reuses the same workspace lib artifact.
    cu_cmds = _extract_cargo_invocations(
        (ROOT / "desktop/scripts/test-windows-computer-use-process.ps1").read_text(encoding="utf-8")
    )
    assert any(
        sub == "test"
        and {"--locked", "--workspace", "--all-features", "--lib", "--no-run"}.issubset(args)
        and not _cargo_option_values(args, "--package", "-p")
        for sub, args, _ in (_split_cargo_args(cmd) for cmd in cu_cmds)
    )

    # Shared reusable desktop-clippy workflow owns full-target Clippy (including
    # all examples) on both macOS and Windows; nightly and PR lint both call it.
    assert "desktop-clippy.yml" in WORKFLOW_NAMES
    assert "desktop-shell-nightly.yml" in WORKFLOW_NAMES
    nightly = yaml.safe_load(
        (ROOT / ".github/workflows/desktop-shell-nightly.yml").read_text(encoding="utf-8")
    )
    triggers = nightly.get(True) or nightly.get("on") or {}
    assert any(isinstance(item, dict) and item.get("cron") for item in triggers.get("schedule", []))
    assert "workflow_dispatch" in triggers
    assert nightly["permissions"] == {"contents": "read"}
    assert nightly["concurrency"] == {"group": "desktop-shell-nightly", "cancel-in-progress": False}
    assert nightly["jobs"]["clippy"]["uses"] == "./.github/workflows/desktop-clippy.yml"

    lint_jobs = _jobs()
    assert lint_jobs["desktop-clippy"]["uses"] == "./.github/workflows/desktop-clippy.yml"
    assert "desktop-clippy" in lint_jobs["fast-gate"]["needs"]
    assert "desktop-clippy" not in lint_jobs["master-full-backstop"]["needs"]

    shared = yaml.safe_load(
        (ROOT / ".github/workflows/desktop-clippy.yml").read_text(encoding="utf-8")
    )
    shared_triggers = shared.get(True) or shared.get("on") or {}
    assert "workflow_call" in shared_triggers
    assert shared["permissions"] == {"contents": "read"}

    clippy_job = shared["jobs"]["clippy"]
    assert clippy_job["strategy"]["fail-fast"] is False
    oses = {entry["os"]: entry for entry in clippy_job["strategy"]["matrix"]["include"]}
    assert set(oses) == {"macos-26", "windows-latest"}
    assert oses["macos-26"]["developer_dir"] == "/Applications/Xcode_26.6.app/Contents/Developer"
    nightly_cargo = [
        _split_cargo_args(cmd)
        for step in clippy_job["steps"]
        for cmd in _extract_cargo_invocations(step.get("run") or "")
    ]
    assert any(
        sub == "clippy"
        and {"--locked", "--workspace", "--all-targets", "--all-features"}.issubset(args)
        and (
            "-Dwarnings" in passthrough
            or any(passthrough[i : i + 2] == ["-D", "warnings"] for i in range(len(passthrough) - 1))
        )
        for sub, args, passthrough in nightly_cargo
    )


def test_migration_release_guard_lanes_cover_exact_suite_and_fail_closed(tmp_path: Path) -> None:
    """migration-release-guard splits its exact target list across concurrent lanes and fails closed."""
    from scripts import ci_migration_release_guard_lanes as guard_lanes

    job = _jobs()["migration-release-guard"]
    assert "AVIBE_CI_JUNIT_DIR" in job.get("env", {})
    guard_steps = [
        step for step in job["steps"] if "ci_migration_release_guard_lanes.py" in (step.get("run") or "")
    ]
    assert len(guard_steps) == 1
    script = re.sub(r"\\\r?\n", " ", guard_steps[0]["run"])
    cmd_lines = [
        line.strip()
        for line in script.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(cmd_lines) == 1
    tokens = shlex.split(cmd_lines[0])
    script_index = tokens.index("scripts/ci_migration_release_guard_lanes.py")
    guard_args = tokens[script_index + 1 :]
    args = guard_lanes._parse_args(guard_args)
    assert not args.list  # The real CI command must execute, not merely list, its targets.
    lanes = args.lanes
    assert len(lanes) == 4
    expected_targets = {
        "tests/test_migration_release_guard.py",
        "tests/test_github_read_retry.py",
        "tests/test_device_health_release_compat.py",
        "tests/test_device_cutover_released.py",
        "tests/test_device_legacy_cut.py",
        "tests/test_device_legacy_notice.py",
        "tests/test_device_legacy_attachment.py",
        "tests/release_vault_measurement.py::test_released_v3211_compact_vault_pages",
        "tests/release_vault_measurement.py::test_service_prepared_current_compact_vault_pages",
        "tests/test_device_sealed_health_adopt.py",
        "tests/test_device_sealed_health_upgrade.py",
        "tests/test_epoch3_low_space.py::test_low_space_released_home_reaches_cut_after_required_parent_backup[v3.2.9]",
        "tests/test_device_guarded_restart.py::test_upgrade_job_stops_and_starts_without_a_device_census[v3.2.7]",
        "tests/test_mobile_health_history.py::test_actual_4509_store_roundtrip_when_release_source_is_available",
    }
    flattened = [target for lane in lanes for target in lane]
    assert len(flattened) == len(expected_targets)
    assert set(flattened) == expected_targets
    listed = subprocess.run([sys.executable, str(ROOT / tokens[script_index]), "--list", *guard_args],
                            capture_output=True, text=True, check=True)
    assert listed.stdout.splitlines() == [f"[lane {i}] {target}" for i, lane in enumerate(lanes) for target in lane]

    # Passing concurrent lanes succeed and emit distinct per-lane JUnit XML files when AVIBE_CI_JUNIT_DIR is set.
    junit_dir = tmp_path / "junit"
    (tmp_path / "conftest.py").write_text(
        "import os, time\n"
        "def pytest_configure(config):\n"
        "    d = os.environ.get('AVIBE_CI_JUNIT_DIR')\n"
        "    if d:\n"
        "        os.makedirs(d, exist_ok=True)\n"
        "        config.option.xmlpath = os.path.join(d, f'{os.getpid()}-{time.monotonic_ns()}.xml')\n",
        encoding="utf-8",
    )
    t_pass_a = tmp_path / "test_pass_a.py"
    t_pass_b = tmp_path / "test_pass_b.py"
    t_skip = tmp_path / "test_skip.py"
    t_fail = tmp_path / "test_fail.py"
    t_empty = tmp_path / "test_empty.py"
    t_pass_a.write_text("def test_a():\n    assert True\n", encoding="utf-8")
    t_pass_b.write_text("def test_b():\n    assert True\n", encoding="utf-8")
    t_skip.write_text("import pytest\ndef test_s():\n    pytest.skip('no tags')\n", encoding="utf-8")
    t_fail.write_text("def test_f():\n    assert False\n", encoding="utf-8")
    t_empty.write_text("x = 1\n", encoding="utf-8")

    launcher = str(ROOT / "scripts/ci_migration_release_guard_lanes.py")
    base_env = {
        **{k: v for k, v in os.environ.items() if k != "AVIBE_CI_JUNIT_DIR"},
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
    }

    ok = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_pass_a), "--lane", str(t_pass_b)],
        cwd=tmp_path,
        env={**base_env, "AVIBE_CI_JUNIT_DIR": str(junit_dir)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "[lane 0]" in ok.stdout and "[lane 1]" in ok.stdout
    assert len(list(junit_dir.glob("*.xml"))) == 2

    # ANSI-colored pytest summaries still parse accurately.
    assert guard_lanes._lane_failure_reason(0, "\x1b[32m1 passed\x1b[0m in 0.10s") is None
    assert guard_lanes._lane_failure_reason(0, "\x1b[33m1 skipped\x1b[0m in 0.10s") is not None

    # Any skipped test fails closed even when another lane passes.
    skipped = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_pass_a), "--lane", str(t_skip)],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert skipped.returncode == 1
    assert "skipped" in skipped.stderr.lower()

    # Any failing test fails closed.
    failed = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_pass_a), "--lane", str(t_fail)],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert failed.returncode == 1

    # An empty lane (pytest exit 5) fails closed.
    empty = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_pass_a), "--lane", str(t_empty)],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert empty.returncode == 1

    # Duplicate target across lanes is rejected.
    dup = subprocess.run(
        [sys.executable, launcher, "--lane", str(t_pass_a), "--lane", str(t_pass_a)],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert dup.returncode == 2

    # SIGTERM cancellation escalates across owned lane process groups, including a stubborn grandchild
    # that ignores SIGTERM and closes stdio so the relay thread sees EOF as soon as pytest exits.
    if os.name == "posix":
        import signal
        import time
        import psutil

        pid_file = tmp_path / "grandchild.pid"
        pid_tmp = tmp_path / "grandchild.pid.tmp"
        t_nested = tmp_path / "test_nested.py"
        grandchild_code = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"tmp = pathlib.Path({json.dumps(str(pid_tmp))}); "
            "tmp.write_text(str(os.getpid()), encoding='utf-8'); "
            f"tmp.replace({json.dumps(str(pid_file))}); "
            "time.sleep(60)"
        )
        t_nested.write_text(
            "import subprocess, sys\n"
            "def test_spawn():\n"
            f"    code = {grandchild_code!r}\n"
            "    p = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "    p.wait()\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [sys.executable, launcher, "--lane", str(t_nested)],
            cwd=tmp_path,
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        grandchild: psutil.Process | None = None
        born: float | None = None
        try:
            deadline = time.monotonic() + 15.0
            while not pid_file.exists() or not pid_file.read_text(encoding="utf-8").strip():
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            grandchild = psutil.Process(grandchild_pid)
            born = grandchild.create_time()
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) != 0
            # Verify termination by identity + live status (not bare PID existence, which matches zombies).
            gone_deadline = time.monotonic() + 5.0
            while time.monotonic() < gone_deadline:
                try:
                    live = psutil.Process(grandchild_pid)
                    if live.create_time() != born or live.status() == psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"stubborn grandchild PID {grandchild_pid} survived launcher SIGTERM escalation")
        finally:
            if grandchild is not None and born is not None:
                try:
                    if grandchild.is_running() and grandchild.create_time() == born and grandchild.status() != psutil.STATUS_ZOMBIE:
                        grandchild.kill()
                except psutil.Error:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_desktop_shell_runs_main_flow_smoke_on_both_platforms_and_fails_closed(tmp_path: Path) -> None:
    import importlib.util

    shell = yaml.safe_load(
        (ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8")
    )
    steps = shell["jobs"]["shell"]["steps"]
    unconditional_cargo = [
        _split_cargo_args(cmd)
        for step in steps
        if not step.get("if")
        for cmd in _extract_cargo_invocations(step.get("run") or "")
    ]
    assert any(
        sub == "build"
        and {"--locked", "--workspace", "--all-features"}.issubset(args)
        and "dsmoke_fake_claude" in _cargo_option_values(args, "--example")
        for sub, args, _ in unconditional_cargo
    )
    dsmoke_step = next(
        step
        for step in steps
        if step.get("name") == "Verify desktop main-flow smoke (DSMOKE-001..005) in a real WebView"
    )
    assert dsmoke_step.get("if") is None
    assert "run_desktop_main_flow_smoke.py" in (dsmoke_step.get("run") or "")
    step_names = [step.get("name") for step in steps]
    deps_idx = step_names.index("Install bootstrap, shared UI, and startup fixture dependencies")
    build_idx = step_names.index("Build bootstrap and Workbench UI bundles and run static checks")
    dsmoke_idx = step_names.index(
        "Verify desktop main-flow smoke (DSMOKE-001..005) in a real WebView"
    )
    assert steps[deps_idx].get("if") is None
    assert steps[build_idx].get("if") is None
    assert deps_idx < build_idx < dsmoke_idx

    runner_path = ROOT / "desktop/src-tauri/tests/run_desktop_main_flow_smoke.py"
    spec = importlib.util.spec_from_file_location("run_desktop_main_flow_smoke", runner_path)
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    # All 8 named cases + summary pass -> green.
    lines = [
        json.dumps({"id": cid, "ok": True, "detail": {}})
        for cid in runner.REQUIRED_CASE_IDS
    ]
    lines.append(json.dumps({"event": "summary", "all_ok": True}))
    passed, errors, results = runner.verify_smoke_output("\n".join(lines), 0)
    assert passed and not errors and set(results) == set(runner.REQUIRED_CASE_IDS)

    # Missing any case, negative control failure, non-zero exit, or non-loopback
    # egress violation must fail closed.
    missing_passed, missing_errors, _ = runner.verify_smoke_output("\n".join(lines[1:]), 0)
    assert not missing_passed and any("DSMOKE-001-neg" in err for err in missing_errors)

    bad_lines = [
        json.dumps({"id": cid, "ok": cid != "DSMOKE-003-neg", "detail": {"error": "echo"}})
        for cid in runner.REQUIRED_CASE_IDS
    ] + [json.dumps({"event": "summary", "all_ok": True})]
    bad_passed, bad_errors, _ = runner.verify_smoke_output("\n".join(bad_lines), 0)
    assert not bad_passed and any("DSMOKE-003-neg" in err for err in bad_errors)

    nonzero_passed, _, _ = runner.verify_smoke_output("\n".join(lines), 1)
    assert not nonzero_passed

    # macOS also requires the in-app Vault pair; Windows advertises no in-app Vault.
    macos_required = runner.required_case_ids(is_macos=True)
    assert set(macos_required) - set(runner.REQUIRED_CASE_IDS) == {"DSMOKE-005", "DSMOKE-005-neg"}
    assert runner.required_case_ids(is_macos=False) == runner.REQUIRED_CASE_IDS
    vault_missing, vault_errors, _ = runner.verify_smoke_output("\n".join(lines), 0, required=macos_required)
    assert not vault_missing and any("DSMOKE-005" in err for err in vault_errors)
    macos_lines = [json.dumps({"id": cid, "ok": True, "detail": {}}) for cid in macos_required]
    macos_lines.append(json.dumps({"event": "summary", "all_ok": True}))
    macos_passed, _, _ = runner.verify_smoke_output("\n".join(macos_lines), 0, required=macos_required)
    assert macos_passed

    # A failed DSMOKE-005 names one cause in one line, so an outage of the
    # production sandbox origin is not read as the shell bug the case guards.
    messages = runner.load_vault_messages(ROOT)
    pinned = "https://sandbox.avibe.bot/v/31abc4f6/index.html"
    refused = {"label": "main", "url": pinned}
    cases = [
        ({"sandbox_navigations_refused": [refused], "origin_probe": {"url": pinned, "status": 200}}, "frame refused by the shell"),
        # The shell's refusal decides even while the origin is also down.
        ({"sandbox_navigations_refused": [refused], "origin_probe": {"url": pinned, "error": "dns"}}, "frame refused by the shell"),
        ({"sandbox_navigations_refused": [], "origin_probe": {"url": pinned, "error": "connect timed out"}}, "origin unreachable"),
        ({"origin_probe": {"url": pinned, "status": 503}}, "origin unreachable"),
        ({"panel_error": messages["sandbox_unreachable"], "origin_probe": {"url": pinned, "status": 200}}, "origin unreachable"),
        ({"origin_probe": {"url": pinned, "status": 404}}, "pin not yet promoted"),
        ({"panel_error": messages["sandbox_integrity_failed"], "origin_probe": {"url": pinned, "status": 200}}, "pin not yet promoted"),
        ({"panel_error": messages["sandbox_build_mismatch"], "origin_probe": {"url": pinned, "status": 200}}, "pin not yet promoted"),
        ({"panel_error": "The verified Vault sandbox did not start.", "origin_probe": {"url": pinned, "status": 200}}, "unclassified"),
    ]
    for detail, cause in cases:
        line = runner.vault_failure_cause(detail, messages)
        assert line.startswith(cause) and "\n" not in line, (detail, line)
    failed = [json.dumps({"id": cid, "ok": cid != "DSMOKE-005", "detail": cases[0][0]}) for cid in macos_required]
    failed.append(json.dumps({"event": "summary", "all_ok": False}))
    _, failed_errors, _ = runner.verify_smoke_output("\n".join(failed), 1, required=macos_required, vault_messages=messages)
    assert "case DSMOKE-005 failed: frame refused by the shell: its navigation rule cancelled " + pinned in failed_errors

    egress_passed, egress_errors, _ = runner.verify_smoke_output(
        "\n".join(lines), 0, egress_violations=[{"host": "example.com"}]
    )
    assert not egress_passed and any("egress" in err for err in egress_errors)

    # Isolated environment redirects user/WebView2 state strictly inside root.
    fixtures = ROOT / "desktop/runtime-host/tests/fixtures/updater"
    for is_windows in (False, True):
        env = runner.build_isolated_env(tmp_path, fixtures, is_windows=is_windows)
        for key in (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "WEBVIEW2_USER_DATA_FOLDER",
            "AVIBE_COMPUTER_USE_STATE_DIR",
            "AVIBE_DSMOKE_ROOT",
        ):
            assert Path(env[key]).resolve().is_relative_to(tmp_path.resolve()), key

    # Preserve symlinked venv python path (macOS `.venv/bin/python` -> framework python3).
    if os.name == "posix":
        venv_bin = tmp_path / "fake-venv" / "bin"
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(Path(sys.executable).resolve())
        rt = runner.IsolatedDesktopRuntime(
            root=tmp_path / "rt-root",
            repo_root=ROOT,
            runtime_python=venv_python,
            fake_claude_exe=Path(sys.executable),
            base_env=runner.build_isolated_env(tmp_path / "rt-root", fixtures, is_windows=False),
        )
        try:
            assert rt.runtime_python == Path(os.path.abspath(venv_python))
        finally:
            rt.stop()

    # Ephemeral workspace staging materializes the smoke runner outside the
    # repository, excludes build caches, copies i18n assets, mounts the
    # `tests/dsmoke/` harness paths only in the staged copy, and leaves the
    # repository's production files byte-for-byte untouched.
    prod_lib_before = (ROOT / "desktop/src-tauri/src/lib.rs").read_bytes()
    prod_updater_before = (ROOT / "desktop/src-tauri/src/updater.rs").read_bytes()
    staged_root = tmp_path / "staged-dsmoke"
    staged = runner.stage_smoke_workspace(ROOT, staged_root)
    assert staged.resolve().is_relative_to(staged_root.resolve())
    assert not (staged / "target").exists() and not (staged / "node_modules").exists()
    assert (staged_root / "ui/src/i18n/en.json").is_file()
    assert (staged_root / "vibe/data/vault_sandbox_release.json").is_file()
    assert (staged_root / "ui/src/i18n/zh.json").is_file()
    assert (staged / "src-tauri/examples/dsmoke_runner.rs").is_file()
    assert not (ROOT / "desktop/src-tauri/examples/dsmoke_runner.rs").exists()
    assert (ROOT / "desktop/src-tauri/src/lib.rs").read_bytes() == prod_lib_before
    assert (ROOT / "desktop/src-tauri/src/updater.rs").read_bytes() == prod_updater_before
    assert (staged / "src-tauri/src/lib.rs").read_bytes() != prod_lib_before
    assert (staged / "src-tauri/src/updater.rs").read_bytes() != prod_updater_before
    assert "../tests/dsmoke/mod.rs" in (staged / "src-tauri/src/lib.rs").read_text(encoding="utf-8")
    assert "../tests/dsmoke/updater_loopback.rs" in (staged / "src-tauri/src/updater.rs").read_text(encoding="utf-8")


def test_desktop_main_flow_smoke_seed_timeout_and_elapsed_logging(tmp_path, monkeypatch, capsys) -> None:
    import importlib.util

    runner_path = ROOT / "desktop/src-tauri/tests/run_desktop_main_flow_smoke.py"
    spec = importlib.util.spec_from_file_location("run_desktop_main_flow_smoke_seed_test", runner_path)
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    # Sized with >2x headroom above the hosted Windows 27-53 s (median 37 s) seed range.
    assert runner.SEED_STATE_TIMEOUT_SECONDS >= 120.0

    fake_repo = tmp_path / "repo"
    (fake_repo / "ui" / "dist").mkdir(parents=True)
    (fake_repo / "ui" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")
    fixtures = ROOT / "desktop/runtime-host/tests/fixtures/updater"
    rt_root = tmp_path / "rt-root"
    rt = runner.IsolatedDesktopRuntime(
        root=rt_root,
        repo_root=fake_repo,
        runtime_python=Path(sys.executable),
        fake_claude_exe=Path(sys.executable),
        base_env=runner.build_isolated_env(rt_root, fixtures, is_windows=False),
    )
    try:
        recorded: dict[str, object] = {}
        clock = 100.0
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock)

        def _fake_run(argv, **kwargs):
            nonlocal clock
            compile(argv[2], "<seed>", "exec")
            if kwargs["timeout"] == 1.5:
                clock += 1.5
                raise subprocess.TimeoutExpired(argv, 1.5, stderr="no stack collected")
            clock += 37.25
            recorded["timeout"] = kwargs["timeout"]
            return subprocess.CompletedProcess(
                argv, 0, stdout="", stderr="dsmoke seed stage: project created wall_s=5.123 cpu_s=4.567\n",
            )

        monkeypatch.setattr(runner.subprocess, "run", _fake_run)
        rt._seed_config_and_state()
        assert recorded["timeout"] == runner.SEED_STATE_TIMEOUT_SECONDS
        assert rt.seed_elapsed_seconds == pytest.approx(37.25)
        out = capsys.readouterr().out
        assert f"dsmoke seed: 37.25s (rc=0, limit={runner.SEED_STATE_TIMEOUT_SECONDS:.0f}s)" in out

        assert "dsmoke seed watchdog self-check: NOT WORKING" in out and "no stack collected" in out
        assert "dsmoke seed stage: project created wall_s=5.123 cpu_s=4.567" in out

        # Timeout still prints elapsed seconds and re-raises TimeoutExpired.
        def _timeout_run(argv, **kwargs):
            nonlocal clock
            if kwargs["timeout"] == 1.5:
                clock += 1.5
                raise subprocess.TimeoutExpired(argv, 1.5, stderr=b'File "<string>", line 8 in _dsmoke_seed_sleep')
            clock += 120.5
            raise subprocess.TimeoutExpired(
                argv, kwargs["timeout"],
                output=b"output prefix" + b"x" * 20000 + b"stdout end",
                stderr="stderr prefix" + "x" * 20000 + "Thread 0x0001: migration frame",
            )

        monkeypatch.setattr(runner.subprocess, "run", _timeout_run)
        with pytest.raises(subprocess.TimeoutExpired):
            rt._seed_config_and_state()
        assert rt.seed_elapsed_seconds == pytest.approx(120.5)
        out_timeout = capsys.readouterr().out
        assert "dsmoke seed watchdog self-check: ok (1500 ms)" in out_timeout
        assert "stdout end" in out_timeout and "Thread 0x0001: migration frame" in out_timeout
        assert "output prefix" not in out_timeout and "stderr prefix" not in out_timeout
        assert (
            f"dsmoke seed: timed out after 120.50s (limit={runner.SEED_STATE_TIMEOUT_SECONDS:.0f}s)"
            in out_timeout
        )
    finally:
        rt.stop()


def _flag_values(argv: list[str], short_flag: str, long_flag: str) -> list[str]:
    values: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in (short_flag, long_flag) and index + 1 < len(argv):
            values.append(argv[index + 1])
            index += 2
            continue
        if token.startswith(f"{long_flag}="):
            values.append(token.split("=", 1)[1])
        index += 1
    return values


def _normalize_tool_call(record: dict) -> tuple[str, list[str]] | None:
    tool = record["tool"]
    argv = record["argv"]
    if tool == "uv":
        return ("uv", argv)
    if tool == "python" and len(argv) >= 2 and argv[0] == "-m" and argv[1] in ("uv", "pip"):
        return (argv[1], argv[2:])
    return None


def _is_powershell_step(job: dict, step: dict) -> bool:
    shell = step.get("shell")
    if shell:
        return shell in ("pwsh", "powershell")
    runs_on = str(job.get("runs-on", "")).lower()
    if "windows" in runs_on:
        return True
    matrix = json.dumps(job.get("strategy", {})).lower()
    return "windows" in matrix and "runs-on" in job and "${{" in runs_on


def _is_uv_bootstrap_pip_install(argv: list[str]) -> bool:
    return argv[:1] == ["install"] and any(arg.startswith("uv==") for arg in argv[1:])


def _verify_recorded_install_calls(
    calls: list[dict],
    *,
    sandbox: Path,
    expect_editable: bool,
    expect_dev: bool,
    expect_pip_wheel: bool,
    label: str,
) -> None:
    normalized = [item for record in calls if (item := _normalize_tool_call(record)) is not None]
    exports: list[tuple[list[str], Path]] = []
    install_call: tuple[str, list[str]] | None = None

    for tool, argv in normalized:
        if tool == "uv" and argv[:1] == ["export"]:
            outputs = _flag_values(argv, "-o", "--output-file")
            assert outputs, f"{label}: uv export must write to an output file"
            output_path = (sandbox / outputs[-1]).resolve()
            assert output_path.is_file(), f"{label}: uv export output {output_path} was not created"
            exports.append((argv, output_path))
        elif (tool == "uv" and argv[:2] == ["pip", "install"]) or (
            tool == "pip" and argv[:1] == ["install"] and (expect_pip_wheel or "-e" in argv)
            and not _is_uv_bootstrap_pip_install(argv)
        ):
            install_call = (tool, argv)
            break

    assert install_call is not None, f"{label}: expected install command in {normalized!r}"
    install_tool, install_argv = install_call
    if label == "publish.yml:build":
        # Only the local checkout may be installed outside global hash mode.
        installs = [args for tool, args in normalized if tool == "uv" and args[:2] == ["pip", "install"]]
        assert installs == [install_argv, ["pip", "install", "--system", "--no-deps", "--no-build-isolation", "-e", "."]]
        assert {"--require-hashes", "--only-binary=:all:"} <= set(install_argv)
        constraints = {(sandbox / value).resolve() for value in _flag_values(install_argv, "-r", "--requirement")}
    else:
        constraints = {(sandbox / value).resolve() for value in _flag_values(install_argv, "-c", "--constraint")}

    if expect_editable:
        runtime_constraints = (sandbox / "vibe/dependency_constraints.txt").resolve()
        assert runtime_constraints in constraints, (
            f"{label}: editable install must constrain runtime deps with vibe/dependency_constraints.txt; got {constraints}"
        )

    if expect_dev:
        matching_exports = [
            (argv, path)
            for argv, path in exports
            if "--frozen" in argv
            and (("--only-group" in argv and "dev" in _flag_values(argv, "", "--only-group")) or "--only-group=dev" in argv)
            and path in constraints
        ]
        assert matching_exports, (
            f"{label}: install must receive a frozen dev-group export; "
            f"exports={exports!r}, constraints={constraints!r}"
        )
        if label == "publish.yml:build":
            (export, pins), = matching_exports
            assert "--no-hashes" not in export
            contents = pins.read_text(encoding="utf-8")
            assert "pytest==9.0.3" in contents
            # uv is bootstrapped separately; packaging and pluggy come from the lock.
            for tool in (
                "build", "pyproject-hooks", "editables", "hatch-vcs", "hatchling", "pathspec",
                "setuptools", "setuptools-scm", "tomlkit", "trove-classifiers", "vcs-versioning",
            ):
                assert re.search(rf"(?m)^{tool}==\d+(?:\.\d+)+ --hash=sha256:[0-9a-f]{{64}}$", contents)
        if install_tool == "pip":
            assert any("--no-hashes" in argv for argv, _ in matching_exports), (
                f"{label}: pip -c install must export --no-hashes to avoid triggering global --require-hashes"
            )


def _verify_powershell_dataflow_fallback(
    run: str,
    *,
    expect_editable: bool,
    expect_dev: bool,
    expect_pip_wheel: bool,
    label: str,
) -> None:
    """Identifier- and flag-order-agnostic fallback when pwsh is not installed locally."""
    lines = [line.strip() for line in run.splitlines() if line.strip() and not line.strip().startswith("#")]
    export_idx: int | None = None
    export_tokens: list[str] = []
    install_idx: int | None = None
    install_tokens: list[str] = []

    for idx, line in enumerate(lines):
        tokens = [tok.strip("'\"") for tok in line.split()]
        if "uv" in tokens and "export" in tokens and export_idx is None:
            export_idx = idx
            export_tokens = tokens
        elif (
            ("uv" in tokens and "pip" in tokens and "install" in tokens)
            or ("pip" in tokens and "install" in tokens and not any(tok.startswith("uv==") for tok in tokens))
        ):
            install_idx = idx
            install_tokens = tokens

    assert install_idx is not None, f"{label}: missing install command"
    install_constraints = _flag_values(install_tokens, "-c", "--constraint")
    if expect_editable:
        assert "vibe/dependency_constraints.txt" in install_constraints, (
            f"{label}: editable install must constrain runtime deps with vibe/dependency_constraints.txt"
        )
    if expect_dev:
        assert export_idx is not None and export_idx < install_idx, (
            f"{label}: missing frozen dev-group uv export before install"
        )
        assert "--frozen" in export_tokens and (
            "dev" in _flag_values(export_tokens, "", "--only-group") or "--only-group=dev" in export_tokens
        ), f"{label}: uv export must use --frozen --only-group dev"
        outputs = _flag_values(export_tokens, "-o", "--output-file")
        assert outputs, f"{label}: uv export must pass --output-file"
        if expect_pip_wheel:
            assert "--no-hashes" in export_tokens, (
                f"{label}: pip -c install must export --no-hashes to avoid triggering global --require-hashes"
            )
        assert outputs[-1] in install_constraints, (
            f"{label}: install must pass the exported dev constraints ({outputs[-1]}) via -c/--constraint"
        )
        between = "\n".join(lines[export_idx + 1 : install_idx])
        assert "$LASTEXITCODE" in between, f"{label}: PowerShell step must fail closed on export error"


def test_ci_checkout_installs_constrain_runtime_and_dev_dependencies(tmp_path: Path) -> None:
    """Every CI job installing this checkout for tests must constrain dependencies to the project lock.

    Executes the actual workflow install steps against hermetic stub tools (bash everywhere,
    and pwsh wherever available) so the contract checks resolved constraint behavior without
    pinning local shell variable names or filenames. Only the read-only RC builder
    keeps its separate release-proof contract.
    """
    release_proof_allowlist = {"release_ai.yml"}
    editable_jobs: set[tuple[str, str]] = set()
    wheel_test_jobs: set[tuple[str, str]] = set()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub_code = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "tool = pathlib.Path(sys.argv[0]).name\n"
        "argv = sys.argv[1:]\n"
        "with open(os.environ['STUB_CALLS'], 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'tool': tool, 'argv': argv}) + '\\n')\n"
        "is_export = (tool == 'uv' and argv[:1] == ['export']) or (tool == 'python' and argv[:3] == ['-m', 'uv', 'export'])\n"
        "if is_export:\n"
        "    if os.environ.get('STUB_FAIL_EXPORT') == '1':\n"
        "        sys.exit(17)\n"
        "    for idx, tok in enumerate(argv):\n"
        "        out = None\n"
        "        if tok in ('-o', '--output-file') and idx + 1 < len(argv):\n"
        "            out = argv[idx + 1]\n"
        "        elif tok.startswith('--output-file='):\n"
        "            out = tok.split('=', 1)[1]\n"
        "        if out:\n"
        "            target = pathlib.Path(out)\n"
        "            target.parent.mkdir(parents=True, exist_ok=True)\n"
        "            pin = '' if os.environ.get('STUB_NO_PYTEST') else 'pytest==9.0.3\\n'\n"
        "            target.write_text(pin, encoding='utf-8')\n"
    )
    for name in ("uv", "python", "python3"):
        stub = bin_dir / name
        stub.write_text(stub_code, encoding="utf-8")
        stub.chmod(0o755)

    pwsh_bin = shutil.which("pwsh")
    case_index = 0

    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                run = step.get("run", "")
                if not run:
                    continue
                if re.search(r"\bpip\s+install\b[^\n]*\s-e\s+\.", run) and "uv pip install" not in run:
                    assert path.name in release_proof_allowlist, f"Unlocked pip editable install in {path.name}:{job_name}"

                is_editable = bool(re.search(r"\buv\s+pip\s+install\b[^\n]*\s-e\s+\.", run))
                is_wheel_test = bool(
                    re.search(r"\b(?:uv\s+pip\s+install|pip\s+install)\b[^\n]*(?:dist/\*\.whl|\$wheel)[^\n]*\bpytest\b", run)
                )
                if not is_editable and not is_wheel_test:
                    continue

                if is_editable:
                    editable_jobs.add((path.name, job_name))
                if is_wheel_test:
                    wheel_test_jobs.add((path.name, job_name))

                publisher = (path.name, job_name) == ("publish.yml", "build") and is_editable
                if publisher:
                    assert not step.get("if") and not step.get("continue-on-error")
                    assert "--no-verify-hashes" not in run
                    assert "UV_NO_VERIFY_HASHES" not in path.read_text(encoding="utf-8")
                expect_dev = ("--group dev" in run) or is_wheel_test or publisher
                expect_pip_wheel = is_wheel_test and "uv pip install" not in run
                is_pwsh = _is_powershell_step(job, step)
                label = f"{path.name}:{job_name}"

                if is_pwsh and (os.name != "posix" or not pwsh_bin):
                    _verify_powershell_dataflow_fallback(
                        run,
                        expect_editable=is_editable,
                        expect_dev=expect_dev,
                        expect_pip_wheel=expect_pip_wheel,
                        label=label,
                    )
                    continue

                if os.name != "posix":
                    continue

                scripts = [run]
                expr = "${{ runner.os == 'Linux' && '--only-binary lxml' || '' }}"
                if expr in run:
                    scripts = [run.replace(expr, "--only-binary lxml"), run.replace(expr, "")]

                for script in scripts:
                    case_index += 1
                    sandbox = tmp_path / f"case-{case_index}"
                    (sandbox / "vibe").mkdir(parents=True)
                    (sandbox / "vibe/dependency_constraints.txt").write_text("# runtime\n", encoding="utf-8")
                    (sandbox / "dist").mkdir()
                    (sandbox / "dist/avibe_os-3.0.99rc1-py3-none-any.whl").write_bytes(b"wheel")
                    runner_temp = sandbox / "runner-temp"
                    runner_temp.mkdir()
                    calls_file = sandbox / "calls.jsonl"
                    env = {
                        **os.environ,
                        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                        "RUNNER_TEMP": str(runner_temp),
                        "AVIBE_CI_PYTHON": str(bin_dir / "python"),
                        "STUB_CALLS": str(calls_file),
                    }
                    cmd = (
                        [pwsh_bin, "-NoProfile", "-NonInteractive", "-Command", script]
                        if is_pwsh
                        else ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script]
                    )
                    result = subprocess.run(cmd, cwd=sandbox, env=env, capture_output=True, text=True, check=False)
                    assert result.returncode == 0, f"{label} failed: {result.stdout}\n{result.stderr}"
                    calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
                    _verify_recorded_install_calls(
                        calls,
                        sandbox=sandbox,
                        expect_editable=is_editable,
                        expect_dev=expect_dev,
                        expect_pip_wheel=expect_pip_wheel,
                        label=label,
                    )

                    failures = ["STUB_FAIL_EXPORT"] if expect_dev else []
                    if publisher:
                        failures.append("STUB_NO_PYTEST")
                    for failure in failures:
                        fail_calls_file = sandbox / f"fail-calls-{failure}.jsonl"
                        fail_result = subprocess.run(
                            cmd,
                            cwd=sandbox,
                            env={**env, "STUB_CALLS": str(fail_calls_file), failure: "1"},
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        assert fail_result.returncode != 0, f"{label}: {failure} must abort install"
                        fail_calls = [
                            _normalize_tool_call(json.loads(line))
                            for line in fail_calls_file.read_text(encoding="utf-8").splitlines()
                        ]
                        assert not any(
                            item and (
                                (item[0] == "uv" and item[1][:2] == ["pip", "install"])
                                or (item[0] == "pip" and item[1][:1] == ["install"] and not _is_uv_bootstrap_pip_install(item[1]))
                            )
                            for item in fail_calls
                        ), f"{label}: install ran despite {failure}: {fail_calls!r}"

    assert {
        ("lint.yml", "unit-test-shards"),
        ("lint.yml", "model-hub-hosted-wire"),
        ("lint.yml", "scenario-evidence"),
        ("lint.yml", "migration-release-guard"),
        ("lint.yml", "windows-agent"),
        ("model-hub-e2e.yml", "model-hub-e2e-wire-mock"),
        ("model-hub-e2e.yml", "model-hub-e2e-remaining"),
        ("model-hub-e2e.yml", "model-hub-e2e"),
        ("model-hub-engine-channel-contract.yml", "published-verifier"),
        ("model-hub-engine-channel-contract.yml", "smoke-harness"),
        ("model-hub-engine-qualification.yml", "platform-smoke"),
        ("model-hub-engine-qualification.yml", "hosted-wire"),
        ("publish.yml", "build"),
    } <= editable_jobs
    assert {
        ("lint.yml", "install-upgrade-shards"),
        ("lint.yml", "macos-native-checks"),
        ("lint.yml", "windows-model-hub"),
        ("lint.yml", "windows-control-ipc"),
    } <= wheel_test_jobs


def _desktop_shell_step_runs_on_matrix(step: dict, *, runner_os: str, matrix_os: str) -> bool:
    cond = step.get("if")
    if cond is None:
        return True
    cond_s = str(cond).strip()
    if cond_s == "runner.os == 'macOS'":
        return runner_os == "macOS"
    if cond_s == "runner.os == 'Windows'":
        return runner_os == "Windows"
    if cond_s == "runner.os == 'macOS' && matrix.os != 'xcode-27'":
        return runner_os == "macOS" and matrix_os != "xcode-27"
    if cond_s == "matrix.os != 'xcode-27'":
        return matrix_os != "xcode-27"
    # Master-only or cache-conditional steps are not required PR gate checks.
    if any(tok in cond_s for tok in ("github.event_name", "steps.", "inputs.")):
        return False
    raise AssertionError(f"Unexpected desktop-shell step condition: {step.get('name')!r}: {cond_s!r}")


def _run_desktop_shell_matrix_leg(
    steps: list[dict],
    base_dir: Path,
    *,
    runner_os: str,
    matrix_os: str,
) -> list[dict]:
    import shutil

    ws = base_dir / matrix_os / "ws"
    desktop = ws / "desktop"
    examples = desktop / "target/debug/examples"
    scripts_dir = desktop / "scripts"
    ws_scripts = ws / "scripts"
    ui_vite = ws / "ui/node_modules/vite/bin"
    runner_temp = base_dir / matrix_os / "runner-temp"
    fake_bin = base_dir / matrix_os / "bin"
    github_env = base_dir / matrix_os / "github.env"
    trace_file = base_dir / matrix_os / "trace.jsonl"
    for directory in (examples, scripts_dir, ws_scripts, ui_vite, runner_temp, fake_bin):
        directory.mkdir(parents=True, exist_ok=True)
    (ws_scripts / "desktop_prep_lanes.py").symlink_to(ROOT / "scripts/desktop_prep_lanes.py")
    (ui_vite / "vite.js").write_text("", encoding="utf-8")
    github_env.write_text("", encoding="utf-8")
    trace_file.write_text("", encoding="utf-8")

    recorder = fake_bin / "_record.py"
    recorder.write_text(
        """import json, os, pathlib, sys
tool = sys.argv[1]
argv = sys.argv[2:]
record = {
    "step": os.environ.get("HARNESS_STEP", ""),
    "matrix": os.environ.get("HARNESS_MATRIX", ""),
    "cwd": pathlib.Path.cwd().name,
    "tool": tool,
    "argv": argv,
    "env": {
        k: os.environ[k]
        for k in ("AVIBE_TEST_DIRECT_SIDECAR", "AVIBE_TEST_PYTHON", "AVIBE_DESKTOP_READY_TIMEOUT_SECONDS")
        if k in os.environ
    },
}
with open(os.environ["HARNESS_TRACE"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")
""",
        encoding="utf-8",
    )

    real_python = sys.executable

    def write_stub(path: Path, body: str) -> None:
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    for simple_tool in ("npm", "node", "uv", "curl"):
        write_stub(
            fake_bin / simple_tool,
            f'"{real_python}" "{recorder}" "{simple_tool}" "$@"\nexit 0',
        )

    write_stub(
        fake_bin / "nm",
        f'"{real_python}" "{recorder}" "nm" "$@"\nexit 0',
    )

    write_stub(
        fake_bin / "python",
        f'''"{real_python}" "{recorder}" "python" "$@"
case "$*" in
  *direct_sidecar_fixture.py*)
    echo "AVIBE_TEST_DIRECT_SIDECAR={runner_temp}/desktop-direct-interop/avibe-direct-transport" >> "$GITHUB_ENV"
    ;;
  *run_desktop_main_flow_smoke.py*--build-only*)
    ext=""
    if [ "${{RUNNER_OS:-}}" = "Windows" ]; then ext=".exe"; fi
    printf '#!/bin/sh\\nexit 0\\n' > "{examples}/dsmoke_runner$ext"
    chmod +x "{examples}/dsmoke_runner$ext"
    ;;
esac
exit 0''',
    )

    write_stub(
        fake_bin / "cargo",
        f'''"{real_python}" "{recorder}" "cargo" "$@"
ext=""
if [ "${{RUNNER_OS:-}}" = "Windows" ]; then ext=".exe"; fi
prev=""
for arg in "$@"; do
  if [ "$prev" = "--example" ]; then
    printf '#!/bin/sh\\n"%s" "%s" "%s" "$@"\\nexit 0\\n' "{real_python}" "{recorder}" "$arg$ext" > "{examples}/$arg$ext"
    chmod +x "{examples}/$arg$ext"
  fi
  prev="$arg"
done
case "$*" in
  *direct::opening_tests::*)
    echo "test direct::opening_tests::cold_lan_first_navigation ... ok"
    echo "test direct::opening_tests::route_deadline_and_late_direct ... ok"
    echo "test direct::opening_tests::unchanged_renewal_keeps_the_lan_link_and_its_relay_grant ... ok"
    echo "test direct::opening_tests::publication_cancels_native_probe_and_page_renewal_promotes_the_same_listener ... ok"
    ;;
  *windows_native_account_jar_lifecycle*)
    echo "test instance_credentials::windows::tests::windows_native_account_jar_lifecycle ... ok"
    echo "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 388 filtered out; finished in 0.01s"
    ;;
esac
exit 0''',
    )

    for ps1_name in ("test-windows-computer-use-process.ps1", "test-windows-update.ps1"):
        write_stub(
            scripts_dir / ps1_name,
            f'"{real_python}" "{recorder}" "{ps1_name}" "$@"\nexit 0',
        )

    start_idx = next(
        i
        for i, s in enumerate(steps)
        if s.get("name") == "Install bootstrap, shared UI, and startup fixture dependencies"
    )
    end_idx = next(
        i
        for i, s in enumerate(steps)
        if s.get("name") == "Verify the composer draws its caret in a real WebView"
    )

    leg_env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RUNNER_OS": runner_os,
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_ENV": str(github_env),
        "HARNESS_TRACE": str(trace_file),
        "HARNESS_MATRIX": matrix_os,
    }
    pwsh_bin = shutil.which("pwsh")

    for step in steps[start_idx : end_idx + 1]:
        if not _desktop_shell_step_runs_on_matrix(step, runner_os=runner_os, matrix_os=matrix_os):
            continue
        run = str(step.get("run") or "")
        step_name = str(step.get("name") or "")
        wd_spec = step.get("working-directory")
        if wd_spec == ".":
            cwd = ws
        elif wd_spec == "ui":
            cwd = ws / "ui"
        else:
            cwd = desktop

        step_env = {**leg_env, "HARNESS_STEP": step_name}
        for key, raw_val in (step.get("env") or {}).items():
            val = str(raw_val).replace("${{ github.workspace }}", str(ws))
            val = val.replace("${{ matrix.os }}", matrix_os)
            py_rel = "Scripts/python.exe" if runner_os == "Windows" else "bin/python"
            val = val.replace(
                "${{ runner.os == 'Windows' && 'Scripts/python.exe' || 'bin/python' }}",
                py_rel,
            )
            step_env[key] = val

        shell_name = step.get("shell")
        if shell_name == "python":
            cmd = [real_python, "-c", run]
        elif shell_name in ("pwsh", "powershell"):
            if pwsh_bin:
                # On Linux CI, run PowerShell steps through real pwsh; wrap `.ps1`
                # invocations with matching pwsh stubs when invoking local scripts.
                for ps1_name in ("test-windows-computer-use-process.ps1", "test-windows-update.ps1"):
                    (scripts_dir / ps1_name).write_text(
                        f'& "{real_python}" "{recorder}" "{ps1_name}" @args\nexit 0\n',
                        encoding="utf-8",
                    )
                cmd = [pwsh_bin, "-NoProfile", "-NonInteractive", "-Command", run]
            else:
                active_lines = [
                    line.strip()
                    for line in run.splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]
                if len(active_lines) == 1 and active_lines[0].endswith(".ps1"):
                    cmd = ["bash", "-c", active_lines[0]]
                else:
                    case_vars: dict[str, str] = {}
                    cargo_line = ""
                    for line in active_lines:
                        m = re.match(r"^\$(\w+)\s*=\s*(['\"])(.*?)\2$", line)
                        if m:
                            case_vars[m.group(1)] = m.group(3)
                        elif "cargo test " in line:
                            cargo_line = line.split("=", 1)[-1].strip()
                            for var_name, var_val in case_vars.items():
                                cargo_line = cargo_line.replace(f"${var_name}", var_val)
                    assert cargo_line, f"Unhandled PowerShell step without pwsh: {step_name}"
                    cmd = ["bash", "-c", cargo_line]
        else:
            cmd = ["bash", "-c", run]

        res = subprocess.run(cmd, cwd=cwd, env=step_env, capture_output=True, text=True)
        assert res.returncode == 0, (matrix_os, step_name, res.returncode, res.stdout, res.stderr)

        for env_line in github_env.read_text(encoding="utf-8").splitlines():
            if "=" in env_line:
                k, v = env_line.split("=", 1)
                leg_env[k] = v

    return [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _assert_desktop_shell_matrix_behavior(steps: list[dict], base_dir: Path) -> None:
    def find_indices(records: list[dict], pred) -> list[int]:
        return [i for i, rec in enumerate(records) if pred(rec)]

    for runner_os, matrix_os in (
        ("macOS", "macos-26"),
        ("macOS", "xcode-27"),
        ("Windows", "windows-latest"),
    ):
        records = _run_desktop_shell_matrix_leg(
            steps, base_dir, runner_os=runner_os, matrix_os=matrix_os
        )

        # Shared checks executed on every matrix leg.
        desktop_npm_ci = find_indices(records, lambda r: r["tool"] == "npm" and r["cwd"] == "desktop" and r["argv"] == ["ci"])
        ui_npm_ci = find_indices(records, lambda r: r["tool"] == "npm" and r["cwd"] == "ui" and r["argv"] == ["ci"])
        pip_uv = find_indices(records, lambda r: r["tool"] == "python" and r["cwd"] == "ws" and "uv==0.13.7" in r["argv"])
        uv_sync = find_indices(records, lambda r: r["tool"] == "uv" and r["cwd"] == "ws" and r["argv"] == ["sync", "--frozen", "--no-install-project", "--no-dev"])
        pip_yaml = find_indices(records, lambda r: r["tool"] == "python" and r["cwd"] == "ws" and "PyYAML==6.0.3" in r["argv"])
        check_manifest = find_indices(records, lambda r: r["tool"] == "python" and r["cwd"] == "ws" and r["argv"] == ["desktop/scripts/prepare-cua-driver.py", "--check-manifest"])
        bootstrap_build = find_indices(records, lambda r: r["tool"] == "npm" and r["cwd"] == "desktop" and r["argv"] == ["run", "build"])
        workbench_build = find_indices(records, lambda r: r["tool"] == "node" and r["cwd"] == "ui" and r["argv"] == ["node_modules/vite/bin/vite.js", "build"])
        test_i18n = find_indices(records, lambda r: r["tool"] == "npm" and r["cwd"] == "desktop" and r["argv"] == ["run", "test:i18n"])
        test_bootstrap = find_indices(records, lambda r: r["tool"] == "npm" and r["cwd"] == "desktop" and r["argv"] == ["run", "test:bootstrap"])
        cargo_fetch = find_indices(records, lambda r: r["tool"] == "cargo" and r["cwd"] == "desktop" and r["argv"] == ["fetch", "--locked"])
        cargo_fmt = find_indices(records, lambda r: r["tool"] == "cargo" and r["cwd"] == "desktop" and r["argv"] == ["fmt", "--all", "--", "--check"])
        test_lib_bins_tests = find_indices(records, lambda r: r["tool"] == "cargo" and r["argv"] == ["test", "--locked", "--workspace", "--all-features", "--lib", "--bins", "--tests"])
        test_doc = find_indices(records, lambda r: r["tool"] == "cargo" and r["argv"] == ["test", "--locked", "--workspace", "--all-features", "--doc"])
        build_verify_update = find_indices(records, lambda r: r["tool"] == "cargo" and r["argv"] == ["build", "--locked", "--workspace", "--all-features", "--example", "verify_update"])
        sidecar_fixture = find_indices(records, lambda r: r["tool"] == "python" and r["argv"] == ["src-tauri/tests/direct_sidecar_fixture.py"])
        sidecar_connect = find_indices(records, lambda r: r["tool"] == "cargo" and "direct::interop::desktop_direct_real_sidecar" in r["argv"])
        lan_opening = find_indices(
            records,
            lambda r: r["tool"] == "cargo"
            and "direct::opening_tests::" in r["argv"]
            and "--ignored" in r["argv"],
        )
        assert len(lan_opening) == 1, matrix_os
        probe_bin = "direct_webview_probe.exe" if runner_os == "Windows" else "direct_webview_probe"
        direct_probe = find_indices(records, lambda r: r["tool"] == probe_bin)
        cmd_eof = find_indices(records, lambda r: r["tool"] == "cargo" and "cmd_start_stdout_reaches_eof" in r["argv"])
        cmd_timeout = find_indices(records, lambda r: r["tool"] == "cargo" and "cmd_start_receipt_timeout_override" in r["argv"])
        dsmoke_run = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:1] == ["src-tauri/tests/run_desktop_main_flow_smoke.py"] and "--fixtures" in r["argv"] and "--timeout" in r["argv"])
        build_shell = find_indices(records, lambda r: r["tool"] == "cargo" and r["argv"] == ["build", "--locked", "--workspace"])

        for label, idxs in (
            ("desktop npm ci", desktop_npm_ci),
            ("ui npm ci", ui_npm_ci),
            ("pip uv", pip_uv),
            ("uv sync", uv_sync),
            ("pip PyYAML", pip_yaml),
            ("check-manifest", check_manifest),
            ("bootstrap build", bootstrap_build),
            ("workbench build", workbench_build),
            ("test:i18n", test_i18n),
            ("test:bootstrap", test_bootstrap),
            ("cargo fetch", cargo_fetch),
            ("cargo fmt", cargo_fmt),
            ("cargo test --lib --bins --tests", test_lib_bins_tests),
            ("cargo test --doc", test_doc),
            ("verify_update", build_verify_update),
            ("direct_sidecar_fixture", sidecar_fixture),
            ("desktop_direct_real_sidecar", sidecar_connect),
            ("direct_webview_probe", direct_probe),
            ("cmd_start_stdout_reaches_eof", cmd_eof),
            ("cmd_start_receipt_timeout_override", cmd_timeout),
            ("DSMOKE", dsmoke_run),
            ("build shell", build_shell),
        ):
            assert idxs, (matrix_os, label)

        # Runtime env handoff and ordering invariants from real execution trace.
        assert records[sidecar_connect[0]]["env"].get("AVIBE_TEST_DIRECT_SIDECAR"), matrix_os
        assert records[cmd_eof[0]]["env"].get("AVIBE_TEST_PYTHON"), matrix_os
        assert records[cmd_timeout[0]]["env"].get("AVIBE_DESKTOP_READY_TIMEOUT_SECONDS") == "1", matrix_os
        assert max(desktop_npm_ci[0], ui_npm_ci[0]) < min(bootstrap_build[0], workbench_build[0]), matrix_os
        assert pip_uv[0] < uv_sync[0], matrix_os
        assert pip_yaml[0] < check_manifest[0], matrix_os
        assert cargo_fetch[0] < test_lib_bins_tests[0], matrix_os
        assert max(bootstrap_build[0], workbench_build[0]) < test_lib_bins_tests[0], matrix_os
        assert sidecar_fixture[0] < sidecar_connect[0], matrix_os
        assert uv_sync[0] < cmd_eof[0] < cmd_timeout[0] < dsmoke_run[0], matrix_os
        assert workbench_build[0] < dsmoke_run[0], matrix_os

        # Platform-specific checks.
        vault_probes = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:1] == ["src-tauri/tests/run_cookie_probe.py"] and any("vault_window_probe" in a for a in r["argv"]))
        sdk_check = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:2] == ["../scripts/desktop_release.py", "verify-macos-build-version"])
        retired_probe = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:2] == ["src-tauri/tests/run_cookie_probe.py", "target/debug/examples/retired_workbench_probe"])
        show_probe = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:2] == ["src-tauri/tests/run_cookie_probe.py", "target/debug/examples/show_window_probe"])
        composer_probe = find_indices(records, lambda r: r["tool"] == "python" and r["argv"][:2] == ["src-tauri/tests/run_cookie_probe.py", "target/debug/examples/composer_caret_probe"])

        win_cred = find_indices(records, lambda r: r["tool"] == "cargo" and "instance_credentials::windows::tests::windows_native_account_jar_lifecycle" in r["argv"])
        win_elevated = find_indices(records, lambda r: r["tool"] == "cargo" and "computer_use_process::tests::elevated_shell_is_refused_before_process_creation" in r["argv"])
        win_cu = find_indices(records, lambda r: r["tool"] == "test-windows-computer-use-process.ps1")
        win_update = find_indices(records, lambda r: r["tool"] == "test-windows-update.ps1")

        if runner_os == "macOS":
            assert len(vault_probes) == 6, matrix_os
            pages = [a.partition("=")[2] for i in vault_probes for a in records[i]["argv"] if a.startswith("AVIBE_VAULT_WINDOW_PROBE_PAGE=")]
            assert sorted(pages) == ["carried", "none", "used"], matrix_os
            assert sdk_check and retired_probe and show_probe, matrix_os
            assert (bool(composer_probe)) == (matrix_os == "macos-26"), matrix_os
            composer_prebuild = find_indices(
                records,
                lambda r: r["step"] == "Verify the Vault sandbox window boundary in a real WebView"
                and r["tool"] == "cargo"
                and "composer_caret_probe" in r["argv"],
            )
            assert bool(composer_prebuild) == (matrix_os == "macos-26"), matrix_os
            assert not (win_cred or win_elevated or win_cu or win_update), matrix_os
        else:
            assert win_cred and win_elevated and win_cu and win_update, matrix_os
            assert not (vault_probes or sdk_check or retired_probe or show_probe or composer_probe), matrix_os


def test_desktop_shell_matrix_parity_and_exclusive_timing_gates(tmp_path: Path) -> None:
    import copy

    shell = yaml.safe_load((ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8"))
    steps = shell["jobs"]["shell"]["steps"]

    # Pin exact `if` / unconditional OS binding for every named gate step.
    expected_step_ifs: dict[str, str | None] = {
        "Install bootstrap, shared UI, and startup fixture dependencies": None,
        "Install pinned driver validation dependency": None,
        "Validate private Runtime build inputs": None,
        "Build bootstrap and Workbench UI bundles and run static checks": None,
        "Verify the Vault sandbox window boundary in a real WebView": "runner.os == 'macOS'",
        "Test Rust": None,
        "Verify real Windows account credential storage (must run exactly once)": "runner.os == 'Windows'",
        "Verify released direct sidecar interop on loopback": None,
        "Test authenticated Desktop CONNECT against the verified sidecar": None,
        "Verify the direct path's WebView adapters in a real WebView": None,
        "Verify elevated shell cannot start the Computer Use driver": "runner.os == 'Windows'",
        "Verify ordinary-user Computer Use process ownership": "runner.os == 'Windows'",
        "Verify launcher stdout closes while Runtime children stay alive": None,
        "Verify shell timeout reaches the real startup producer": None,
        "Verify desktop main-flow smoke (DSMOKE-001..005) in a real WebView": None,
        "Verify Windows installer transaction with isolated native fixtures": "runner.os == 'Windows'",
        "Build the shell": None,
        "Verify macOS SDK and deployment target ceiling": "runner.os == 'macOS'",
        "Verify retired Workbench web views stop in a real WebView": "runner.os == 'macOS'",
        "Verify a Show window opens through the shell launch path": "runner.os == 'macOS'",
        "Verify the composer draws its caret in a real WebView": "runner.os == 'macOS' && matrix.os != 'xcode-27'",
    }
    by_name = {step.get("name"): step for step in steps}
    for name, expected_if in expected_step_ifs.items():
        assert name in by_name, f"missing desktop-shell step: {name}"
        assert by_name[name].get("if") == expected_if, (name, by_name[name].get("if"), expected_if)

    # Behavioral matrix-parity proof: execute every step across macos-26,
    # xcode-27, and windows-latest and verify recorded argv, env, and ordering.
    _assert_desktop_shell_matrix_behavior(steps, tmp_path / "real")

    # Negative control 1: commenting out a command while keeping identical text
    # in a comment must fail (proving the check tests execution, not grep).
    commented_uv = copy.deepcopy(steps)
    deps_step = next(
        s for s in commented_uv if s.get("name") == "Install bootstrap, shared UI, and startup fixture dependencies"
    )
    deps_step["run"] = deps_step["run"].replace(
        "(['uv', 'sync', '--frozen', '--no-install-project', '--no-dev'], '..'),",
        "# (['uv', 'sync', '--frozen', '--no-install-project', '--no-dev'], '..'),",
    )
    with pytest.raises(AssertionError):
        _assert_desktop_shell_matrix_behavior(commented_uv, tmp_path / "neg-comment-uv")

    commented_retired = copy.deepcopy(steps)
    retired_step = next(
        s for s in commented_retired if s.get("name") == "Verify retired Workbench web views stop in a real WebView"
    )
    retired_step["run"] = retired_step["run"].replace(
        "python src-tauri/tests/run_cookie_probe.py",
        "# python src-tauri/tests/run_cookie_probe.py",
    )
    with pytest.raises(AssertionError):
        _assert_desktop_shell_matrix_behavior(commented_retired, tmp_path / "neg-comment-retired")

    # Negative control 2: changing quote style in the Python prep scripts
    # (single -> double quotes) preserves runtime behavior and must stay green.
    re_quoted = copy.deepcopy(steps)
    for name in (
        "Install bootstrap, shared UI, and startup fixture dependencies",
        "Build bootstrap and Workbench UI bundles and run static checks",
    ):
        target_step = next(s for s in re_quoted if s.get("name") == name)
        target_step["run"] = re.sub(r"'([^'\n]*)'", r'"\1"', target_step["run"])
    _assert_desktop_shell_matrix_behavior(re_quoted, tmp_path / "neg-quote-style")

    # Every timing-sensitive, WebView, account-credential, sidecar, and DSMOKE
    # step runs exclusively (no concurrent background process or subshell).
    exclusive_step_names = [
        "Test Rust",
        "Verify real Windows account credential storage (must run exactly once)",
        "Verify released direct sidecar interop on loopback",
        "Test authenticated Desktop CONNECT against the verified sidecar",
        "Verify the direct path's WebView adapters in a real WebView",
        "Verify elevated shell cannot start the Computer Use driver",
        "Verify ordinary-user Computer Use process ownership",
        "Verify launcher stdout closes while Runtime children stay alive",
        "Verify shell timeout reaches the real startup producer",
        "Verify desktop main-flow smoke (DSMOKE-001..005) in a real WebView",
        "Verify Windows installer transaction with isolated native fixtures",
        "Verify retired Workbench web views stop in a real WebView",
        "Verify a Show window opens through the shell launch path",
    ]
    for name in exclusive_step_names:
        step = next(s for s in steps if s.get("name") == name)
        run = str(step.get("run") or "")
        assert "Start-Process" not in run, name
        assert "subprocess.Popen" not in run, name
        assert "threading.Thread" not in run, name
        assert not re.search(r"(?<!&)&\s*$", run, flags=re.MULTILINE), name

    timeout_step = next(
        s for s in steps if s.get("name") == "Verify shell timeout reaches the real startup producer"
    )
    assert timeout_step.get("if") is None
    assert (timeout_step.get("env") or {}).get("AVIBE_DESKTOP_READY_TIMEOUT_SECONDS") == "1"


@pytest.mark.parametrize(
    ("step_name", "fail_target", "expected_code", "expected_lane"),
    [
        ("Install bootstrap, shared UI, and startup fixture dependencies", "none", 0, None),
        ("Install bootstrap, shared UI, and startup fixture dependencies", "desktop_npm_ci", 11, "desktop-npm-ci"),
        ("Install bootstrap, shared UI, and startup fixture dependencies", "ui_npm_ci", 12, "ui-npm-ci"),
        ("Install bootstrap, shared UI, and startup fixture dependencies", "pip_uv", 13, "startup-venv"),
        ("Install bootstrap, shared UI, and startup fixture dependencies", "uv_sync", 14, "startup-venv"),
        ("Install bootstrap, shared UI, and startup fixture dependencies", "cargo_fetch", 15, "cargo-fetch"),
        ("Build bootstrap and Workbench UI bundles and run static checks", "none", 0, None),
        ("Build bootstrap and Workbench UI bundles and run static checks", "bootstrap_build", 21, "bootstrap-build"),
        ("Build bootstrap and Workbench UI bundles and run static checks", "workbench_build", 22, "workbench-build"),
        ("Build bootstrap and Workbench UI bundles and run static checks", "test_i18n", 23, "bootstrap-checks"),
        ("Build bootstrap and Workbench UI bundles and run static checks", "test_bootstrap", 24, "bootstrap-checks"),
        ("Build bootstrap and Workbench UI bundles and run static checks", "cargo_fmt", 25, "rustfmt"),
    ],
)
def test_desktop_shell_concurrent_prep_steps_propagate_every_command_failure_and_trace_logs(
    tmp_path: Path,
    step_name: str,
    fail_target: str,
    expected_code: int,
    expected_lane: str | None,
) -> None:
    shell = yaml.safe_load((ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8"))
    step = next(s for s in shell["jobs"]["shell"]["steps"] if s.get("name") == step_name)
    assert step.get("if") is None
    assert step.get("shell") == "python"

    ws = tmp_path / "ws"
    desktop = ws / "desktop"
    ws_scripts = ws / "scripts"
    ui_vite = ws / "ui/node_modules/vite/bin"
    runner_temp = tmp_path / "runner-temp"
    fake_bin = tmp_path / "bin"
    for directory in (desktop, ws_scripts, ui_vite, runner_temp, fake_bin):
        directory.mkdir(parents=True)
    (ws_scripts / "desktop_prep_lanes.py").symlink_to(ROOT / "scripts/desktop_prep_lanes.py")
    (ui_vite / "vite.js").write_text("", encoding="utf-8")

    trace = tmp_path / "trace.log"

    def write_stub(tool: str, body: str) -> None:
        path = fake_bin / tool
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    write_stub(
        "npm",
        '''dir="$(basename "$(pwd)")"
echo "npm:$dir:$*"
echo "npm:$dir:$*" >> "$TRACE"
case "$dir:$*" in
  "desktop:ci")
    [ "$FAIL_TARGET" = "desktop_npm_ci" ] && exit 11
    ;;
  "ui:ci")
    [ "$FAIL_TARGET" = "ui_npm_ci" ] && exit 12
    ;;
  "desktop:run build")
    [ "$FAIL_TARGET" = "bootstrap_build" ] && exit 21
    ;;
  "desktop:run test:i18n")
    [ "$FAIL_TARGET" = "test_i18n" ] && exit 23
    ;;
  "desktop:run test:bootstrap")
    [ "$FAIL_TARGET" = "test_bootstrap" ] && exit 24
    ;;
esac
exit 0''',
    )
    write_stub(
        "python",
        '''dir="$(basename "$(pwd)")"
echo "python:$dir:$*"
echo "python:$dir:$*" >> "$TRACE"
case "$*" in
  *"uv==0.13.7"*)
    [ "$FAIL_TARGET" = "pip_uv" ] && exit 13
    ;;
esac
exit 0''',
    )
    write_stub(
        "uv",
        '''dir="$(basename "$(pwd)")"
echo "uv:$dir:$*"
echo "uv:$dir:$*" >> "$TRACE"
[ "$FAIL_TARGET" = "uv_sync" ] && exit 14
exit 0''',
    )
    write_stub(
        "node",
        '''dir="$(basename "$(pwd)")"
printf 'node:%s:%s \\342\\234\\223 built\\n' "$dir" "$*"
echo "node:$dir:$*" >> "$TRACE"
[ "$FAIL_TARGET" = "workbench_build" ] && exit 22
exit 0''',
    )
    write_stub(
        "cargo",
        '''dir="$(basename "$(pwd)")"
echo "cargo:$dir:$*"
echo "cargo:$dir:$*" >> "$TRACE"
case "$*" in
  "fetch --locked")
    [ "$FAIL_TARGET" = "cargo_fetch" ] && exit 15
    ;;
  "fmt --all -- --check")
    [ "$FAIL_TARGET" = "cargo_fmt" ] && exit 25
    ;;
esac
exit 0''',
    )

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "TRACE": str(trace),
        "FAIL_TARGET": fail_target,
        # Simulate Windows cp1252 console default so non-ASCII tool output
        # (such as Vite's U+2713 checkmark) proves UTF-8 stdout reconfiguration.
        "PYTHONIOENCODING": "cp1252",
    }
    res = subprocess.run(
        [sys.executable, "-c", step["run"]],
        cwd=desktop,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == expected_code, (res.returncode, res.stdout, res.stderr)
    recorded = set(trace.read_text(encoding="utf-8").splitlines())

    if step_name == "Install bootstrap, shared UI, and startup fixture dependencies":
        all_lanes = ("desktop-npm-ci", "ui-npm-ci", "startup-venv", "cargo-fetch")
        if fail_target == "none":
            assert {
                "npm:desktop:ci",
                "npm:ui:ci",
                "python:ws:-m pip install --disable-pip-version-check --only-binary=:all: --no-deps uv==0.13.7",
                "uv:ws:sync --frozen --no-install-project --no-dev",
                "cargo:desktop:fetch --locked",
            } == recorded
        elif fail_target == "pip_uv":
            assert "uv:ws:sync --frozen --no-install-project --no-dev" not in recorded
            assert "npm:desktop:ci" in recorded and "npm:ui:ci" in recorded and "cargo:desktop:fetch --locked" in recorded
        elif fail_target == "uv_sync":
            assert "uv:ws:sync --frozen --no-install-project --no-dev" in recorded
            assert "npm:desktop:ci" in recorded and "npm:ui:ci" in recorded and "cargo:desktop:fetch --locked" in recorded
        elif fail_target == "cargo_fetch":
            assert "cargo:desktop:fetch --locked" in recorded
            assert "npm:desktop:ci" in recorded and "npm:ui:ci" in recorded
    else:
        all_lanes = ("bootstrap-build", "workbench-build", "bootstrap-checks", "rustfmt")
        if fail_target == "none":
            assert {
                "npm:desktop:run build",
                "node:ui:node_modules/vite/bin/vite.js build",
                "npm:desktop:run test:i18n",
                "npm:desktop:run test:bootstrap",
                "cargo:desktop:fmt --all -- --check",
            } == recorded
        elif fail_target == "test_i18n":
            assert "npm:desktop:run test:bootstrap" not in recorded
            assert "cargo:desktop:fmt --all -- --check" in recorded
        elif fail_target == "test_bootstrap":
            assert "npm:desktop:run test:bootstrap" in recorded
            assert "cargo:desktop:fmt --all -- --check" in recorded

    # Every lane writes both live prefixed stdout and a persisted RUNNER_TEMP log.
    for lane in all_lanes:
        log_file = runner_temp / f"desktop-prep-{lane}.log"
        assert log_file.is_file() and log_file.read_text(encoding="utf-8").strip(), lane
        assert f"[{lane}] " in res.stdout, (lane, res.stdout)
    if expected_lane is not None:
        assert f"[{expected_lane}] " in res.stdout


def test_desktop_shell_serial_boundary_steps_fail_closed_and_handoff_env(tmp_path: Path) -> None:
    shell = yaml.safe_load((ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8"))
    steps = shell["jobs"]["shell"]["steps"]
    sidecar_producer = next(
        s for s in steps if s.get("name") == "Verify released direct sidecar interop on loopback"
    )
    sidecar_consumer = next(
        s for s in steps if s.get("name") == "Test authenticated Desktop CONNECT against the verified sidecar"
    )
    direct_probe_step = next(
        s for s in steps if s.get("name") == "Verify the direct path's WebView adapters in a real WebView"
    )
    timeout_override_step = next(
        s for s in steps if s.get("name") == "Verify shell timeout reaches the real startup producer"
    )

    ws = tmp_path / "ws"
    desktop = ws / "desktop"
    examples = desktop / "target/debug/examples"
    runner_temp = tmp_path / "runner-temp"
    fake_bin = tmp_path / "bin"
    github_env = tmp_path / "github.env"
    for directory in (examples, runner_temp, fake_bin):
        directory.mkdir(parents=True)
    github_env.write_text("", encoding="utf-8")

    def write_stub(path: Path, body: str) -> None:
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    write_stub(
        fake_bin / "python",
        f'''if [ "${{FAIL_SIDECAR:-0}}" = "1" ]; then exit 37; fi
echo "AVIBE_TEST_DIRECT_SIDECAR={runner_temp}/desktop-direct-interop/avibe-direct-transport" >> "$GITHUB_ENV"
exit 0''',
    )
    write_stub(
        fake_bin / "cargo",
        '''case "$*" in
  *desktop_direct_real_sidecar*)
    [ -n "${AVIBE_TEST_DIRECT_SIDECAR:-}" ] || exit 43
    exit 0
    ;;
  *cmd_start_receipt_timeout_override*)
    [ "${AVIBE_DESKTOP_READY_TIMEOUT_SECONDS:-}" = "1" ] || exit 44
    [ "${FAIL_TIMEOUT_OVERRIDE:-0}" = "1" ] && exit 19
    exit 0
    ;;
  *)
    exit 0
    ;;
esac''',
    )
    for binary in ("direct_webview_probe", "direct_webview_probe.exe"):
        write_stub(examples / binary, 'if [ "${FAIL_PROBE:-0}" = "1" ]; then exit 17; fi\nexit 0')

    base_env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(github_env),
    }

    # 1. Failing sidecar producer blocks the consumer and never exports GITHUB_ENV.
    res_prod_fail = subprocess.run(
        ["bash", "-c", sidecar_producer["run"]],
        cwd=desktop,
        env={**base_env, "FAIL_SIDECAR": "1"},
        capture_output=True,
        text=True,
    )
    assert res_prod_fail.returncode == 37
    assert "AVIBE_TEST_DIRECT_SIDECAR=" not in github_env.read_text(encoding="utf-8")

    # 2. Passing producer exports GITHUB_ENV across the step boundary to CONNECT.
    res_prod_ok = subprocess.run(
        ["bash", "-c", sidecar_producer["run"]],
        cwd=desktop,
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert res_prod_ok.returncode == 0
    consumer_env = dict(base_env)
    for line in github_env.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            consumer_env[k] = v
    res_cons_ok = subprocess.run(
        ["bash", "-c", sidecar_consumer["run"]],
        cwd=desktop,
        env=consumer_env,
        capture_output=True,
        text=True,
    )
    assert res_cons_ok.returncode == 0

    # 3. Direct WebView probe failure exits non-zero on both macOS and Windows
    # (blocking subsequent serial steps: CU ownership, cmd_start_*, DSMOKE).
    for runner_os in ("macOS", "Windows"):
        res_probe_fail = subprocess.run(
            ["bash", "-c", direct_probe_step["run"]],
            cwd=desktop,
            env={**base_env, "RUNNER_OS": runner_os, "FAIL_PROBE": "1"},
            capture_output=True,
            text=True,
        )
        assert res_probe_fail.returncode == 17, runner_os
        res_probe_ok = subprocess.run(
            ["bash", "-c", direct_probe_step["run"]],
            cwd=desktop,
            env={**base_env, "RUNNER_OS": runner_os},
            capture_output=True,
            text=True,
        )
        assert res_probe_ok.returncode == 0, runner_os

    # 4. Standalone cmd_start_receipt_timeout_override passes READY_TIMEOUT=1 and
    # propagates failures directly.
    timeout_env = {**base_env, "AVIBE_DESKTOP_READY_TIMEOUT_SECONDS": "1"}
    res_to_ok = subprocess.run(
        ["bash", "-c", timeout_override_step["run"]],
        cwd=desktop,
        env=timeout_env,
        capture_output=True,
        text=True,
    )
    assert res_to_ok.returncode == 0
    res_to_fail = subprocess.run(
        ["bash", "-c", timeout_override_step["run"]],
        cwd=desktop,
        env={**timeout_env, "FAIL_TIMEOUT_OVERRIDE": "1"},
        capture_output=True,
        text=True,
    )
    assert res_to_fail.returncode == 19


def test_desktop_prep_lanes_utf8_reconfigure_sink_failure_drain_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from scripts.desktop_prep_lanes import run_lanes

    # 1. Strict cp1252 output pipe with non-cp1252 character (U+2713) followed
    # by a terminal marker: a strict cp1252 stream that cannot be reconfigured
    # reproduces UnicodeEncodeError (while run_lanes still drains the child to
    # EOF); a real strict cp1252 TextIOWrapper is unconditionally reconfigured
    # to UTF-8/replace on both stdout and stderr and completes with exit 0.
    class StrictCp1252NoReconfigure:
        def __init__(self) -> None:
            self._inner = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")

        def write(self, text: str) -> int:
            return self._inner.write(text)

        def flush(self) -> None:
            self._inner.flush()

        def getvalue(self) -> str:
            self._inner.flush()
            return self._inner.buffer.getvalue().decode("cp1252", errors="replace")

    marker_before = tmp_path / "cp1252-before.done"
    marker_after = tmp_path / "cp1252-after.done"
    emitter = (
        "import pathlib, sys; "
        "sys.stdout.reconfigure(encoding='utf-8'); "
        "print('\\u2713 built in 0.5s', flush=True); "
        "print('TERMINAL_MARKER', flush=True); "
        "pathlib.Path(sys.argv[1]).write_text('drained', encoding='utf-8')"
    )

    strict_out_before = StrictCp1252NoReconfigure()
    strict_err_before = StrictCp1252NoReconfigure()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "logs-before"))
    monkeypatch.setattr(sys, "stdout", strict_out_before)
    monkeypatch.setattr(sys, "stderr", strict_err_before)
    code_before = run_lanes(
        [("cp1252-lane", [([sys.executable, "-c", emitter, str(marker_before)], str(tmp_path))])],
    )
    assert code_before == 1
    assert marker_before.read_text(encoding="utf-8") == "drained"
    assert "UnicodeEncodeError" in strict_err_before.getvalue()

    strict_out_after = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    strict_err_after = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "logs-after"))
    monkeypatch.setattr(sys, "stdout", strict_out_after)
    monkeypatch.setattr(sys, "stderr", strict_err_after)
    code_after = run_lanes(
        [("cp1252-lane", [([sys.executable, "-c", emitter, str(marker_after)], str(tmp_path))])],
    )
    assert code_after == 0
    assert strict_out_after.encoding.lower() == "utf-8" and strict_out_after.errors == "replace"
    assert strict_err_after.encoding.lower() == "utf-8" and strict_err_after.errors == "replace"
    assert marker_after.read_text(encoding="utf-8") == "drained"
    strict_out_after.flush()
    out_text = strict_out_after.buffer.getvalue().decode("utf-8")
    assert "\u2713 built in 0.5s" in out_text and "TERMINAL_MARKER" in out_text
    log_text = (tmp_path / "logs-after/desktop-prep-cp1252-lane.log").read_text(encoding="utf-8")
    assert "\u2713 built in 0.5s" in log_text and "TERMINAL_MARKER" in log_text

    # 2. Mid-stream failure on a single sink (stdout or log) must latch the
    # error, keep draining the child pipe to EOF, wait for the child, and never
    # swallow a real non-zero child exit code.
    class FailingWriter:
        def __init__(self, fail_after: int = 0) -> None:
            self.calls = 0
            self.fail_after = fail_after

        def write(self, text: str) -> int:
            self.calls += 1
            if self.calls > self.fail_after:
                raise OSError("simulated sink write failure")
            return len(text)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    multi_line_child = (
        "import pathlib, sys; "
        "[print(f'line-{i}', flush=True) for i in range(40)]; "
        "pathlib.Path(sys.argv[1]).write_text('eof-reached', encoding='utf-8'); "
        "sys.exit(int(sys.argv[2]))"
    )
    orig_path_open = Path.open
    for child_exit, expected_exit in ((0, 1), (23, 23)):
        eof_marker = tmp_path / f"drain-stdout-{child_exit}.done"
        err_buf = io.StringIO()
        monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / f"logs-drain-stdout-{child_exit}"))
        monkeypatch.setattr(sys, "stdout", FailingWriter(fail_after=1))
        monkeypatch.setattr(sys, "stderr", err_buf)
        code = run_lanes(
            [("drain-lane", [([sys.executable, "-c", multi_line_child, str(eof_marker), str(child_exit)], str(tmp_path))])],
        )
        assert code == expected_exit
        assert eof_marker.read_text(encoding="utf-8") == "eof-reached"
        # Healthy log sink still received all lines up to EOF.
        persisted = (tmp_path / f"logs-drain-stdout-{child_exit}/desktop-prep-drain-lane.log").read_text(encoding="utf-8")
        assert "line-39" in persisted
        assert "stdout write failed" in err_buf.getvalue()

        eof_marker_log = tmp_path / f"drain-log-{child_exit}.done"
        out_buf = io.StringIO()
        err_buf_log = io.StringIO()

        def failing_log_open(self: Path, *args, **kwargs):
            if self.name == "desktop-prep-drain-log-lane.log":
                return FailingWriter(fail_after=1)
            return orig_path_open(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setenv("RUNNER_TEMP", str(tmp_path / f"logs-drain-log-{child_exit}"))
            mp.setattr(sys, "stdout", out_buf)
            mp.setattr(sys, "stderr", err_buf_log)
            mp.setattr(Path, "open", failing_log_open)
            code_log = run_lanes(
                [("drain-log-lane", [([sys.executable, "-c", multi_line_child, str(eof_marker_log), str(child_exit)], str(tmp_path))])],
            )
        assert code_log == expected_exit
        assert eof_marker_log.read_text(encoding="utf-8") == "eof-reached"
        assert "line-39" in out_buf.getvalue()
        assert "log write failed" in err_buf_log.getvalue()

    # 3. Missing command returns 127 and records the missing executable.
    err_missing = io.StringIO()
    out_missing = io.StringIO()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "logs-missing"))
    monkeypatch.setattr(sys, "stdout", out_missing)
    monkeypatch.setattr(sys, "stderr", err_missing)
    code_missing = run_lanes(
        [("missing-cmd", [(["definitely-nonexistent-avibe-tool-xyz", "--version"], str(tmp_path))])],
    )
    assert code_missing == 127
    assert "definitely-nonexistent-avibe-tool-xyz" in err_missing.getvalue()
    assert "executable not found on PATH" in (tmp_path / "logs-missing/desktop-prep-missing-cmd.log").read_text(encoding="utf-8")

    # 4. Popen launch error (e.g., missing cwd) returns non-zero without crashing
    # the thread and still joins sibling lanes.
    sibling_marker = tmp_path / "sibling-joined.done"
    err_cwd = io.StringIO()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "logs-bad-cwd"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", err_cwd)
    code_cwd = run_lanes(
        [
            ("bad-cwd", [([sys.executable, "-c", "pass"], str(tmp_path / "does-not-exist"))]),
            ("good-sibling", [([sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ok')", str(sibling_marker)], str(tmp_path))]),
        ],
    )
    assert code_cwd == 1
    assert sibling_marker.read_text(encoding="utf-8") == "ok"
    assert "bad-cwd" in err_cwd.getvalue() and "launch error" in err_cwd.getvalue()

    # 5. Two lanes failing concurrently report deterministically in lane
    # declaration order while preserving both failure reasons in stderr.
    err_both = io.StringIO()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "logs-both"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", err_both)
    code_both = run_lanes(
        [
            ("first-lane", [([sys.executable, "-c", "import time, sys; time.sleep(0.05); sys.exit(11)"], str(tmp_path))]),
            ("second-lane", [([sys.executable, "-c", "import sys; sys.exit(22)"], str(tmp_path))]),
        ],
    )
    assert code_both == 11
    summary = err_both.getvalue()
    assert "first-lane" in summary and "exit=11" in summary
    assert "second-lane" in summary and "exit=22" in summary
    assert "reporting first failure in lane order: first-lane exit=11" in summary


def test_python_tia_runtime_telemetry_artifact_is_master_only_and_ungated_on_prs() -> None:
    """Master push Python 3.12 shards upload JSONL metrics and publish a compact map without touching PR gates."""
    jobs = _jobs()
    shard = jobs["unit-test-shards"]
    master_py312 = "github.event_name == 'push' && github.ref == 'refs/heads/master' && matrix.python == '3.12'"

    run_step, = [
        step for step in shard["steps"]
        if step.get("name") == "Run unit tests shard ${{ matrix.shard }}/${{ matrix.shard-total }}"
    ]
    assert run_step["env"]["CI_TEST_METRICS_MODULES"] == f"${{{{ {master_py312} && '1' || '' }}}}"
    assert run_step["env"]["CI_TEST_METRICS_FILE"] == (
        f"${{{{ {master_py312} && format('/tmp/ci-test-metrics-shard-{{0}}.jsonl', matrix.shard) || '' }}}}"
    )

    upload_step, = [
        step for step in shard["steps"]
        if step.get("name") == "Upload Python TIA runtime metrics shard"
    ]
    assert upload_step["if"] == master_py312
    assert upload_step["uses"] == "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    assert upload_step["with"] == {
        "name": "python-tia-metrics-shard-${{ matrix.shard }}",
        "path": "/tmp/ci-test-metrics-shard-${{ matrix.shard }}.jsonl",
        "if-no-files-found": "warn",
        "retention-days": 3,
    }

    pub = jobs["publish-python-tia-map"]
    assert pub["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/master'"
    assert pub["needs"] == ["changes", "unit-test-shards"]
    assert pub["runs-on"] == "ubuntu-latest"
    assert pub["permissions"] == {"contents": "read"}

    dl_step, = [s for s in pub["steps"] if s.get("uses", "").startswith("actions/download-artifact@")]
    assert dl_step["with"]["pattern"] == "python-tia-metrics-shard-*"

    build_step, = [s for s in pub["steps"] if "scripts/build_python_tia_runtime_map.py" in s.get("run", "")]
    assert "--expected-input-files ${{ fromJSON(needs.changes.outputs.unit_total)[0] }}" in build_step["run"]
    assert "--out python-tia-runtime-map.json" in build_step["run"]

    pub_upload, = [s for s in pub["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert pub_upload["with"] == {
        "name": "python-tia-runtime-map",
        "path": "python-tia-runtime-map.json",
        "if-no-files-found": "error",
        "retention-days": 14,
    }

    # Must NOT be added to any PR-required gate or master-full-backstop.
    for gate in ("fast-gate", "sensitive-proof", "unit-tests", "master-full-backstop"):
        needs = jobs[gate].get("needs", [])
        assert "publish-python-tia-map" not in ([needs] if isinstance(needs, str) else needs)


@pytest.mark.parametrize(
    "failing_script",
    [
        None,
        "validate:theme",
        "typecheck:tests",
        "typecheck:design",
        "test:dev-event-proxy",
        "lint",
        "typecheck:e2e",
    ],
)
def test_ui_checks_static_step_overlaps_theme_safely_and_fails_closed(
    tmp_path: Path,
    failing_script: str | None,
) -> None:
    """Every static check in ui-checks (static) runs and fails closed without swallowing errors."""
    bash = shutil.which("bash")
    assert bash, "ui-checks runs with bash on ubuntu-latest"
    step, = [
        s for s in _jobs()["ui-checks"]["steps"]
        if s.get("name") == "Validate UI types and static contracts"
    ]
    script_body = step["run"]
    subprocess.run([bash, "-n"], input=script_body, text=True, check=True)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log_file = tmp_path / "npm-calls.log"
    barrier_dir = tmp_path / "barrier"
    fake_npm = fake_bin / "npm"
    fake_npm.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(log_file))}\n'
        'if [ "$1" = "run" ] && [ "${2:-}" = "validate:theme" ]; then\n'
        '  echo "THEME_OUTPUT_MARKER"\n'
        "fi\n"
        'if [ "$1" = "run" ] && [ "${2:-}" = "lint" ]; then\n'
        '  echo "LINT_OUTPUT_MARKER"\n'
        "fi\n"
        'if [ "${CHECK_OVERLAP:-0}" = "1" ] && [ "$1" = "run" ] && [[ "${2:-}" =~ ^(validate:theme|lint|typecheck:tests)$ ]]; then\n'
        f'  bdir={shlex.quote(str(barrier_dir))}\n'
        '  mkdir -p "$bdir"\n'
        '  touch "$bdir/${2//:/_}"\n'
        '  for _ in $(seq 1 100); do\n'
        '    if [ -f "$bdir/validate_theme" ] && [ -f "$bdir/lint" ] && [ -f "$bdir/typecheck_tests" ]; then\n'
        '      break\n'
        '    fi\n'
        '    sleep 0.05\n'
        '  done\n'
        '  if [ ! -f "$bdir/validate_theme" ] || [ ! -f "$bdir/lint" ] || [ ! -f "$bdir/typecheck_tests" ]; then\n'
        '    echo "OVERLAP_BARRIER_TIMEOUT_${2}" >&2\n'
        '    exit 23\n'
        '  fi\n'
        "fi\n"
        'if [ "$1" = "run" ] && [ "${2:-}" = "${FAIL_SCRIPT:-}" ]; then\n'
        '  echo "FAILING_${2}" >&2\n'
        "  exit 17\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_npm.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAIL_SCRIPT": failing_script or "",
        "CHECK_OVERLAP": "1" if failing_script is None else "0",
    }
    res = subprocess.run(
        [bash, "-e", "-c", script_body],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert "THEME_OUTPUT_MARKER" in res.stdout
    assert "LINT_OUTPUT_MARKER" in res.stdout
    called = log_file.read_text(encoding="utf-8").splitlines()
    if failing_script is None:
        assert res.returncode == 0, res.stdout + res.stderr
        assert set(called) == {
            "ci",
            "run validate:theme",
            "run typecheck:tests",
            "run typecheck:design",
            "run test:dev-event-proxy",
            "run lint",
            "run typecheck:e2e",
        }
    else:
        assert res.returncode != 0, f"Expected failure when {failing_script} fails"
        assert f"FAILING_{failing_script}" in (res.stdout + res.stderr)


def test_windows_arm_x64_python_toolcache_is_cached_cleanly_before_package_installs() -> None:
    """Every windows-11-arm job requesting x64 Python 3.12 caches only the pristine x64 toolcache."""
    jobs = _jobs()
    expected_jobs = {"model-hub-lifecycle-native", "windows-model-hub", "windows-agent"}
    expected_key = "${{ runner.os }}-${{ runner.arch }}-python-toolcache-3.12-x64-v1"
    expected_paths = [
        "${{ runner.tool_cache }}/Python/3.12.*/x64",
        "${{ runner.tool_cache }}/Python/3.12.*/x64.complete",
    ]

    discovered_arm_x64_jobs = set()
    for job_name, job in jobs.items():
        if "windows-11-arm" not in yaml.safe_dump(job.get("strategy", {})) and job.get("runs-on") != "windows-11-arm":
            continue
        for step in job.get("steps", []):
            if not step.get("uses", "").startswith("actions/setup-python@"):
                continue
            step_with = step.get("with", {})
            if str(step_with.get("python-version")) == "3.12" and step.get("if") != "matrix.runner == 'windows-latest'":
                discovered_arm_x64_jobs.add(job_name)
    assert discovered_arm_x64_jobs == expected_jobs

    for job_name in sorted(expected_jobs):
        steps = jobs[job_name]["steps"]
        restore_idx, restore = next(
            (i, s) for i, s in enumerate(steps)
            if s.get("name") == "Restore Windows Arm x64 Python 3.12 toolcache"
        )
        save_idx, save = next(
            (i, s) for i, s in enumerate(steps)
            if s.get("name") == "Save Windows Arm x64 Python 3.12 toolcache"
        )
        setup_indices = [
            i for i, s in enumerate(steps)
            if s.get("uses", "").startswith("actions/setup-python@")
        ]
        verify_idx, verify = next(
            (i, s) for i, s in enumerate(steps)
            if s.get("name") in {"Require requested interpreter", "Require the requested Python"}
        )
        first_pkg_install_idx = next(
            i for i, s in enumerate(steps)
            if "uv==0.13.7" in s.get("run", "") or "uv pip install" in s.get("run", "")
        )
        assert restore["uses"] == "actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
        assert save["uses"] == "actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
        assert restore["id"] == "python_toolcache"
        assert "runner.os == 'Windows' && runner.arch == 'ARM64'" in restore["if"]
        assert "runner.os == 'Windows' && runner.arch == 'ARM64'" in save["if"]
        assert "steps.python_toolcache.outputs.cache-hit != 'true'" in save["if"]
        assert any(s.get("id") == "python_retry" for s in steps)
        assert not verify.get("if") and not verify.get("continue-on-error")
        assert "win-amd64" in verify["run"]
        assert "3.12" in verify["run"] or "(3, 12)" in verify["run"]
        for cache_step in (restore, save):
            assert [p.strip() for p in cache_step["with"]["path"].splitlines() if p.strip()] == expected_paths
            assert cache_step["with"]["key"] == expected_key
            assert "restore-keys" not in cache_step["with"]
        assert restore_idx < setup_indices[0] <= setup_indices[-1] < verify_idx < save_idx < first_pkg_install_idx


def test_manifest_consistency_lanes_run_concurrently_and_fail_closed(tmp_path: Path) -> None:
    """manifest-consistency runs its 15 contract files in parallel with strict fail-closed checks."""
    mc_steps = _jobs()["manifest-consistency"]["steps"]
    exercise_step, = [
        s for s in mc_steps
        if s.get("name") == "Exercise routing, required contexts and workflow contracts"
    ]
    run_cmd = exercise_step["run"]
    assert "scripts/ci_manifest_consistency_lanes.py" in run_cmd
    assert "--workers 4" in run_cmd
    assert "-k 'not unit_file and not file_metrics and not shard_lanes and not release_gating_is_read'" in run_cmd
    for expected_file in (
        "tests/test_ci_scope.py",
        "tests/test_ci_manifest_guard.py",
        "tests/test_ci_native_pr_tests.py",
        "tests/test_ci_rc_candidate_full.py",
        "tests/test_ci_release_backstop.py",
        "tests/test_ci_docs_only.py",
        "tests/test_ci_scenario_evidence.py",
        "tests/test_ios_method_gate.py",
        "tests/test_ios_candidate_proof.py",
        "tests/test_ios_workflow_shell_syntax.py",
        "tests/test_testflight_source_gate.py",
        "tests/test_workflow_call_permissions.py",
        "tests/test_workflow_runner_isolation.py",
        "tests/test_repository_guidance.py",
        "tests/test_ci_pipeline.py",
    ):
        assert expected_file in run_cmd, expected_file

    # Exercise true concurrency + unique JUnit XML + fail-closed behaviors in an isolated directory.
    tdir = tmp_path / "tests"
    tdir.mkdir()
    barrier_dir = tmp_path / "barrier"
    barrier_src = (
        "import pathlib, time\n"
        f"BARRIER = pathlib.Path({str(barrier_dir)!r})\n"
        "def test_meet():\n"
        "    BARRIER.mkdir(exist_ok=True)\n"
        "    (BARRIER / '{me}').touch()\n"
        "    deadline = time.monotonic() + 10\n"
        "    while not (BARRIER / '{other}').exists():\n"
        "        assert time.monotonic() < deadline, 'sibling worker never ran concurrently'\n"
        "        time.sleep(0.05)\n"
    )
    (tdir / "test_a.py").write_text(barrier_src.format(me="a", other="b"), encoding="utf-8")
    (tdir / "test_b.py").write_text(barrier_src.format(me="b", other="a"), encoding="utf-8")
    (tdir / "test_skip.py").write_text(
        "import pytest\ndef test_ok():\n    assert True\ndef test_s():\n    pytest.skip('platform')\n",
        encoding="utf-8",
    )
    (tdir / "test_fail.py").write_text("def test_boom():\n    assert False\n", encoding="utf-8")
    (tdir / "test_empty.py").write_text("def test_filtered():\n    assert True\n", encoding="utf-8")

    runner = str(ROOT / "scripts/ci_manifest_consistency_lanes.py")
    base_env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}

    # 1. Parallel execution succeeds and emits unique JUnit XML files when AVIBE_CI_JUNIT_DIR is set.
    junit_dir = tmp_path / "junit"
    ok_res = subprocess.run(
        [sys.executable, runner, "--workers", "2", "tests/test_a.py", "tests/test_b.py", "tests/test_skip.py"],
        cwd=tmp_path,
        env={**base_env, "AVIBE_CI_JUNIT_DIR": str(junit_dir)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
    assert "PASS 3/3 target(s)" in ok_res.stdout
    assert len(list(junit_dir.glob("*.xml"))) == 3

    # 2. Assertion failure fails closed.
    fail_res = subprocess.run(
        [sys.executable, runner, "--workers", "2", "tests/test_a.py", "tests/test_b.py", "tests/test_fail.py"],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert fail_res.returncode == 1
    assert "tests/test_fail.py" in fail_res.stderr

    # 3. --fail-on-skip rejects skipped tests.
    skip_res = subprocess.run(
        [sys.executable, runner, "--workers", "2", "--fail-on-skip", "tests/test_skip.py"],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert skip_res.returncode == 1
    assert "disallowed skip" in (skip_res.stdout + skip_res.stderr)

    # 4. Target whose tests are all deselected fails closed (pytest exit code 5 / zero passed).
    empty_res = subprocess.run(
        [sys.executable, runner, "--workers", "1", "-k", "not filtered", "tests/test_empty.py"],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert empty_res.returncode == 1

    # 5. Duplicate or missing target fails closed with exit code 2.
    dup_res = subprocess.run(
        [sys.executable, runner, "--workers", "2", "tests/test_skip.py", "tests/test_skip.py"],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert dup_res.returncode == 2
    missing_res = subprocess.run(
        [sys.executable, runner, "--workers", "2", "tests/does_not_exist.py"],
        cwd=tmp_path,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert missing_res.returncode == 2


def _is_pr_or_merge_group_only(cond: str) -> bool:
    prefix = "always() && (github.event_name == 'pull_request' || github.event_name == 'merge_group')"
    cond = cond.strip()
    if cond == prefix:
        return True
    if not cond.startswith(f"{prefix} && "):
        return False
    tail = cond[len(f"{prefix} && ") :].strip()
    if not tail:
        return False
    depth = 0
    in_quote = False
    idx = 0
    while idx < len(tail):
        ch = tail[idx]
        if in_quote:
            if ch == "'":
                if idx + 1 < len(tail) and tail[idx + 1] == "'":
                    idx += 2
                    continue
                in_quote = False
            idx += 1
            continue
        if ch == "'":
            in_quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        elif depth == 0 and tail[idx : idx + 2] == "||":
            return False
        idx += 1
    return not in_quote and depth == 0


def test_lint_master_jobs_declare_bounded_timeout_minutes() -> None:
    jobs = _jobs()
    raw_needs = jobs["master-full-backstop"].get("needs", [])
    backstop_needs = {raw_needs} if isinstance(raw_needs, str) else set(raw_needs)
    pr_only_jobs = {"fast-gate", "sensitive-proof"}

    for name in sorted(pr_only_jobs):
        assert name in jobs, f"Expected PR/merge_group-only job {name!r} in lint.yml"
        assert name not in backstop_needs, f"{name!r} is in master-full-backstop.needs and must be bounded"
        cond = str(jobs[name].get("if", ""))
        assert _is_pr_or_merge_group_only(cond), (
            f"{name!r} condition must remain restricted to pull_request/merge_group: {cond!r}"
        )

    unbounded: list[str] = []
    for name, job in jobs.items():
        if "uses" in job:
            # GitHub Actions disallows timeout-minutes on reusable workflow callers.
            assert "timeout-minutes" not in job, f"Reusable caller {name!r} must not set timeout-minutes"
            continue
        if name in pr_only_jobs:
            continue
        timeout = job.get("timeout-minutes")
        if name == "windows-agent" and timeout == "${{ matrix.minutes }}":
            matrix = job["strategy"]["matrix"]
            assert set(matrix) == {"include"} and matrix["include"]
            for index, row in enumerate(matrix["include"]):
                minutes = row.get("minutes")
                if type(minutes) is not int or not 1 <= minutes <= 30:
                    unbounded.append(f"{name}[{index}]={minutes!r}")
            continue
        max_minutes = 45 if name == "ui-browser-checks" else 30
        if type(timeout) is not int or not (1 <= timeout <= max_minutes):
            unbounded.append(f"{name}={timeout!r}")

    assert not unbounded, (
        "Every non-reusable lint.yml job that can run on master must declare an integer "
        f"timeout-minutes (<= 45 for ui-browser-checks, <= 30 otherwise); got: {', '.join(unbounded)}"
    )
