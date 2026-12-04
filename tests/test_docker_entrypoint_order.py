"""The container entry script starts the service first when a device storage move is pending.

The script is run as it ships, with a stand-in `python` that records every call and answers the two device
start questions from the environment. What is checked is the order of the calls and how the script leaves,
not the Python behind them (tests/test_docker_start.py) and not a real container (the container job in CI).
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
    *"vibe.docker_start wait"*) sleep "${FAKE_WAIT_SLEEP:-0}"; exit "${FAKE_WAIT_EXIT:-0}" ;;
    *get_runtime_dir*) echo "$FAKE_RUNTIME" ;;
    "main.py") exec sleep "${FAKE_SERVICE_SLEEP:-30}" ;;
    *run_ui_server*) exec sleep 30 ;;
esac
exit 0
"""


class Entry:
    def __init__(self, tmp_path, **env):
        if shutil.which("bash") is None or os.name == "nt":
            pytest.skip("needs bash")
        bin_dir, runtime = tmp_path / "bin", tmp_path / "runtime"
        bin_dir.mkdir()
        runtime.mkdir()
        fake = bin_dir / "python"
        fake.write_text(FAKE_PYTHON)
        fake.chmod(0o755)
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.process = subprocess.Popen(
            ["bash", str(SCRIPT), "full"],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                 "FAKE_RUNTIME": str(runtime), **env},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def calls(self):
        return [line for line in self.log.read_text().splitlines() if line]

    def until(self, needle, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self.process.poll() is None and needle not in self.log.read_text():
            time.sleep(0.05)

    def close(self):
        if self.process.poll() is None:
            # Its trap would carry on supervising the stand-in's sleepers.
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=15)
        return self.process.returncode


def run_until(tmp_path, needle, **env):
    entry = Entry(tmp_path, **env)
    try:
        entry.until(needle)
    finally:
        code = entry.close()
    return entry.calls(), code


def positions(calls, *needles):
    return [next(i for i, call in enumerate(calls) if needle in call) for needle in needles]


def test_a_pending_move_starts_the_service_and_waits_for_it_before_the_ui_server(tmp_path):
    calls, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="1")
    decide, service, wait, ui = positions(calls, "vibe.docker_start decide", "main.py", "vibe.docker_start wait", "run_ui_server")
    assert decide < service < wait < ui  # decided before the service starts, waited for before the UI starts


def test_no_pending_move_starts_the_ui_server_without_waiting(tmp_path):
    calls, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="0")
    assert not any("vibe.docker_start wait" in call for call in calls)
    decide, service, ui = positions(calls, "vibe.docker_start decide", "main.py", "run_ui_server")
    assert decide < service < ui


def test_a_slow_service_does_not_keep_the_ui_server_down(tmp_path):
    """The wait failing while the service is still alive is slowness, not death: the container comes up."""
    calls, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="1", FAKE_WAIT_EXIT="1")
    assert any("run_ui_server" in call for call in calls)


def test_a_service_that_is_gone_stops_the_container_before_the_ui_server(tmp_path):
    calls, code = run_until(tmp_path, "stopped", FAKE_ORDER="1", FAKE_WAIT_EXIT="1", FAKE_SERVICE_SLEEP="0",
                            FAKE_WAIT_SLEEP="1")
    assert not any("run_ui_server" in call for call in calls) and code == 1


def test_a_stop_signal_during_the_wait_is_handled_at_once(tmp_path):
    entry = Entry(tmp_path, FAKE_ORDER="1", FAKE_WAIT_SLEEP="30")
    try:
        entry.until("vibe.docker_start wait")
        started = time.monotonic()
        entry.process.send_signal(signal.SIGTERM)
        entry.process.wait(timeout=10)
        elapsed = time.monotonic() - started
    finally:
        entry.close()
    assert elapsed < 3, elapsed  # not after the 30 s wait
    assert any("runtime.stop_service()" in call for call in entry.calls())  # its cleanup ran
    assert not any("run_ui_server" in call for call in entry.calls())
