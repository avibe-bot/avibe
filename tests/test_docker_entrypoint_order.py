"""The container entry script starts the service first when a device storage move is pending.

The script is run as it ships, with a stand-in `python` that records every call and answers the two device
start questions from the environment. What is checked is what the script itself forces, not the Python behind
it (tests/test_docker_start.py) and not a real container (the container job in CI).

Two background children (the service and the waiter, or the service and the page server) are scheduled by the
kernel, so the order of the lines they append to one log is not the script's order and is never asserted. What
the script does force, and what is asserted:
- a synchronous call (the decision) finishes before anything it precedes in the script is launched, so its log
  line comes before theirs;
- the script continues past `wait "$WAITER"` only after the waiter has exited, and the waiter logged before it
  exited, so the waiter's line comes before the page server's;
- the waiter is launched with the PID of the service the script already started and saved, whatever the
  scheduler does: the stand-in service records its own PID, and that PID is the waiter's argument and the
  content of the runtime folder's vibe.pid.
"""
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.fixtures.control_files import complete

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docker-entrypoint.sh"

FAKE_PYTHON = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
    *"vibe.docker_start decide"*) echo "${FAKE_ORDER:-0}" ;;
    *"vibe.docker_start wait"*)
        sleep "${FAKE_WAIT_SLEEP:-0}"
        # The waiter of a service that is gone reports only once the service really is: no race with its exit.
        if [ -n "$FAKE_WAIT_FOR_SERVICE_EXIT" ]; then while kill -0 "$4" 2>/dev/null; do sleep 0.02; done; fi
        exit "${FAKE_WAIT_EXIT:-0}" ;;
    *get_runtime_dir*) echo "$FAKE_RUNTIME" ;;
    "main.py") echo "$$" > "$FAKE_LOG.service-pid.partial" && mv "$FAKE_LOG.service-pid.partial" "$FAKE_LOG.service-pid"; exec sleep "${FAKE_SERVICE_SLEEP:-30}" ;;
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
        self.runtime = runtime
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
        self.until_true(lambda: needle in self.log.read_text(), seconds)

    def until_true(self, condition, seconds=15):
        """Polls for an event that will happen; stops early when the script has left."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self.process.poll() is None and not condition():
            time.sleep(0.05)

    def service_pid(self):
        """The PID the stand-in service recorded for itself, once it has run."""
        path = Path(f"{self.log}.service-pid")
        self.until_true(lambda: complete(path) is not None)  # never "exists": the file is created before it is filled
        content = complete(path)
        return content.strip() if content else ""

    def saved_pid(self):
        return (self.runtime / "vibe.pid").read_text().strip()

    def wait_argument(self):
        (call,) = [call for call in self.calls() if "vibe.docker_start wait" in call]
        return call.split()[-1]

    def close(self):
        # Its trap would carry on supervising the stand-in's sleepers; and the sleepers outlive a script that left.
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=15)
        return self.process.returncode


def run_until(tmp_path, needle, **env):
    entry = Entry(tmp_path, **env)
    try:
        entry.until(needle)
        service = entry.service_pid()
        saved = entry.saved_pid()
    finally:
        code = entry.close()
    return entry, service, saved, code


def index(calls, needle):
    return next(i for i, call in enumerate(calls) if needle in call)


def test_a_pending_move_starts_the_service_and_waits_for_it_before_the_ui_server(tmp_path):
    entry, service, saved, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="1")
    calls = entry.calls()
    # Forced: the decision is synchronous, before the service is launched.
    assert index(calls, "vibe.docker_start decide") < min(index(calls, "main.py"), index(calls, "vibe.docker_start wait"))
    # Forced: the script goes on only after the waiter has exited, and it logged before it exited.
    assert index(calls, "vibe.docker_start wait") < index(calls, "run_ui_server")
    # Forced: the waiter is launched with the PID of the service the script had already started and saved.
    assert service and entry.wait_argument() == service == saved


def test_no_pending_move_starts_the_ui_server_without_waiting(tmp_path):
    entry, service, saved, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="0")
    calls = entry.calls()
    assert not any("vibe.docker_start wait" in call for call in calls)
    # Forced: the decision is synchronous, before the service and the page server are launched. The service and
    # the page server are both background children: their log order is the scheduler's, not asserted.
    assert index(calls, "vibe.docker_start decide") < min(index(calls, "main.py"), index(calls, "run_ui_server"))
    # What the script saved is the service it started.
    assert service and saved == service


def test_a_slow_service_does_not_keep_the_ui_server_down(tmp_path):
    """The wait failing while the service is still alive is slowness, not death: the container comes up."""
    entry, service, saved, _ = run_until(tmp_path, "run_ui_server", FAKE_ORDER="1", FAKE_WAIT_EXIT="1")
    assert any("run_ui_server" in call for call in entry.calls())  # the script launched it, so it logs
    assert service and saved == service


def test_a_service_that_is_gone_stops_the_container_before_the_ui_server(tmp_path):
    entry = Entry(tmp_path, FAKE_ORDER="1", FAKE_WAIT_EXIT="1", FAKE_SERVICE_SLEEP="0", FAKE_WAIT_FOR_SERVICE_EXIT="1")
    try:
        code = entry.process.wait(timeout=15)  # the script leaves by itself; nothing is signalled or killed
    finally:
        entry.close()
    assert code == 1
    assert not any("run_ui_server" in call for call in entry.calls())  # never launched, so it cannot log


def test_a_stop_signal_during_the_wait_is_handled_at_once(tmp_path):
    entry = Entry(tmp_path, FAKE_ORDER="1", FAKE_WAIT_SLEEP="30")
    try:
        entry.until("vibe.docker_start wait")
        started = time.monotonic()
        # A signal that arrives before the script has entered `wait "$WAITER"` is only trapped (the cleanup
        # runs and the script goes on), so it is sent again until the script has left; the one that lands in
        # the wait ends it at once.
        while entry.process.poll() is None and time.monotonic() - started < 10:
            entry.process.send_signal(signal.SIGTERM)
            try:
                entry.process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        elapsed = time.monotonic() - started
    finally:
        entry.close()
    assert elapsed < 3, elapsed  # not after the 30 s wait
    assert any("runtime.stop_service()" in call for call in entry.calls())  # its cleanup ran
    assert not any("run_ui_server" in call for call in entry.calls())
