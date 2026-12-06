"""The container entry script starts the service and UI server concurrently without a device wait.

The script is run as it ships, with a stand-in `python` that records every call. What is checked is
what the script itself forces: concurrent launch of `main.py` and `run_ui_server` (never calling a
removed device-start waiter), recorded child PIDs, UI bind address, and ordinary service-exit
propagation with cleanup.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.fixtures.control_files import complete
from tests.fixtures.device_test_helpers import reap_child, register_owned_process

pytestmark = pytest.mark.reap_processes

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "docker-entrypoint.sh"

FAKE_PYTHON = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
    *get_runtime_dir*) echo "$FAKE_RUNTIME" ;;
    "main.py")
        echo "$$" > "$FAKE_LOG.service-pid.partial" && mv "$FAKE_LOG.service-pid.partial" "$FAKE_LOG.service-pid"
        if [ -n "$FAKE_SERVICE_EXIT" ]; then exit "$FAKE_SERVICE_EXIT"; fi
        exec sleep "${FAKE_SERVICE_SLEEP:-30}" ;;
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
        register_owned_process(self.process, founded_group=True)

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

    def saved_ui_pid(self):
        return (self.runtime / "vibe-ui.pid").read_text().strip()

    def close(self):
        # Its trap would carry on supervising the stand-in's sleepers; and the sleepers outlive a script that left.
        return reap_child(self.process, close_stdin=False, grace=0.0, kill_wait=15.0, founded_group=True)


def run_until(tmp_path, needle, **env):
    entry = Entry(tmp_path, **env)
    try:
        entry.until(needle)
        service = entry.service_pid()
        saved = entry.saved_pid()
        ui_pid = entry.saved_ui_pid()
    finally:
        code = entry.close()
    return entry, service, saved, ui_pid, code


def index(calls, needle):
    return next(i for i, call in enumerate(calls) if needle in call)


def test_full_mode_starts_service_and_ui_concurrently_with_recorded_pids(tmp_path):
    entry, service, saved, ui_pid, _ = run_until(tmp_path, "run_ui_server", VIBE_UI_PORT="6123")
    calls = entry.calls()
    assert not any("docker_start" in call for call in calls)
    # Forced: runtime dir resolution completes before either background child is launched.
    # The service and page server are concurrent background children, so their log order is not asserted.
    assert index(calls, "get_runtime_dir") < min(index(calls, "main.py"), index(calls, "run_ui_server"))
    assert any("run_ui_server('0.0.0.0', 6123)" in call for call in calls)
    # What the script saved is the service it started, and the UI child PID is recorded too.
    assert service and saved == service
    assert ui_pid.isdigit() and int(ui_pid) > 0


def test_an_exited_service_stops_the_container_with_its_exit_code(tmp_path):
    entry = Entry(tmp_path, FAKE_SERVICE_EXIT="7")
    try:
        code = entry.process.wait(timeout=15)  # the script leaves by itself; nothing is signalled or killed
        service = entry.service_pid()
        saved = entry.saved_pid()
    finally:
        entry.close()
    assert code == 7
    assert service and saved == service
    calls = entry.calls()
    assert not any("docker_start" in call for call in calls)
    assert any("runtime.stop_service()" in call for call in calls)
    assert any("runtime.stop_ui()" in call for call in calls)
