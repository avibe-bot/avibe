"""The container entry script starts the service first when a device storage move is pending.

The script is run as it ships, with a stand-in `python` that records every call and answers the two device
start questions from the environment. What is checked is the order of the calls, not the Python behind them
(that is tests/test_docker_start.py) and not a real container (the container job in CI).
"""
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docker-entrypoint.sh"

FAKE_PYTHON = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
    *"vibe.docker_start decide"*) echo "${FAKE_ORDER:-0}" ;;
    *"vibe.docker_start wait"*) exit "${FAKE_WAIT_EXIT:-0}" ;;
    *get_runtime_dir*) echo "$FAKE_RUNTIME" ;;
    "main.py"|*run_ui_server*) exec sleep 30 ;;
esac
exit 0
"""


def run_full(tmp_path, *, order: str, wait_exit: str = "0", until: str):
    if shutil.which("bash") is None or os.name == "nt":
        pytest.skip("needs bash")
    bin_dir, runtime = tmp_path / "bin", tmp_path / "runtime"
    bin_dir.mkdir()
    runtime.mkdir()
    fake = bin_dir / "python"
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log), "FAKE_RUNTIME": str(runtime),
           "FAKE_ORDER": order, "FAKE_WAIT_EXIT": wait_exit}
    process = subprocess.Popen(["bash", str(SCRIPT), "full"], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None and until not in log.read_text():
            time.sleep(0.05)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)  # its trap would carry on supervising the stand-in's sleepers
        process.wait(timeout=15)
    return [line for line in log.read_text().splitlines() if line], process.returncode


def positions(calls, *needles):
    return [next(i for i, call in enumerate(calls) if needle in call) for needle in needles]


def test_a_pending_move_starts_the_service_and_waits_for_it_before_the_ui_server(tmp_path):
    calls, _ = run_full(tmp_path, order="1", until="run_ui_server")
    decide, service, wait, ui = positions(calls, "vibe.docker_start decide", "main.py", "vibe.docker_start wait", "run_ui_server")
    assert decide < service < wait < ui  # decided before the service starts, waited for before the UI starts


def test_no_pending_move_starts_the_ui_server_without_waiting(tmp_path):
    calls, _ = run_full(tmp_path, order="0", until="run_ui_server")
    assert not any("vibe.docker_start wait" in call for call in calls)
    decide, service, ui = positions(calls, "vibe.docker_start decide", "main.py", "run_ui_server")
    assert decide < service < ui


def test_a_service_that_does_not_finish_its_handoff_stops_the_container_before_the_ui_server(tmp_path):
    calls, code = run_full(tmp_path, order="1", wait_exit="1", until="stopped")
    assert not any("run_ui_server" in call for call in calls) and code == 1
